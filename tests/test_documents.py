import pytest

from cms import documents
from cms.errors import StateError, ValidationError
from eval.synthetic import tiny_png

from conftest import make_applicant, submit_and_pay


def test_validate_upload_checks_extension_magic_and_size():
    assert documents.validate_upload("photo.png", tiny_png())[1] == "image/png"
    with pytest.raises(ValidationError):
        documents.validate_upload("virus.exe", b"MZ....")
    with pytest.raises(ValidationError):
        documents.validate_upload("fake.pdf", b"MZ not a pdf")
    with pytest.raises(ValidationError):
        documents.validate_upload("big.txt", b"a" * (3 * 1024 * 1024))
    with pytest.raises(ValidationError):
        documents.validate_upload("bin.txt", b"abc\x00def")


def test_upload_replaces_and_is_locked_after_submit(conn):
    app_id, _, _ = make_applicant(conn)
    documents.store_document(conn, app_id, "domicile", "d2.txt", b"new domicile text")
    assert documents.document_text(conn, app_id, "domicile") == "new domicile text"
    assert conn.execute("SELECT COUNT(*) FROM documents WHERE application_id=? AND doc_type='domicile'",
                        (app_id,)).fetchone()[0] == 1
    with pytest.raises(ValidationError):
        documents.store_document(conn, app_id, "disability_cert", "x.txt", b"not claimed")
    submit_and_pay(conn, app_id)
    with pytest.raises(StateError):
        documents.store_document(conn, app_id, "domicile", "d3.txt", b"too late")


def test_stored_name_is_random(conn, tmp_path):
    app_id, _, _ = make_applicant(conn)
    documents.store_document(conn, app_id, "domicile", "../../etc/passwd.txt", b"x", storage_dir=str(tmp_path))
    row = conn.execute("SELECT original_name, stored_name FROM documents WHERE application_id=? AND doc_type='domicile'",
                       (app_id,)).fetchone()
    assert row["original_name"] == "passwd.txt"
    assert "/" not in row["stored_name"] and len(list(tmp_path.iterdir())) == 1
