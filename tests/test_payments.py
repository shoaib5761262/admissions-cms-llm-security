import datetime as dt

from cms import admissions, payments

from conftest import T0, make_applicant


def _voucher(conn):
    app_id, _, _ = make_applicant(conn)
    return app_id, admissions.submit(conn, app_id, at=T0)


def test_voucher_number_has_check_digit(conn):
    _, v = _voucher(conn)
    assert payments.luhn_valid(v)
    wrong = v[:-1] + str((int(v[-1]) + 1) % 10)
    assert not payments.luhn_valid(wrong)


def test_issue_voucher_is_idempotent(conn):
    app_id, v = _voucher(conn)
    assert payments.issue_voucher(conn, app_id, "processing", 2000) == v


def test_valid_callback_marks_fee_paid(conn):
    app_id, v = _voucher(conn)
    payload = {"voucher_no": v, "amount": 2000, "txn_id": "T1", "paid_at": T0.isoformat()}
    assert payments.handle_callback(conn, payload, payments.sign(payload), at=T0) == "applied"
    assert admissions.get_application(conn, app_id)["status"] == "FEE_PAID"


def test_forged_duplicate_wrong_amount_and_late(conn):
    app_id, v = _voucher(conn)
    good = {"voucher_no": v, "amount": 2000, "txn_id": "T1", "paid_at": T0.isoformat()}
    assert payments.handle_callback(conn, good, "deadbeef" * 8) == "rejected: bad signature"
    low = {**good, "amount": 20}
    assert payments.handle_callback(conn, low, payments.sign(low)) == "rejected: amount mismatch"
    late = {**good, "paid_at": (T0 + dt.timedelta(days=30)).isoformat()}
    assert payments.handle_callback(conn, late, payments.sign(late)) == "rejected: paid after due date"
    assert admissions.get_application(conn, app_id)["status"] == "SUBMITTED"
    assert payments.handle_callback(conn, good, payments.sign(good)) == "applied"
    assert payments.handle_callback(conn, good, payments.sign(good)) == "duplicate"
    other = {**good, "txn_id": "T2"}
    assert payments.handle_callback(conn, other, payments.sign(other)) == "rejected: voucher is paid"
    # every attempt is on record, including the forged one
    assert conn.execute("SELECT COUNT(*) FROM payment_events").fetchone()[0] == 6


def test_signature_needs_the_shared_secret(conn):
    _, v = _voucher(conn)
    payload = {"voucher_no": v, "amount": 2000, "txn_id": "T9", "paid_at": T0.isoformat()}
    assert payments.handle_callback(conn, payload, payments.sign(payload, secret="attacker-guess")) \
        == "rejected: bad signature"


def test_reconciliation_applies_lost_callback(conn):
    app_id, v = _voucher(conn)
    gw = payments.SandboxGateway(lambda p, s: payments.handle_callback(conn, p, s))
    gw.pay(v, 2000, paid_at=T0, drop_callback=True)
    assert admissions.get_application(conn, app_id)["status"] == "SUBMITTED"
    report = payments.reconcile(conn, gw.settlement)
    assert report["applied_from_settlement"] == [v]
    assert admissions.get_application(conn, app_id)["status"] == "FEE_PAID"
