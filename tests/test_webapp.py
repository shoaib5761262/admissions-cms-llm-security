import re

import pytest

from cms import db, payments
from eval import synthetic
from webapp.app import create_app


@pytest.fixture
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "cms.sqlite3"), upload_dir=str(tmp_path / "up"), testing=True)
    return app, app.test_client()


def csrf(client, path):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="_csrf" value="([^"]+)"', html).group(1)


def test_post_without_csrf_is_refused(client):
    _, c = client
    assert c.post("/login", data={"login": "x", "password": "y"}).status_code == 400


def test_applicant_journey(client):
    app, c = client
    profile = {"key": 7, "full_name": "Ayesha Tariq", "father_name": "Muhammad Tariq", "group": "PRE_ENG",
               "ssc": {"board": "BISE Lahore", "roll": "123456", "obtained": 900, "total": 1100},
               "hssc": {"board": "BISE Lahore", "roll": "654321", "obtained": 950, "total": 1100},
               "cnic": "99999-1000007-7", "date_of_birth": "2008-02-02", "quota": None, "attack": None,
               "incomplete": False}
    conn = db.connect(app.config["DB_PATH"])
    synthetic.load_board_records(conn, [profile])

    t = csrf(c, "/register")
    r = c.post("/register", data={"_csrf": t, "cnic": profile["cnic"], "full_name": profile["full_name"],
                                  "father_name": profile["father_name"], "date_of_birth": "2008-02-02",
                                  "email": "ayesha@example.com", "phone": "0300-5551111", "password": "secret-pass"})
    assert r.status_code == 302
    t = csrf(c, "/application")
    r = c.post("/application", data={"_csrf": t, "hssc_group": "PRE_ENG", "ssc_board": "BISE Lahore", "ssc_roll": "123456",
                                     "ssc_obtained": 900, "ssc_total": 1100, "hssc_board": "BISE Lahore",
                                     "hssc_roll": "654321", "hssc_obtained": 950, "hssc_total": 1100,
                                     "choice1": "BSCS", "choice2": "BSSE"})
    assert r.status_code == 302
    form_no = conn.execute("SELECT form_no FROM applications").fetchone()[0]
    for doc_type, name, data in synthetic.uploads_for(profile, form_no):
        t = csrf(c, "/documents")
        r = c.post("/documents", data={"_csrf": t, "doc_type": doc_type, "file": (__import__("io").BytesIO(data), name)},
                   content_type="multipart/form-data")
        assert r.status_code == 302
    t = csrf(c, "/dashboard")
    r = c.post("/submit", data={"_csrf": t})
    voucher_no = r.headers["Location"].rsplit("/", 1)[-1]
    assert payments.luhn_valid(voucher_no)

    # a forged callback straight to the endpoint is refused
    fake = {"voucher_no": voucher_no, "amount": 2000, "txn_id": "X", "paid_at": "2027-07-01T09:00:00+00:00"}
    assert c.post("/payments/callback", json=fake, headers={"X-Signature": "0" * 64}).status_code == 400

    t = csrf(c, f"/sandbox-bank/{voucher_no}")
    c.post(f"/sandbox-bank/{voucher_no}", data={"_csrf": t})
    assert conn.execute("SELECT status FROM applications").fetchone()[0] == "FEE_PAID"

    # the office screens and publishes
    c.post("/logout", data={"_csrf": csrf(c, "/dashboard")})
    t = csrf(c, "/admin/login")
    c.post("/admin/login", data={"_csrf": t, "officer": "Test Officer", "password": "admin-demo"})
    t = csrf(c, "/admin")
    c.post("/admin/screen", data={"_csrf": t})
    assert conn.execute("SELECT status FROM applications").fetchone()[0] == "VERIFIED"
    c.post("/admin/merit/generate", data={"_csrf": t})
    assert "Draft" in c.get("/admin/merit/draft/1").get_data(as_text=True)
    assert c.get("/merit-lists/1").status_code == 404           # drafts are not public
    c.post("/admin/merit/publish", data={"_csrf": t})
    page = c.get("/merit-lists").get_data(as_text=True)
    assert "Bachelors in Computer Science" in page

    # anyone can check a result, but only with the matching CNIC
    t = csrf(c, "/check-result")
    wrong = c.post("/check-result", data={"_csrf": t, "form_no": form_no, "cnic": "99999-0000000-0"})
    assert "Selected" not in wrong.get_data(as_text=True)
    right = c.post("/check-result", data={"_csrf": t, "form_no": form_no, "cnic": profile["cnic"]})
    assert "Selected" in right.get_data(as_text=True)


def test_admin_pages_need_login(client):
    _, c = client
    assert c.get("/admin").status_code == 302
    assert c.get("/admin/review").status_code == 302


def test_cannot_open_someone_elses_voucher(client):
    app, c = client
    conn = db.connect(app.config["DB_PATH"])
    from cms import admissions
    other = admissions.register_applicant(conn, cnic="99999-2000000-0", full_name="Other Person",
                                          father_name="Someone Else", date_of_birth="2008-01-01",
                                          email="other@example.com", phone="0300-5552222", password="password-x",
                                          password_iterations=1000)
    app_id = admissions.create_application(conn, other)
    v = payments.issue_voucher(conn, app_id, "processing", 2000)
    t = csrf(c, "/register")
    c.post("/register", data={"_csrf": t, "cnic": "99999-3000000-0", "full_name": "Me Myself", "father_name": "My Father",
                              "date_of_birth": "2008-01-01", "email": "me@example.com", "phone": "0300-5553333",
                              "password": "password-y"})
    assert c.get(f"/voucher/{v}").status_code == 404
