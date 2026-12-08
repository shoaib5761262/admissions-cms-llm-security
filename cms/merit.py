"""Merit calculation, merit lists, offers and later rounds.

The process copies how public universities in Pakistan, FJWU included, run
undergraduate admissions:

* Each programme has its own merit list. An applicant who chose three
  programmes can appear on all three lists in the same round, and receives a
  separate admission-fee voucher for each.
* A selection is provisional. If the fee is not paid by the due date the offer
  lapses and the seat goes back into the pool.
* After the fee deadline the next merit list ("2nd merit list", "3rd merit
  list", ...) offers the freed seats to the next applicants in order of merit.
* Reserved (quota) seats have their own lists. Quota applicants compete on the
  open list first; only those not selected there compete for quota seats, so a
  strong quota applicant does not use up a reserved seat. Reserved seats that
  cannot be filled are released to open merit in the same round.

Each offer records the seat pool it uses ('open' or a quota category), so
seats are counted exactly and a programme can never be over-filled.

Merit lists are generated as drafts, checked, then published. A published list
is never edited: its SHA-256 fingerprint is stored, and any correction goes
into the next list.
"""
import datetime as dt
import hashlib
from decimal import ROUND_HALF_UP, Decimal

from . import admissions, config, payments
from .db import audit, row, rows, transactional, ts
from .errors import StateError

ACTIVE = ("OFFERED", "CONFIRMED")


def aggregate(ssc_obtained, ssc_total, hssc_obtained, hssc_total, weights=None):
    """Merit percentage, exact to config.MERIT_DECIMALS places (Decimal, no float error)."""
    w = weights or config.MERIT_WEIGHTS
    value = (Decimal(ssc_obtained) / Decimal(ssc_total) * Decimal(w["ssc"])
             + Decimal(hssc_obtained) / Decimal(hssc_total) * Decimal(w["hssc"])) * 100
    return value.quantize(Decimal(1).scaleb(-config.MERIT_DECIMALS), rounding=ROUND_HALF_UP)


def merit_key(c):
    """Sort order: merit, then intermediate %, then matric %, then the older applicant,
    then form number, so that the order is fully determined and repeatable."""
    return (-c["aggregate"],
            -Decimal(c["hssc_obtained"]) / Decimal(c["hssc_total"]),
            -Decimal(c["ssc_obtained"]) / Decimal(c["ssc_total"]),
            c["date_of_birth"],
            c["form_no"])


@transactional
def store_aggregate(conn, app_id):
    a = row(conn, "SELECT * FROM applications WHERE id = ?", (app_id,))
    agg = aggregate(a["ssc_obtained"], a["ssc_total"], a["hssc_obtained"], a["hssc_total"])
    conn.execute("UPDATE applications SET aggregate = ? WHERE id = ?", (str(agg), app_id))
    return agg


def eligible(app, programme):
    if app["hssc_group"] not in programme.allowed_groups:
        return False
    return Decimal(app["hssc_obtained"]) * 100 / Decimal(app["hssc_total"]) >= Decimal(str(programme.min_hssc_pct))


def _offers_of(conn, app_id):
    return rows(conn, "SELECT o.*, c.preference FROM offers o LEFT JOIN application_choices c"
                      " ON c.application_id = o.application_id AND c.programme = o.programme"
                      " WHERE o.application_id = ?", (app_id,))


def candidate_pool(conn, programme_code):
    """Verified, eligible applicants who can still be offered this programme, in merit order."""
    p = config.PROGRAMME_BY_CODE[programme_code]
    candidates = rows(conn, """
        SELECT a.*, c.preference, ap.date_of_birth, ap.full_name, ap.father_name
        FROM applications a
        JOIN application_choices c ON c.application_id = a.id AND c.programme = ?
        JOIN applicants ap ON ap.id = a.applicant_id
        WHERE a.status = 'VERIFIED'""", (programme_code,))
    pool = []
    for c in candidates:
        if not eligible(c, p):
            continue
        offers = _offers_of(conn, c["id"])
        if any(o["programme"] == programme_code for o in offers):
            continue          # already offered here: holds it, or it lapsed (candidature cancelled)
        if any(o["status"] in ACTIVE and o["preference"] is not None and o["preference"] < c["preference"]
               for o in offers):
            continue          # already holds an offer she prefers
        c["aggregate"] = aggregate(c["ssc_obtained"], c["ssc_total"], c["hssc_obtained"], c["hssc_total"])
        pool.append(c)
    pool.sort(key=merit_key)
    return pool


def vacancies(conn, programme_code):
    p = config.PROGRAMME_BY_CODE[programme_code]
    taken = {r["seat_pool"]: r["n"] for r in rows(
        conn, "SELECT seat_pool, COUNT(*) AS n FROM offers WHERE programme = ? AND status IN (?, ?)"
              " GROUP BY seat_pool", (programme_code, *ACTIVE))}
    vac = {"open": max(0, p.open_seats - taken.get("open", 0))}
    for category, seats in p.quota_seats.items():
        vac[category] = max(0, seats - taken.get(category, 0))
    return vac


def next_round(conn):
    """Rounds are institution-wide: the 2nd merit list of every programme is published together."""
    r = row(conn, "SELECT MAX(round) AS r FROM merit_lists WHERE published_at IS NOT NULL")
    return (r["r"] or 0) + 1


def _generate_for(conn, programme_code, round_no, at, actor):
    pool = candidate_pool(conn, programme_code)
    vac = vacancies(conn, programme_code)

    selected = {}                                   # category -> [(candidate, seat_pool)]
    taken = set()
    selected["open"] = [(c, "open") for c in pool[:vac["open"]]]
    taken.update(c["id"] for c, _ in selected["open"])
    released = []
    for category in config.QUOTA_CATEGORIES:
        if category not in vac:
            continue
        claimants = [c for c in pool if c["quota"] == category and c["id"] not in taken]
        chosen = claimants[:vac[category]]
        selected[category] = [(c, category) for c in chosen]
        taken.update(c["id"] for c in chosen)
        released += [category] * (vac[category] - len(chosen))
    # unfilled reserved seats go to the next applicants on open merit
    rest = [c for c in pool if c["id"] not in taken]
    for c, seat_pool in zip(rest, released):
        selected["open"].append((c, seat_pool))

    summary = {"programme": programme_code, "round": round_no, "vacancies": vac,
               "released_quota_seats": len(released), "lists": {}}
    for category, entries in selected.items():
        if category != "open" and not entries:
            continue
        cur = conn.execute(
            "INSERT INTO merit_lists (programme, category, round, formula, generated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (programme_code, category, round_no, config.MERIT_FORMULA_VERSION, ts(at)))
        for position, (c, seat_pool) in enumerate(entries, start=1):
            conn.execute("INSERT INTO merit_entries VALUES (?, ?, ?, ?, ?)",
                         (cur.lastrowid, c["id"], position, str(c["aggregate"]), seat_pool))
        summary["lists"][category] = len(entries)
    audit(conn, actor, "generate_merit_list", f"programme:{programme_code}", at=at, **summary)
    return summary


@transactional
def generate_round(conn, at=None, actor="admissions-office"):
    """Draft the next merit list of every programme.

    All drafts are computed from the same state, before any of them is
    published. Publishing one programme first would change who is still
    available for the next one, and the result would depend on the order in
    which programmes happen to be processed.
    """
    lapse_overdue(conn, at)
    round_no = next_round(conn)
    for old in rows(conn, "SELECT id FROM merit_lists WHERE published_at IS NULL"):
        conn.execute("DELETE FROM merit_entries WHERE list_id = ?", (old["id"],))
        conn.execute("DELETE FROM merit_lists WHERE id = ?", (old["id"],))
    return [_generate_for(conn, p.code, round_no, at, actor) for p in config.PROGRAMMES]


def _fingerprint(conn, list_id):
    lines = [f"{r['form_no']}|{r['position']}|{r['aggregate']}|{r['seat_pool']}" for r in rows(
        conn, "SELECT a.form_no, e.position, e.aggregate, e.seat_pool FROM merit_entries e"
              " JOIN applications a ON a.id = e.application_id WHERE e.list_id = ? ORDER BY e.position",
        (list_id,))]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


@transactional
def publish_round(conn, at=None, actor="admissions-office"):
    """Publish all draft lists: fix their fingerprint, create offers and admission-fee vouchers."""
    drafts = rows(conn, "SELECT * FROM merit_lists WHERE published_at IS NULL ORDER BY programme, id")
    if not drafts:
        raise StateError("There is no draft merit list to publish.")
    for lst in drafts:
        entries = rows(conn, "SELECT * FROM merit_entries WHERE list_id = ? ORDER BY position", (lst["id"],))
        closing = entries[-1]["aggregate"] if entries else None
        conn.execute("UPDATE merit_lists SET published_at = ?, closing_merit = ?, sha256 = ? WHERE id = ?",
                     (ts(at), closing, _fingerprint(conn, lst["id"]), lst["id"]))
        for e in entries:
            voucher = payments.issue_voucher(conn, e["application_id"], "admission", config.ADMISSION_FEE,
                                             programme=lst["programme"], at=at)
            conn.execute(
                "INSERT INTO offers (application_id, programme, seat_pool, round, list_id, voucher_no,"
                " status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'OFFERED', ?, ?)",
                (e["application_id"], lst["programme"], e["seat_pool"], lst["round"], lst["id"], voucher,
                 ts(at), ts(at)))
    audit(conn, actor, "publish_merit_round", "merit_lists", at=at, lists=[d["id"] for d in drafts])
    return [d["id"] for d in drafts]


def draft_lists(conn):
    return rows(conn, "SELECT m.*, (SELECT COUNT(*) FROM merit_entries e WHERE e.list_id = m.id) AS n"
                      " FROM merit_lists m WHERE published_at IS NULL ORDER BY programme, category")


def _set_offer(conn, offer_id, status, at):
    conn.execute("UPDATE offers SET status = ?, updated_at = ? WHERE id = ?", (status, ts(at), offer_id))


@transactional
def confirm_offer(conn, voucher_no, at=None):
    """Called when an admission-fee voucher is paid."""
    offer = row(conn, "SELECT * FROM offers WHERE voucher_no = ?", (voucher_no,))
    if offer is None or offer["status"] != "OFFERED":
        raise StateError("No open offer for this voucher.")
    _set_offer(conn, offer["id"], "CONFIRMED", at)
    mine = {o["programme"]: o for o in _offers_of(conn, offer["application_id"])}
    my_pref = mine[offer["programme"]]["preference"]
    for o in mine.values():
        if o["id"] == offer["id"]:
            continue
        if o["status"] == "CONFIRMED":                       # moved to another programme
            _set_offer(conn, o["id"], "TRANSFERRED", at)
        elif o["status"] == "OFFERED" and o["preference"] > my_pref:
            _set_offer(conn, o["id"], "DECLINED", at)        # she took a programme she prefers
            conn.execute("UPDATE vouchers SET status = 'CANCELLED' WHERE voucher_no = ? AND status = 'UNPAID'",
                         (o["voucher_no"],))
    audit(conn, f"application:{offer['application_id']}", "confirm_offer", f"programme:{offer['programme']}",
          at=at, round=offer["round"], seat_pool=offer["seat_pool"])


@transactional
def lapse_overdue(conn, as_of=None):
    """Offers whose admission fee was not paid by the due date lapse; the seat is freed."""
    as_of = as_of or dt.datetime.now(dt.timezone.utc)
    overdue = rows(conn, "SELECT o.id, o.voucher_no FROM offers o JOIN vouchers v ON v.voucher_no = o.voucher_no"
                         " WHERE o.status = 'OFFERED' AND v.status = 'UNPAID' AND v.due_date < ?",
                   (as_of.date().isoformat(),))
    for o in overdue:
        _set_offer(conn, o["id"], "LAPSED", as_of)
        conn.execute("UPDATE vouchers SET status = 'EXPIRED' WHERE voucher_no = ?", (o["voucher_no"],))
    return len(overdue)


# ------------------------------------------------------------------ viewing
def published_lists(conn, programme_code=None):
    sql = ("SELECT m.*, (SELECT COUNT(*) FROM merit_entries e WHERE e.list_id = m.id) AS n"
           " FROM merit_lists m WHERE published_at IS NOT NULL")
    params = ()
    if programme_code:
        sql += " AND programme = ?"
        params = (programme_code,)
    return rows(conn, sql + " ORDER BY programme, round, category", params)


def list_entries(conn, list_id, published_only=True):
    lst = row(conn, "SELECT * FROM merit_lists WHERE id = ?", (list_id,))
    if lst is None or (published_only and lst["published_at"] is None):
        return None, []
    entries = rows(conn, """
        SELECT e.position, e.aggregate, e.seat_pool, a.form_no, ap.full_name, ap.father_name
        FROM merit_entries e JOIN applications a ON a.id = e.application_id
        JOIN applicants ap ON ap.id = a.applicant_id
        WHERE e.list_id = ? ORDER BY e.position""", (list_id,))
    return lst, entries


def applicant_results(conn, app_id):
    """What an applicant sees when she checks the merit lists."""
    app = admissions.get_application(conn, app_id)
    results = []
    for pref, code in enumerate(app["choices"], start=1):
        p = config.PROGRAMME_BY_CODE[code]
        hit = row(conn, """
            SELECT m.round, m.category, m.closing_merit, e.position, e.aggregate, o.status AS offer_status,
                   o.voucher_no, v.due_date, v.amount
            FROM merit_entries e JOIN merit_lists m ON m.id = e.list_id
            LEFT JOIN offers o ON o.list_id = m.id AND o.application_id = e.application_id
            LEFT JOIN vouchers v ON v.voucher_no = o.voucher_no
            WHERE e.application_id = ? AND m.programme = ? AND m.published_at IS NOT NULL
            ORDER BY m.round DESC LIMIT 1""", (app_id, code))
        latest = row(conn, "SELECT MAX(round) AS r, MIN(CAST(closing_merit AS REAL)) AS c FROM merit_lists"
                           " WHERE programme = ? AND category = 'open' AND published_at IS NOT NULL", (code,))
        results.append({"preference": pref, "programme": code, "programme_name": p.name,
                        "selected": hit is not None, "detail": hit,
                        "lists_published": latest["r"] or 0,
                        "lowest_closing_merit": latest["c"]})
    return {"form_no": app["form_no"], "status": app["status"], "aggregate": app["aggregate"],
            "results": results}
