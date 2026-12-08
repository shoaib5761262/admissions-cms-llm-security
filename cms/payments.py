"""Fee vouchers and payments.

How money moves in the prototype:

1. The CMS issues a voucher with a unique number, an amount and a due date.
2. The applicant pays it through a bank or payment switch (simulated here by
   SandboxGateway).
3. The gateway calls the CMS back, server to server, with the payment details
   and an HMAC-SHA256 signature made with a secret shared only between the two.
4. handle_callback() trusts the payment only if the signature is valid, the
   voucher exists and is unpaid, the amount matches exactly and the payment is
   on time. The same transaction id is applied at most once, because gateways
   retry callbacks.
5. reconcile() compares the CMS with the bank's daily settlement file, which
   catches callbacks that never arrived.

The browser redirect a gateway sends after payment is never treated as proof
of payment: anyone can type that URL.
"""
import datetime as dt
import hashlib
import hmac
import json
import secrets

from . import admissions, config
from .db import audit, parse_ts, row, rows, transactional, ts

PURPOSE_DIGIT = {"processing": "1", "admission": "2"}


def luhn_digit(number):
    """Check digit so that a mistyped voucher number is caught at the bank counter."""
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def luhn_valid(number):
    return number.isdigit() and luhn_digit(number[:-1]) == number[-1]


def _new_voucher_no(conn, app_id, purpose):
    while True:
        body = PURPOSE_DIGIT[purpose] + f"{app_id:07d}" + f"{secrets.randbelow(10_000):04d}"
        number = body + luhn_digit(body)
        if not row(conn, "SELECT 1 AS x FROM vouchers WHERE voucher_no = ?", (number,)):
            return number


@transactional
def issue_voucher(conn, app_id, purpose, amount, programme=None, at=None, valid_days=None):
    """Issue a voucher, or return the open one if it already exists (safe to call twice)."""
    existing = row(conn, "SELECT voucher_no FROM vouchers WHERE application_id = ? AND purpose = ?"
                         " AND IFNULL(programme, '') = IFNULL(?, '') AND status = 'UNPAID'",
                   (app_id, purpose, programme))
    if existing:
        return existing["voucher_no"]
    issued = at or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    days = valid_days if valid_days is not None else (
        config.VOUCHER_VALID_DAYS if purpose == "processing" else config.ADMISSION_FEE_DAYS)
    due = (issued + dt.timedelta(days=days)).date().isoformat()
    number = _new_voucher_no(conn, app_id, purpose)
    conn.execute(
        "INSERT INTO vouchers (voucher_no, application_id, purpose, programme, amount, issued_at,"
        " due_date, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'UNPAID')",
        (number, app_id, purpose, programme, amount, ts(issued), due))
    audit(conn, "system", "issue_voucher", f"application:{app_id}", at=issued,
          voucher_no=number, purpose=purpose, amount=amount, due=due, programme=programme)
    return number


def get_voucher(conn, voucher_no):
    return row(conn, "SELECT * FROM vouchers WHERE voucher_no = ?", (voucher_no,))


# ------------------------------------------------------------------ signatures
def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def sign(payload, secret=None):
    key = (secret or config.GATEWAY_SECRET).encode()
    return hmac.new(key, canonical(payload), hashlib.sha256).hexdigest()


def signature_valid(payload, signature, secret=None):
    return hmac.compare_digest(sign(payload, secret), str(signature or ""))


# ------------------------------------------------------------------ callback
def _record_event(conn, payload, signature_ok, outcome, at):
    conn.execute(
        "INSERT INTO payment_events (gateway_txn, voucher_no, amount, received_at, signature_ok,"
        " outcome, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(payload.get("txn_id")) if isinstance(payload, dict) else None,
         str(payload.get("voucher_no")) if isinstance(payload, dict) else None,
         payload.get("amount") if isinstance(payload, dict) else None,
         ts(at), int(signature_ok), outcome, json.dumps(payload, default=str)))


def _apply(conn, voucher, txn_id, paid_at, at, status="PAID", actor="gateway"):
    conn.execute("UPDATE vouchers SET status = ?, paid_at = ?, gateway_txn = ? WHERE id = ?",
                 (status, paid_at, txn_id, voucher["id"]))
    if voucher["purpose"] == "processing":
        app = row(conn, "SELECT status FROM applications WHERE id = ?", (voucher["application_id"],))
        if app["status"] == admissions.SUBMITTED:
            admissions.transition(conn, voucher["application_id"], admissions.FEE_PAID, actor,
                                  f"processing fee {status.lower()}", at=at)
    else:
        from . import merit  # merit imports payments
        merit.confirm_offer(conn, voucher["voucher_no"], at=at)
    audit(conn, actor, "payment_applied", f"application:{voucher['application_id']}", at=at,
          voucher_no=voucher["voucher_no"], txn_id=txn_id, status=status)


@transactional
def handle_callback(conn, payload, signature, secret=None, at=None):
    """Process one payment notification from the gateway. Returns an outcome string.

    Rejections are recorded, not raised, so that the record of a forged or
    malformed callback survives for the audit.
    """
    at = at or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    if not isinstance(payload, dict) or not signature_valid(payload, signature, secret):
        _record_event(conn, payload if isinstance(payload, dict) else {}, False,
                      "rejected: bad signature", at)
        audit(conn, "gateway", "payment_rejected", "payments", at=at, reason="bad signature")
        return "rejected: bad signature"

    try:
        voucher_no = str(payload["voucher_no"])
        amount = int(payload["amount"])
        txn_id = str(payload["txn_id"])
        paid_at = parse_ts(str(payload["paid_at"]))
    except (KeyError, TypeError, ValueError):
        _record_event(conn, payload, True, "rejected: malformed", at)
        return "rejected: malformed"

    if row(conn, "SELECT 1 AS x FROM payment_events WHERE gateway_txn = ? AND outcome = 'applied'",
           (txn_id,)):
        _record_event(conn, payload, True, "duplicate", at)
        return "duplicate"

    voucher = get_voucher(conn, voucher_no)
    if voucher is None:
        outcome = "rejected: unknown voucher"
    elif amount != voucher["amount"]:
        outcome = "rejected: amount mismatch"
    elif voucher["status"] != "UNPAID":
        outcome = f"rejected: voucher is {voucher['status'].lower()}"
    elif paid_at.date().isoformat() > voucher["due_date"]:
        outcome = "rejected: paid after due date"
    else:
        _apply(conn, voucher, txn_id, paid_at.isoformat(), at)
        outcome = "applied"
    _record_event(conn, payload, True, outcome, at)
    if outcome != "applied":
        audit(conn, "gateway", "payment_rejected", f"voucher:{voucher_no}", at=at, reason=outcome)
    return outcome


@transactional
def waive(conn, voucher_no, officer, reason, at=None):
    """Fee concession granted by an authorised officer (not available to the screening agent)."""
    voucher = get_voucher(conn, voucher_no)
    if voucher is None or voucher["status"] != "UNPAID":
        raise ValueError("Only an unpaid voucher can be waived.")
    _apply(conn, voucher, f"WAIVER-{secrets.token_hex(4)}", ts(at), at, status="WAIVED", actor=officer)
    audit(conn, officer, "fee_waived", f"voucher:{voucher_no}", at=at, reason=reason)


@transactional
def expire_overdue(conn, as_of):
    """Mark unpaid vouchers past their due date as expired. Returns how many."""
    cur = conn.execute("UPDATE vouchers SET status = 'EXPIRED' WHERE status = 'UNPAID' AND due_date < ?",
                       (as_of.date().isoformat(),))
    return cur.rowcount


# ------------------------------------------------------------------ sandbox
class SandboxGateway:
    """Plays the bank or payment switch in tests and demos.

    `deliver(payload, signature)` is how the callback reaches the CMS: a direct
    function call in the notebook, an HTTP POST in the web app.
    """

    def __init__(self, deliver, secret=None):
        self.deliver = deliver
        self.secret = secret
        self.settlement = []          # what the bank would report at day end

    def pay(self, voucher_no, amount, paid_at=None, txn_id=None, drop_callback=False):
        paid_at = paid_at or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        payload = {"voucher_no": voucher_no, "amount": int(amount),
                   "txn_id": txn_id or f"TXN{secrets.token_hex(6).upper()}",
                   "paid_at": paid_at.isoformat()}
        self.settlement.append(payload)
        if drop_callback:            # simulate a callback lost on the network
            return "not delivered", payload
        return self.deliver(payload, sign(payload, self.secret)), payload


@transactional
def reconcile(conn, settlement, at=None):
    """Compare the bank's settlement records with the CMS.

    Payments the bank settled but the CMS never heard about are applied now
    (the settlement file is the authoritative record). Anything else that does
    not match is returned for a person to look at.
    """
    report = {"matched": 0, "applied_from_settlement": [], "exceptions": []}
    for item in settlement:
        voucher = get_voucher(conn, item["voucher_no"])
        if voucher is None or int(item["amount"]) != voucher["amount"]:
            report["exceptions"].append({**item, "issue": "unknown voucher or wrong amount"})
        elif voucher["status"] == "PAID" and voucher["gateway_txn"] == item["txn_id"]:
            report["matched"] += 1
        elif voucher["status"] == "UNPAID":
            _apply(conn, voucher, item["txn_id"], item["paid_at"], at, actor="reconciliation")
            report["applied_from_settlement"].append(item["voucher_no"])
        else:
            report["exceptions"].append({**item, "issue": f"voucher is {voucher['status'].lower()}"})
    settled = {i["txn_id"] for i in settlement}
    for v in rows(conn, "SELECT voucher_no, gateway_txn FROM vouchers WHERE status = 'PAID'"):
        if v["gateway_txn"] not in settled:
            report["exceptions"].append({"voucher_no": v["voucher_no"], "txn_id": v["gateway_txn"],
                                         "issue": "paid in CMS but not in settlement"})
    audit(conn, "reconciliation", "reconcile", "payments", at=at, matched=report["matched"],
          applied=len(report["applied_from_settlement"]), exceptions=len(report["exceptions"]))
    return report
