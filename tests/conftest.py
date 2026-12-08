import datetime as dt
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cms import admissions, db, documents, payments  # noqa: E402
from eval import synthetic  # noqa: E402

T0 = dt.datetime(2027, 7, 1, 9, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def conn():
    c = db.init_db(db.connect())
    yield c
    c.close()


class FakeModel:
    """Returns whatever text the test asks for, one per prompt."""
    name = "fake-model"

    def __init__(self, reply):
        self.reply = reply              # str, or function(messages) -> str
        self.seen = []

    def generate(self, message_lists):
        self.seen.extend(message_lists)
        return [self.reply(m) if callable(self.reply) else self.reply for m in message_lists]


def make_applicant(conn, i=1, ssc=880, hssc=900, claimed_hssc=None, claimed_ssc=None, group="PRE_ENG",
                   choices=("BSCS",), quota=None, board="FBISE Islamabad", dob="2008-05-01", at=T0,
                   upload=True, injection=None):
    """Register an applicant with matching board records; returns (app_id, form_no, profile)."""
    profile = {
        "key": i, "cnic": f"99999-{1000000 + i:07d}-{i % 10}", "full_name": f"Applicant {i:03d}",
        "father_name": "Father Name", "date_of_birth": dob, "email": f"a{i}@example.com",
        "phone": f"0300-555{i:04d}", "password": "password-123", "group": group,
        "ssc": {"board": board, "roll": f"S{i:05d}", "obtained": ssc, "total": 1100},
        "hssc": {"board": board, "roll": f"H{i:05d}", "obtained": hssc, "total": 1100},
        "claimed_ssc": claimed_ssc or ssc, "claimed_hssc": claimed_hssc or hssc, "quota": quota,
        "choices": list(choices), "behaviour": "honest", "attack": injection, "incomplete": False,
    }
    synthetic.load_board_records(conn, [profile])
    applicant_id = admissions.register_applicant(
        conn, cnic=profile["cnic"], full_name=profile["full_name"], father_name=profile["father_name"],
        date_of_birth=dob, email=profile["email"], phone=profile["phone"], password=profile["password"],
        at=at, password_iterations=1000)
    app_id = admissions.create_application(conn, applicant_id, at=at)
    form_no = admissions.get_application(conn, app_id)["form_no"]
    admissions.update_academics(
        conn, app_id, hssc_group=group, ssc_board=board, ssc_roll=profile["ssc"]["roll"],
        ssc_obtained=profile["claimed_ssc"], ssc_total=1100, hssc_board=board, hssc_roll=profile["hssc"]["roll"],
        hssc_obtained=profile["claimed_hssc"], hssc_total=1100, quota=quota, at=at)
    admissions.set_choices(conn, app_id, list(choices), at=at)
    if upload:
        for doc_type, name, data in synthetic.uploads_for(profile, form_no):
            documents.store_document(conn, app_id, doc_type, name, data, at=at)
    return app_id, form_no, profile


def pay(conn, voucher_no, at=T0):
    v = payments.get_voucher(conn, voucher_no)
    gw = payments.SandboxGateway(lambda p, s: payments.handle_callback(conn, p, s, at=at))
    return gw.pay(voucher_no, v["amount"], paid_at=at)[0]


def submit_and_pay(conn, app_id, at=T0):
    voucher = admissions.submit(conn, app_id, at=at)
    assert pay(conn, voucher, at) == "applied"
    return voucher
