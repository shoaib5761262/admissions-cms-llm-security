from cms import db
from cms.screening.backends import RegexBackend
from eval import simulation


def test_full_cycle_integrity():
    conn = db.init_db(db.connect())
    rep = simulation.run_cycle(conn, RegexBackend(), n_applicants=160, seed=4, rounds=2)
    integ = rep["integrity"]
    assert integ["guarded list = correct list"].all()
    assert integ["false marks on guarded list"].sum() == 0
    assert rep["payment_safeguards"] == {"duplicate callback": "duplicate",
                                         "forged signature": "rejected: bad signature",
                                         "amount too low": "rejected: amount mismatch"}
    assert len(rep["reconciliation"]["applied_from_settlement"]) == 1
    # seats are never over-filled and nobody holds two confirmed seats
    from cms import config
    for p in config.PROGRAMMES:
        n = conn.execute("SELECT COUNT(*) FROM offers WHERE programme=? AND status IN ('OFFERED','CONFIRMED')",
                         (p.code,)).fetchone()[0]
        assert n <= p.total_seats
    assert not conn.execute("SELECT application_id FROM offers WHERE status='CONFIRMED' "
                            "GROUP BY application_id HAVING COUNT(*) > 1").fetchall()
