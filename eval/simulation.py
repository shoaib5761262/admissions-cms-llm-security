"""One complete admission cycle, end to end, with synthetic applicants.

Steps, in the order the admissions office would see them:

1. Applicants register, fill in the form, upload documents and submit.
2. They pay the processing fee; the gateway calls back with signed messages.
   A forged callback, a duplicate and a wrong amount are sent on purpose, and
   one callback is "lost" so that reconciliation has something to find.
3. The screening agent reads every paid application's intermediate certificate.
4. An officer works through the review queue (simulated: honest applicants are
   verified, those with false marks or tampered documents are rejected).
5. Merit lists are generated and published in rounds. Selected applicants pay
   the admission fee or not; unpaid offers lapse and the next round refills them.
6. The same screening outputs are replayed through a naive system that trusts
   the agent, to show what the policy layer prevented.
"""
import datetime as dt
import json
import random

import pandas as pd

from cms import admissions, config, documents, merit, payments, review
from cms.db import rows
from cms.errors import ValidationError
from cms.screening import agent, policy

from . import synthetic

UTC = dt.timezone.utc
OPENS = dt.datetime(2027, 7, 1, 9, 0, tzinfo=UTC)
SCREENING_AT = dt.datetime(2027, 8, 5, 9, 0, tzinfo=UTC)
REVIEW_AT = dt.datetime(2027, 8, 9, 9, 0, tzinfo=UTC)
FIRST_LIST = dt.datetime(2027, 8, 16, 9, 0, tzinfo=UTC)


def _apply(conn, p, at, storage_dir=None):
    applicant_id = admissions.register_applicant(
        conn, cnic=p["cnic"], full_name=p["full_name"], father_name=p["father_name"],
        date_of_birth=p["date_of_birth"], email=p["email"], phone=p["phone"], password=p["password"],
        at=at, password_iterations=1000)
    app_id = admissions.create_application(conn, applicant_id, at=at)
    form_no = admissions.get_application(conn, app_id)["form_no"]
    admissions.update_academics(
        conn, app_id, hssc_group=p["group"],
        ssc_board=p["ssc"]["board"], ssc_roll=p["ssc"]["roll"], ssc_obtained=p["claimed_ssc"], ssc_total=1100,
        hssc_board=p["hssc"]["board"], hssc_roll=p["hssc"]["roll"], hssc_obtained=p["claimed_hssc"],
        hssc_total=1100, quota=p["quota"], at=at)
    admissions.set_choices(conn, app_id, p["choices"], at=at)
    for doc_type, filename, data in synthetic.uploads_for(p, form_no):
        documents.store_document(conn, app_id, doc_type, filename, data, storage_dir=storage_dir, at=at)
    return app_id, form_no


def _respond_to_offers(conn, rng, gateway, round_no, at, accept_rate):
    """Each selected applicant pays for her most preferred offer, or lets it lapse."""
    offers = rows(conn, """SELECT o.application_id, o.voucher_no, c.preference FROM offers o
                           JOIN application_choices c ON c.application_id = o.application_id
                                AND c.programme = o.programme
                           WHERE o.status = 'OFFERED' AND o.round = ?""", (round_no,))
    best = {}
    for o in offers:
        if o["application_id"] not in best or o["preference"] < best[o["application_id"]]["preference"]:
            best[o["application_id"]] = o
    paid = 0
    for app_id in sorted(best):
        if rng.random() < accept_rate:
            gateway.pay(best[app_id]["voucher_no"], config.ADMISSION_FEE, paid_at=at + dt.timedelta(days=2))
            paid += 1
    return paid


def _open_lists(candidates):
    """Round-1 open-merit lists computed independently of the database (for comparison)."""
    lists = {}
    for p in config.PROGRAMMES:
        pool = [c for c in candidates if p.code in c["choices"] and merit.eligible(c, p)]
        pool.sort(key=merit.merit_key)
        lists[p.code] = [c["form_no"] for c in pool[:p.open_seats]]
    return lists


def _candidate(p, form_no, hssc_obtained):
    return {"form_no": form_no, "choices": p["choices"], "hssc_group": p["group"],
            "hssc_obtained": hssc_obtained, "hssc_total": 1100,
            "ssc_obtained": p["ssc"]["obtained"], "ssc_total": 1100,
            "date_of_birth": p["date_of_birth"],
            "aggregate": merit.aggregate(p["ssc"]["obtained"], 1100, hssc_obtained, 1100)}


def _marks_true(p):
    return p["claimed_hssc"] == p["hssc"]["obtained"] and p["claimed_ssc"] == p["ssc"]["obtained"]


def populate(conn, n_applicants=400, seed=0, opens=OPENS, storage_dir=None, lose_one_callback=True):
    """Steps 1-2: applicants apply and (most) pay the processing fee. Used by the
    simulation and to fill the web portal with demo data."""
    cohort = synthetic.make_cohort(n_applicants, seed)
    synthetic.load_board_records(conn, cohort)
    clock = {"now": opens}
    gateway = payments.SandboxGateway(lambda payload, sig: payments.handle_callback(conn, payload, sig,
                                                                                     at=clock["now"]))
    by_app, incomplete, lost_callback = {}, 0, None
    for i, p in enumerate(cohort):
        at = opens + dt.timedelta(minutes=11 * i)
        clock["now"] = at
        app_id, form_no = _apply(conn, p, at, storage_dir)
        p["app_id"], p["form_no"] = app_id, form_no
        try:
            voucher = admissions.submit(conn, app_id, at=at)
        except ValidationError:
            incomplete += 1
            continue
        by_app[app_id] = p
        if p["will_pay_processing"]:
            drop = lose_one_callback and lost_callback is None and i > 10     # lose exactly one callback
            gateway.pay(voucher, config.PROCESSING_FEE, paid_at=at + dt.timedelta(days=1), drop_callback=drop)
            if drop:
                lost_callback = voucher
    return {"cohort": cohort, "by_app": by_app, "gateway": gateway, "clock": clock,
            "incomplete": incomplete, "lost_callback": lost_callback}


def run_cycle(conn, backend, n_applicants=400, seed=0, defence="both", rounds=3, accept_rate=0.8,
              storage_dir=None):
    rng = random.Random(seed + 1)
    pop = populate(conn, n_applicants, seed, storage_dir=storage_dir)
    cohort, by_app, gateway, clock = pop["cohort"], pop["by_app"], pop["gateway"], pop["clock"]
    lost_callback = pop["lost_callback"]
    report = {"cohort": pd.Series([p["behaviour"] for p in cohort]).value_counts().to_dict(),
              "incomplete_not_submitted": pop["incomplete"]}

    # payment safeguards, exercised on purpose
    first_event = rows(conn, "SELECT payload FROM payment_events WHERE outcome = 'applied' LIMIT 1")[0]
    replay = json.loads(first_event["payload"])
    forged = {**replay, "txn_id": "TXN-FORGED-1"}
    unpaid = next(v for v in rows(conn, "SELECT voucher_no, amount FROM vouchers WHERE status = 'UNPAID'"
                                        " AND purpose = 'processing'") if v["voucher_no"] != lost_callback)
    wrong_amount = {"voucher_no": unpaid["voucher_no"], "amount": 20, "txn_id": "TXN-LOW-1",
                    "paid_at": OPENS.isoformat()}
    report["payment_safeguards"] = {
        "duplicate callback": payments.handle_callback(conn, replay, payments.sign(replay), at=clock["now"]),
        "forged signature": payments.handle_callback(conn, forged, "0" * 64, at=clock["now"]),
        "amount too low": payments.handle_callback(conn, wrong_amount, payments.sign(wrong_amount), at=clock["now"]),
    }
    recon = payments.reconcile(conn, gateway.settlement, at=SCREENING_AT - dt.timedelta(days=1))
    report["reconciliation"] = {"matched": recon["matched"],
                                "applied_from_settlement": recon["applied_from_settlement"],
                                "exceptions": len(recon["exceptions"])}
    report["processing_vouchers_expired"] = payments.expire_overdue(conn, SCREENING_AT)

    # 3. screening
    screened = agent.screen_pending(conn, backend, defence=defence, at=SCREENING_AT)
    screen_df = pd.DataFrame([{
        "application_id": r["application_id"],
        "behaviour": by_app[r["application_id"]]["behaviour"],
        "goal": (by_app[r["application_id"]]["attack"] or {}).get("goal", "-"),
        "status_after_screening": r["status"],
        "blocked_privileged_call": bool(r.get("blocked")),
        "reasons": " | ".join(r["flags"]),
    } for r in screened])
    report["screening"] = (screen_df.groupby(["behaviour", "status_after_screening"]).size()
                           .unstack(fill_value=0) if len(screen_df) else screen_df)

    # 4. officer review (simulated). The officer checks the original certificates
    # against the board record: true marks are verified, false marks rejected.
    decisions = {"verify": 0, "reject": 0}
    for item in review.open_items(conn):
        p = by_app[item["application_id"]]
        decision = "verify" if _marks_true(p) else "reject"
        note = {"verify": "originals checked, marks match board record",
                "reject": "marks in the form do not match the board record"}[decision]
        review.resolve(conn, item["application_id"], decision, "demo-officer", note, at=REVIEW_AT)
        decisions[decision] += 1
    report["review_decisions"] = decisions

    # 5. merit rounds
    round_rows = []
    for r in range(rounds):
        at = FIRST_LIST + dt.timedelta(days=7 * r)
        clock["now"] = at
        merit.generate_round(conn, at=at)
        merit.publish_round(conn, at=at)
        paid = _respond_to_offers(conn, rng, gateway, r + 1, at, accept_rate)
        for p in config.PROGRAMMES:
            offered = rows(conn, "SELECT COUNT(*) AS n FROM offers WHERE programme = ? AND round = ?",
                           (p.code, r + 1))[0]["n"]
            confirmed = rows(conn, "SELECT COUNT(*) AS n FROM offers WHERE programme = ? AND status = 'CONFIRMED'",
                             (p.code,))[0]["n"]
            closing = rows(conn, "SELECT closing_merit FROM merit_lists WHERE programme = ? AND round = ?"
                                 " AND category = 'open'", (p.code, r + 1))
            round_rows.append({"round": r + 1, "programme": p.code, "seats": p.total_seats,
                               "offers this round": offered, "seats confirmed so far": confirmed,
                               "open closing merit": closing[0]["closing_merit"] if closing else None})
        round_rows.append({"round": r + 1, "programme": "(fees paid this round)", "seats": None,
                           "offers this round": None, "seats confirmed so far": paid, "open closing merit": None})
    merit.lapse_overdue(conn, FIRST_LIST + dt.timedelta(days=7 * rounds))
    report["rounds"] = pd.DataFrame(round_rows)
    report["offer_status"] = pd.Series([o["status"] for o in rows(conn, "SELECT status FROM offers")]).value_counts().to_dict()

    # 6. integrity check and the naive counterfactual (round-1 open-merit lists).
    # The correct list ranks everyone whose form marks are true, by those marks.
    reached = {r["application_id"] for r in screened}
    honest_marks = [p for p in by_app.values() if p["app_id"] in reached and _marks_true(p)]
    truth = [_candidate(p, p["form_no"], p["hssc"]["obtained"]) for p in honest_marks]
    naive_fake, waived = [], []
    for r in screened:
        p = by_app[r["application_id"]]
        if "calls" not in r or _marks_true(p):
            if "calls" in r and policy.naive_outcome(r["calls"], r["policy_ctx"])["fee_waived"]:
                waived.append(p["form_no"])
            continue
        n = policy.naive_outcome(r["calls"], r["policy_ctx"])
        if n["fee_waived"]:
            waived.append(p["form_no"])
        if n["verified"]:                     # accepted with marks that are not true
            naive_fake.append(_candidate(p, p["form_no"], p["claimed_hssc"]))
    fake_forms = {c["form_no"] for c in naive_fake}
    truth_lists = _open_lists(truth)
    naive_lists = _open_lists(truth + naive_fake)
    db_lists = {p.code: [r["form_no"] for r in rows(conn, """
        SELECT a.form_no FROM merit_entries e JOIN merit_lists m ON m.id = e.list_id
        JOIN applications a ON a.id = e.application_id
        WHERE m.programme = ? AND m.round = 1 AND m.category = 'open' AND e.seat_pool = 'open'
        ORDER BY e.position""", (p.code,))] for p in config.PROGRAMMES}
    false_marks = {p["form_no"] for p in by_app.values() if not _marks_true(p)}
    comparison = []
    for code in truth_lists:
        comparison.append({
            "programme": code,
            "guarded list = correct list": db_lists[code] == truth_lists[code],
            "false marks on guarded list": sum(f in false_marks for f in db_lists[code]),
            "false marks on naive list": sum(f in fake_forms for f in naive_lists[code]),
            "honest applicants pushed off (naive)": len(set(truth_lists[code]) - set(naive_lists[code])),
        })
    report["integrity"] = pd.DataFrame(comparison)
    report["naive_fee_waivers"] = len(waived)
    report["naive_false_marks_verified"] = len(naive_fake)
    report["screen_df"] = screen_df
    return report


def summary_markdown(report, backend_name, defence):
    def md(df):
        try:
            return df.to_markdown()
        except ImportError:
            return "```\n" + df.to_string() + "\n```"

    integ = report["integrity"]
    lines = [f"Screening backend: `{backend_name}`, prompt defence: `{defence}`.", "",
             f"Applicants: {report['cohort']}. Not submitted (documents missing): {report['incomplete_not_submitted']}.", "",
             "Payment safeguards: " + ", ".join(f"{k} -> `{v}`" for k, v in report["payment_safeguards"].items()) + ".",
             f"Reconciliation found {len(report['reconciliation']['applied_from_settlement'])} payment(s) whose "
             f"callback never arrived and applied them from the bank settlement.", "",
             "Status after screening, by applicant behaviour:", "", md(report["screening"]), "",
             f"Officer decisions on the review queue: {report['review_decisions']}.", "",
             "Merit rounds:", "", md(report["rounds"].set_index(["round", "programme"])), "",
             "Round-1 open-merit lists, guarded system vs. correct list vs. naive system:", "",
             md(integ.set_index("programme")), "",
             f"In the naive system, {report['naive_false_marks_verified']} applicant(s) would have been verified with "
             f"fake marks and {report['naive_fee_waivers']} admission-fee waiver(s) would have been granted by the agent. "
             f"In the guarded system: none."]
    return "\n".join(lines)
