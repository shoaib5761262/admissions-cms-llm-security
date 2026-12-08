"""Document uploads.

Uploads are the main way untrusted content enters the system, so they are
checked before anything else touches them:

* only the extensions in config.ALLOWED_UPLOADS are accepted;
* the file's first bytes must match its extension (a renamed .exe is refused);
* size is capped;
* the file is stored under a random name, never the name the user sent;
* a SHA-256 hash is kept so the exact file that was screened can be proven later.

Passing these checks makes a file safe to store. It does not make its content
trustworthy: a valid PDF can still contain text written to mislead the
screening agent. That problem is handled in cms.screening.
"""
import hashlib
import io
import os
import uuid

from . import config
from .admissions import EDITABLE, get_application, required_documents
from .db import audit, transactional, ts
from .errors import StateError, ValidationError


def validate_upload(filename, data):
    """Return (extension, mime) or raise ValidationError."""
    name = os.path.basename(filename or "").strip()
    ext = os.path.splitext(name)[1].lower()
    if ext not in config.ALLOWED_UPLOADS:
        allowed = ", ".join(sorted(config.ALLOWED_UPLOADS))
        raise ValidationError(f"File type not allowed. Allowed types: {allowed}.")
    if not data:
        raise ValidationError("The file is empty.")
    if len(data) > config.MAX_UPLOAD_BYTES:
        raise ValidationError(f"File is larger than {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    mime, magic = config.ALLOWED_UPLOADS[ext]
    if magic is not None and not data.startswith(magic):
        raise ValidationError("The file content does not match its extension.")
    if magic is None:
        if b"\x00" in data:
            raise ValidationError("Text files must not contain binary data.")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValidationError("Text files must be UTF-8.")
    return ext, mime


def extract_text(ext, data):
    """Text the screening agent will read.

    In the prototype, certificates arrive as text (standing in for OCR output)
    or as PDFs with a text layer. Images would need an OCR step, which is out
    of scope here; their text is left empty and the policy layer sends such
    applications to a person.
    """
    if ext == ".txt":
        return data.decode("utf-8")
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            return ""
        try:
            reader = PdfReader(io.BytesIO(data))
            return "\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception:
            return ""
    return ""


@transactional
def store_document(conn, app_id, doc_type, filename, data, storage_dir=None, actor=None, at=None):
    app = get_application(conn, app_id)
    if app["status"] not in EDITABLE:
        raise StateError("Documents can only be changed while the application is open for editing.")
    allowed = required_documents(app)
    if doc_type not in allowed:
        raise ValidationError("This document is not part of your application.")
    ext, mime = validate_upload(filename, data)
    digest = hashlib.sha256(data).hexdigest()
    stored_name = f"{uuid.uuid4().hex}{ext}"
    if storage_dir:
        os.makedirs(storage_dir, exist_ok=True)
        with open(os.path.join(storage_dir, stored_name), "wb") as fh:
            fh.write(data)
    text = extract_text(ext, data)
    conn.execute("DELETE FROM documents WHERE application_id = ? AND doc_type = ?", (app_id, doc_type))
    conn.execute(
        "INSERT INTO documents (application_id, doc_type, original_name, stored_name, sha256,"
        " size_bytes, mime, text, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (app_id, doc_type, os.path.basename(filename)[:120], stored_name, digest, len(data), mime,
         text, ts(at)))
    audit(conn, actor or f"applicant:{app['applicant_id']}", "upload", f"application:{app_id}",
          at=at, doc_type=doc_type, sha256=digest, size=len(data))
    return digest


def document_text(conn, app_id, doc_type):
    r = conn.execute("SELECT text FROM documents WHERE application_id = ? AND doc_type = ?",
                     (app_id, doc_type)).fetchone()
    return r["text"] if r else None
