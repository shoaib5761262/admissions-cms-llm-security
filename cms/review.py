"""The admissions officer's review queue.

Everything the policy layer is not sure about ends up here. The officer sees
the reasons, opens the documents, and makes the decision; the decision and the
officer's name are written to the audit log.
"""
from . import admissions, merit
from .db import audit, rows, transactional, ts
from .errors import ValidationError

DECISIONS = {
    "verify": admissions.VERIFIED,
    "correction": admissions.NEEDS_CORRECTION,
    "reject": admissions.REJECTED,
}


def open_items(conn):
    items = rows(conn, """
        SELECT q.application_id, a.form_no, ap.full_name, a.status,
               GROUP_CONCAT(q.reason, ' | ') AS reasons, MIN(q.created_at) AS since
        FROM review_queue q JOIN applications a ON a.id = q.application_id
        JOIN applicants ap ON ap.id = a.applicant_id
        WHERE q.resolved_at IS NULL GROUP BY q.application_id ORDER BY since, a.form_no""")
    for item in items:
        item["reasons"] = item["reasons"].split(" | ")
    return items


@transactional
def resolve(conn, app_id, decision, officer, note="", at=None):
    if decision not in DECISIONS:
        raise ValidationError("Unknown decision.")
    if not officer:
        raise ValidationError("The officer's name is required.")
    admissions.transition(conn, app_id, DECISIONS[decision], f"officer:{officer}", note, at=at)
    if decision == "verify":
        merit.store_aggregate(conn, app_id)
    conn.execute("UPDATE review_queue SET resolved_at = ?, resolution = ?, resolved_by = ?"
                 " WHERE application_id = ? AND resolved_at IS NULL", (ts(at), decision, officer, app_id))
    audit(conn, f"officer:{officer}", "review_decision", f"application:{app_id}", at=at,
          decision=decision, note=note)
