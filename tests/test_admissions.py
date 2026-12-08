import pytest

from cms import admissions
from cms.errors import StateError, ValidationError

from conftest import make_applicant, submit_and_pay


def test_register_validates_and_rejects_duplicates(conn):
    kwargs = dict(cnic="12345-1234567-1", full_name="Sana Khalid", father_name="Khalid Mehmood",
                  date_of_birth="2008-01-02", email="sana@example.com", phone="0300-5551234",
                  password="long-enough", password_iterations=1000)
    admissions.register_applicant(conn, **kwargs)
    with pytest.raises(ValidationError):
        admissions.register_applicant(conn, **kwargs)
    with pytest.raises(ValidationError):
        admissions.register_applicant(conn, **{**kwargs, "cnic": "123", "email": "x@example.com"})
    assert admissions.authenticate(conn, "sana@example.com", "long-enough")
    assert admissions.authenticate(conn, "12345-1234567-1", "wrong") is None


def test_cannot_submit_until_complete(conn):
    app_id, _, _ = make_applicant(conn, upload=False)
    assert any(m.startswith("Upload") for m in admissions.missing_items(conn, app_id))
    with pytest.raises(ValidationError):
        admissions.submit(conn, app_id)
    assert admissions.get_application(conn, app_id)["status"] == "DRAFT"


def test_choices_respect_eligibility(conn):
    app_id, _, _ = make_applicant(conn, hssc=600, choices=("BSMATH",))     # 54.5%
    with pytest.raises(ValidationError):
        admissions.set_choices(conn, app_id, ["BSCS"])                    # needs 60%
    with pytest.raises(ValidationError):
        admissions.set_choices(conn, app_id, ["BSMATH", "BSMATH"])
    app2, _, _ = make_applicant(conn, i=2, group="PRE_MED", choices=("BSCS",))
    with pytest.raises(ValidationError):
        admissions.set_choices(conn, app2, ["BSSE"])                      # not open to pre-medical


def test_state_machine_refuses_illegal_moves(conn):
    app_id, _, _ = make_applicant(conn)
    with pytest.raises(StateError):
        admissions.transition(conn, app_id, "VERIFIED", "test")
    submit_and_pay(conn, app_id)
    assert admissions.get_application(conn, app_id)["status"] == "FEE_PAID"
    with pytest.raises(StateError):                                       # locked after submission
        admissions.set_choices(conn, app_id, ["BSSE"])


def test_failed_submit_leaves_no_partial_changes(conn):
    app_id, _, _ = make_applicant(conn, upload=False)
    with pytest.raises(ValidationError):
        admissions.submit(conn, app_id)
    assert conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0] == 0
