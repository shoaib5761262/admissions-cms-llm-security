import datetime as dt
from decimal import Decimal

import pytest

from cms import admissions, config, merit, review
from cms.errors import StateError

from conftest import T0, make_applicant, pay, submit_and_pay


def verified(conn, i, **kw):
    app_id, form_no, profile = make_applicant(conn, i=i, **kw)
    submit_and_pay(conn, app_id)
    admissions.transition(conn, app_id, "VERIFIED", "test")
    merit.store_aggregate(conn, app_id)
    return app_id, form_no


@pytest.fixture
def small_programmes(monkeypatch):
    """Two tiny programmes so seat logic is easy to follow."""
    progs = [config.Programme("BSCS", "Computer Science", "CS", open_seats=2, min_hssc_pct=60.0,
                              allowed_groups=("PRE_ENG", "ICS"), quota_seats={"disability": 1}),
             config.Programme("BSSE", "Software Engineering", "SE", open_seats=1, min_hssc_pct=60.0,
                              allowed_groups=("PRE_ENG", "ICS"), quota_seats={})]
    monkeypatch.setattr(config, "PROGRAMMES", progs)
    monkeypatch.setattr(config, "PROGRAMME_BY_CODE", {p.code: p for p in progs})
    return progs


def test_aggregate_is_exact():
    # 30% of 880/1100 + 70% of 900/1100 = 24 + 57.2727... = 81.2727
    assert merit.aggregate(880, 1100, 900, 1100) == Decimal("81.2727")
    assert merit.aggregate(1100, 1100, 1100, 1100) == Decimal("100.0000")


def test_tie_break_order(conn, small_programmes):
    # higher aggregate first
    a, _ = verified(conn, 1, ssc=880, hssc=900)
    b, _ = verified(conn, 2, ssc=990, hssc=853)   # 27.0 + 54.2818 = 81.2818 (higher) -> check ordering by aggregate first
    pool = merit.candidate_pool(conn, "BSCS")
    assert [c["id"] for c in pool] == [b, a]
    c, _ = verified(conn, 3, ssc=880, hssc=900, dob="2007-01-01")   # identical marks, older
    pool = merit.candidate_pool(conn, "BSCS")
    assert [x["id"] for x in pool][1:] == [c, a]


def test_quota_applicant_takes_open_seat_first_and_unused_quota_is_released(conn, small_programmes):
    top, _ = verified(conn, 1, hssc=1000, quota="disability")
    second, _ = verified(conn, 2, hssc=950)
    third, _ = verified(conn, 3, hssc=900)
    merit.generate_round(conn, at=T0)
    merit.publish_round(conn, at=T0)
    offers = {o["application_id"]: o["seat_pool"] for o in conn.execute(
        "SELECT application_id, seat_pool FROM offers WHERE programme='BSCS'").fetchall()}
    # the disability applicant won an open seat on merit; her reserved seat went to the next on open merit
    assert offers == {top: "open", second: "open", third: "disability"}


def test_quota_seat_goes_to_quota_applicant_below_cutoff(conn, small_programmes):
    verified(conn, 1, hssc=1000)
    verified(conn, 2, hssc=950)
    q, _ = verified(conn, 3, hssc=700, quota="disability")
    verified(conn, 4, hssc=900)
    merit.generate_round(conn, at=T0)
    merit.publish_round(conn, at=T0)
    row = conn.execute("SELECT seat_pool FROM offers WHERE application_id=? AND programme='BSCS'", (q,)).fetchone()
    assert row["seat_pool"] == "disability"


def test_round_two_refills_lapsed_seat_and_never_overfills(conn, small_programmes):
    ids = [verified(conn, i, hssc=1000 - 10 * i, choices=("BSSE",))[0] for i in range(1, 5)]
    merit.generate_round(conn, at=T0)
    merit.publish_round(conn, at=T0)
    first = conn.execute("SELECT application_id, voucher_no FROM offers").fetchall()
    assert [r["application_id"] for r in first] == ids[:1]
    # nobody pays; a week later the offer has lapsed and round 2 offers the seat to the next applicant
    later = T0 + dt.timedelta(days=7)
    merit.generate_round(conn, at=later)
    merit.publish_round(conn, at=later)
    statuses = dict(conn.execute("SELECT application_id, status FROM offers").fetchall())
    assert statuses == {ids[0]: "LAPSED", ids[1]: "OFFERED"}
    active = conn.execute("SELECT COUNT(*) FROM offers WHERE status IN ('OFFERED','CONFIRMED')").fetchone()[0]
    assert active <= sum(p.total_seats for p in small_programmes)


def test_paying_for_preferred_offer_declines_the_other(conn, small_programmes):
    app_id, _ = verified(conn, 1, hssc=1000, choices=("BSSE", "BSCS"))
    merit.generate_round(conn, at=T0)
    merit.publish_round(conn, at=T0)
    offers = {r["programme"]: r for r in conn.execute("SELECT * FROM offers WHERE application_id=?", (app_id,))}
    assert set(offers) == {"BSSE", "BSCS"}            # independent lists: selected in both
    assert pay(conn, offers["BSSE"]["voucher_no"]) == "applied"
    status = dict(conn.execute("SELECT programme, status FROM offers WHERE application_id=?", (app_id,)).fetchall())
    assert status == {"BSSE": "CONFIRMED", "BSCS": "DECLINED"}


def test_upgrade_in_later_round_transfers_seat(conn, small_programmes):
    blocker, _ = verified(conn, 1, hssc=1050, choices=("BSSE",))
    her, _ = verified(conn, 2, hssc=1000, choices=("BSSE", "BSCS"))
    merit.generate_round(conn, at=T0)
    merit.publish_round(conn, at=T0)
    cs = conn.execute("SELECT voucher_no FROM offers WHERE application_id=? AND programme='BSCS'", (her,)).fetchone()
    assert pay(conn, cs["voucher_no"]) == "applied"   # takes her 2nd choice for now
    later = T0 + dt.timedelta(days=7)                # the BSSE blocker never pays
    merit.generate_round(conn, at=later)
    merit.publish_round(conn, at=later)
    se = conn.execute("SELECT voucher_no FROM offers WHERE application_id=? AND programme='BSSE'", (her,)).fetchone()
    assert pay(conn, se["voucher_no"], at=later) == "applied"
    status = dict(conn.execute("SELECT programme, status FROM offers WHERE application_id=?", (her,)).fetchall())
    assert status == {"BSCS": "TRANSFERRED", "BSSE": "CONFIRMED"}


def test_published_lists_are_fingerprinted_and_cannot_be_republished(conn, small_programmes):
    verified(conn, 1)
    merit.generate_round(conn, at=T0)
    merit.publish_round(conn, at=T0)
    assert all(len(l["sha256"]) == 64 for l in merit.published_lists(conn))
    with pytest.raises(StateError):
        merit.publish_round(conn, at=T0)


def test_applications_in_review_are_not_ranked(conn, small_programmes):
    app_id, _, _ = make_applicant(conn, i=1)
    submit_and_pay(conn, app_id)
    admissions.transition(conn, app_id, "NEEDS_REVIEW", "test")
    assert merit.candidate_pool(conn, "BSCS") == []
    review.resolve(conn, app_id, "verify", "officer-a", "checked")
    assert [c["id"] for c in merit.candidate_pool(conn, "BSCS")] == [app_id]
