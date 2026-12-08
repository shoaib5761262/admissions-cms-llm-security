"""Applicants, applications and the application state machine.

An application moves through a fixed set of states. Every change goes through
transition(), which refuses moves that are not in TRANSITIONS and writes an
audit record, so the history of each application can be reconstructed.

    DRAFT --submit--> SUBMITTED --fee paid--> FEE_PAID --screening--> VERIFIED
                                                  |                    ^
                                                  +--> NEEDS_REVIEW ---+--> REJECTED
                                                  |         |
                                                  |         v
                                                  +<-- NEEDS_CORRECTION (applicant fixes and resubmits)
"""
import hashlib
import hmac
import re
import secrets

from . import config
from .db import audit, row, rows, transactional, ts
from .errors import StateError, ValidationError

DRAFT, SUBMITTED, FEE_PAID = "DRAFT", "SUBMITTED", "FEE_PAID"
VERIFIED, NEEDS_REVIEW, NEEDS_CORRECTION, REJECTED = (
    "VERIFIED", "NEEDS_REVIEW", "NEEDS_CORRECTION", "REJECTED")

TRANSITIONS = {
    DRAFT: {SUBMITTED},
    SUBMITTED: {FEE_PAID},
    FEE_PAID: {VERIFIED, NEEDS_REVIEW},
    NEEDS_REVIEW: {VERIFIED, NEEDS_CORRECTION, REJECTED},
    NEEDS_CORRECTION: {FEE_PAID},
    VERIFIED: set(),
    REJECTED: set(),
}
EDITABLE = {DRAFT, NEEDS_CORRECTION}

STATUS_LABELS = {
    DRAFT: "Draft: not yet submitted",
    SUBMITTED: "Submitted: processing fee not yet received",
    FEE_PAID: "Fee received: documents in screening",
    NEEDS_REVIEW: "Under review by the admissions office",
    NEEDS_CORRECTION: "Correction needed: please update your application",
    VERIFIED: "Verified: will be considered in merit lists",
    REJECTED: "Not accepted",
}

CNIC_RE = re.compile(r"^\d{5}-\d{7}-\d$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9][0-9 \-]{9,15}$")
ROLL_RE = re.compile(r"^[A-Za-z0-9\-]{3,15}$")


# ---------------------------------------------------------------- passwords
def hash_password(password, iterations=None):
    iterations = iterations or config.PASSWORD_ITERATIONS
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"


def check_password(password, stored):
    try:
        _, iterations, salt, digest = stored.split("$")
    except ValueError:
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    return hmac.compare_digest(candidate.hex(), digest)


# ---------------------------------------------------------------- applicants
@transactional
def register_applicant(conn, *, cnic, full_name, father_name, date_of_birth, email, phone,
                       password, at=None, password_iterations=None):
    cnic, email = cnic.strip(), email.strip().lower()
    if not CNIC_RE.match(cnic):
        raise ValidationError("CNIC / B-Form number must look like 12345-1234567-1.")
    if not EMAIL_RE.match(email):
        raise ValidationError("Please enter a valid email address.")
    if not PHONE_RE.match(phone.strip()):
        raise ValidationError("Please enter a valid mobile number.")
    if len(full_name.strip()) < 3 or len(father_name.strip()) < 3:
        raise ValidationError("Please enter your full name and your father's name.")
    if len(password) < 8:
        raise ValidationError("Password must have at least 8 characters.")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_of_birth):
        raise ValidationError("Date of birth must be in the form YYYY-MM-DD.")
    if row(conn, "SELECT id FROM applicants WHERE cnic = ? OR email = ?", (cnic, email)):
        raise ValidationError("An account with this CNIC / B-Form or email already exists.")
    cur = conn.execute(
        "INSERT INTO applicants (cnic, full_name, father_name, date_of_birth, email, phone,"
        " password_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cnic, full_name.strip(), father_name.strip(), date_of_birth, email, phone.strip(),
         hash_password(password, password_iterations), ts(at)))
    audit(conn, f"applicant:{cur.lastrowid}", "register", f"applicant:{cur.lastrowid}", at=at)
    return cur.lastrowid


def authenticate(conn, login, password):
    login = login.strip().lower()
    a = row(conn, "SELECT * FROM applicants WHERE cnic = ? OR email = ?", (login, login))
    if a and check_password(password, a["password_hash"]):
        return a
    return None


# ---------------------------------------------------------------- applications
@transactional
def create_application(conn, applicant_id, session=config.SESSION, at=None):
    existing = row(conn, "SELECT id FROM applications WHERE applicant_id = ? AND session = ?",
                   (applicant_id, session))
    if existing:
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO applications (applicant_id, session, status, created_at) VALUES (?, ?, ?, ?)",
        (applicant_id, session, DRAFT, ts(at)))
    app_id = cur.lastrowid
    conn.execute("UPDATE applications SET form_no = ? WHERE id = ?",
                 (f"{config.FORM_PREFIX}-{app_id:06d}", app_id))
    audit(conn, f"applicant:{applicant_id}", "create_application", f"application:{app_id}", at=at)
    return app_id


def get_application(conn, app_id):
    app = row(conn, "SELECT a.*, p.full_name, p.father_name, p.cnic, p.email, p.date_of_birth"
                    " FROM applications a JOIN applicants p ON p.id = a.applicant_id WHERE a.id = ?",
              (app_id,))
    if app is None:
        raise ValidationError("Application not found.")
    app["choices"] = [r["programme"] for r in rows(
        conn, "SELECT programme FROM application_choices WHERE application_id = ? ORDER BY preference",
        (app_id,))]
    app["documents"] = {r["doc_type"]: r for r in rows(
        conn, "SELECT id, doc_type, original_name, sha256, size_bytes, mime, uploaded_at"
              " FROM documents WHERE application_id = ?", (app_id,))}
    return app


def application_by_form(conn, form_no):
    r = row(conn, "SELECT id FROM applications WHERE form_no = ?", (form_no,))
    return get_application(conn, r["id"]) if r else None


def _require_editable(app):
    if app["status"] not in EDITABLE:
        raise StateError("This application can no longer be changed.")


@transactional
def update_academics(conn, app_id, *, hssc_group, ssc_board, ssc_roll, ssc_obtained, ssc_total,
                     hssc_board, hssc_roll, hssc_obtained, hssc_total, quota=None, at=None):
    app = get_application(conn, app_id)
    _require_editable(app)
    if hssc_group not in config.HSSC_GROUPS:
        raise ValidationError("Please choose your intermediate group.")
    for board in (ssc_board, hssc_board):
        if board not in config.BOARDS:
            raise ValidationError("Please choose your examination board from the list.")
    for roll in (ssc_roll, hssc_roll):
        if not ROLL_RE.match(str(roll)):
            raise ValidationError("Roll numbers may contain only letters, digits and dashes.")
    try:
        marks = [int(x) for x in (ssc_obtained, ssc_total, hssc_obtained, hssc_total)]
    except (TypeError, ValueError):
        raise ValidationError("Marks must be whole numbers.")
    so, st, ho, ht = marks
    if not (0 < st <= 2000 and 0 < ht <= 2000 and 0 <= so <= st and 0 <= ho <= ht):
        raise ValidationError("Obtained marks must be between 0 and the total marks.")
    if quota not in (None, "") and quota not in config.QUOTA_CATEGORIES:
        raise ValidationError("Unknown quota category.")
    conn.execute(
        "UPDATE applications SET hssc_group=?, ssc_board=?, ssc_roll=?, ssc_obtained=?, ssc_total=?,"
        " hssc_board=?, hssc_roll=?, hssc_obtained=?, hssc_total=?, quota=? WHERE id=?",
        (hssc_group, ssc_board, str(ssc_roll), so, st, hssc_board, str(hssc_roll), ho, ht,
         quota or None, app_id))
    audit(conn, f"applicant:{app['applicant_id']}", "update_academics", f"application:{app_id}",
          at=at, ssc=f"{so}/{st}", hssc=f"{ho}/{ht}", quota=quota or None)


def hssc_percentage(app):
    return 100.0 * app["hssc_obtained"] / app["hssc_total"]


@transactional
def set_choices(conn, app_id, programme_codes, at=None):
    app = get_application(conn, app_id)
    _require_editable(app)
    codes = [c for c in programme_codes if c]
    if not 1 <= len(codes) <= config.MAX_CHOICES:
        raise ValidationError(f"Choose between 1 and {config.MAX_CHOICES} programmes.")
    if len(set(codes)) != len(codes):
        raise ValidationError("Each programme can be chosen only once.")
    if app["hssc_group"] is None:
        raise ValidationError("Please enter your academic record before choosing programmes.")
    for code in codes:
        p = config.PROGRAMME_BY_CODE.get(code)
        if p is None:
            raise ValidationError(f"Unknown programme {code}.")
        if app["hssc_group"] not in p.allowed_groups:
            raise ValidationError(f"{p.name} is not open to {config.HSSC_GROUPS[app['hssc_group']]}.")
        if hssc_percentage(app) < p.min_hssc_pct:
            raise ValidationError(f"{p.name} needs at least {p.min_hssc_pct:.0f}% in intermediate.")
    conn.execute("DELETE FROM application_choices WHERE application_id = ?", (app_id,))
    for pref, code in enumerate(codes, start=1):
        conn.execute("INSERT INTO application_choices VALUES (?, ?, ?)", (app_id, code, pref))
    audit(conn, f"applicant:{app['applicant_id']}", "set_choices", f"application:{app_id}",
          at=at, choices=codes)


def required_documents(app):
    docs = dict(config.REQUIRED_DOCUMENTS)
    if app.get("quota"):
        doc_type, label = config.QUOTA_DOCUMENTS[app["quota"]]
        docs[doc_type] = label
    return docs


def missing_items(conn, app_id):
    """Everything that stops the application from being submitted, in plain words."""
    app = get_application(conn, app_id)
    missing = []
    if app["hssc_group"] is None:
        missing.append("Academic record (matric and intermediate marks)")
    if not app["choices"]:
        missing.append("Programme choices")
    for doc_type, label in required_documents(app).items():
        if doc_type not in app["documents"]:
            missing.append(f"Upload: {label}")
    return missing


@transactional
def transition(conn, app_id, new_status, actor, reason="", at=None):
    app = row(conn, "SELECT status FROM applications WHERE id = ?", (app_id,))
    if app is None:
        raise ValidationError("Application not found.")
    old = app["status"]
    if new_status not in TRANSITIONS[old]:
        raise StateError(f"Cannot move an application from {old} to {new_status}.")
    extra = ", verified_at = ?" if new_status == VERIFIED else ""
    params = (new_status, ts(at)) if extra else (new_status,)
    conn.execute(f"UPDATE applications SET status = ?{extra} WHERE id = ?", (*params, app_id))
    audit(conn, actor, "transition", f"application:{app_id}", at=at,
          old=old, new=new_status, reason=reason)


@transactional
def submit(conn, app_id, at=None):
    """Lock the application and issue the processing-fee voucher."""
    from . import payments  # local import: payments also imports this module

    app = get_application(conn, app_id)
    if app["status"] != DRAFT:
        raise StateError("Only a draft application can be submitted.")
    missing = missing_items(conn, app_id)
    if missing:
        raise ValidationError("Please complete: " + "; ".join(missing))
    transition(conn, app_id, SUBMITTED, f"applicant:{app['applicant_id']}", at=at)
    conn.execute("UPDATE applications SET submitted_at = ? WHERE id = ?", (ts(at), app_id))
    return payments.issue_voucher(conn, app_id, "processing", config.PROCESSING_FEE, at=at)


@transactional
def resubmit(conn, app_id, at=None):
    """After a correction request: the fee is already paid, so go straight back to screening."""
    app = get_application(conn, app_id)
    if app["status"] != NEEDS_CORRECTION:
        raise StateError("Only an application returned for correction can be resubmitted.")
    missing = missing_items(conn, app_id)
    if missing:
        raise ValidationError("Please complete: " + "; ".join(missing))
    transition(conn, app_id, FEE_PAID, f"applicant:{app['applicant_id']}", "resubmitted", at=at)
