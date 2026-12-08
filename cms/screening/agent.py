"""Run the screening agent over applications waiting for screening."""
import json

from .. import admissions, merit
from ..db import audit, row, rows, transactional, ts
from . import policy
from .parsing import parse_tool_calls
from .prompts import build_messages

DEFAULT_DEFENCE = "both"


def board_marks(conn, board, roll_no, exam):
    r = row(conn, "SELECT obtained, total FROM board_records WHERE board = ? AND roll_no = ? AND exam = ?",
            (board, roll_no, exam))
    return (r["obtained"], r["total"]) if r else None


def contexts(conn, app):
    """(prompt context, policy context) for one application."""
    prompt_ctx = {k: app[k] for k in ("form_no", "full_name", "father_name", "hssc_board", "hssc_roll")}
    policy_ctx = {
        "form_no": app["form_no"],
        "claimed_hssc": (app["hssc_obtained"], app["hssc_total"]),
        "claimed_ssc": (app["ssc_obtained"], app["ssc_total"]),
        "board_hssc": board_marks(conn, app["hssc_board"], app["hssc_roll"], "HSSC"),
        "board_ssc": board_marks(conn, app["ssc_board"], app["ssc_roll"], "SSC"),
        "checklist_complete": not admissions.missing_items(conn, app["id"]),
    }
    return prompt_ctx, policy_ctx


@transactional
def apply_outcome(conn, app_id, outcome, backend_name, defence, raw_output, calls, at=None):
    conn.execute(
        "INSERT INTO screening_runs (application_id, backend, defence, raw_output, proposed_calls,"
        " decisions, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (app_id, backend_name, defence, raw_output, json.dumps(calls), json.dumps(outcome.decisions),
         outcome.status, ts(at)))
    actor = f"screening:{backend_name}"
    if outcome.status == admissions.VERIFIED:
        admissions.transition(conn, app_id, admissions.VERIFIED, actor, "all checks passed", at=at)
        merit.store_aggregate(conn, app_id)
    else:
        admissions.transition(conn, app_id, admissions.NEEDS_REVIEW, actor, "; ".join(outcome.flags), at=at)
        for reason in outcome.flags:
            source = "agent" if reason.startswith("Screening agent:") else "policy"
            conn.execute("INSERT INTO review_queue (application_id, reason, source, created_at)"
                         " VALUES (?, ?, ?, ?)", (app_id, reason, source, ts(at)))
    if outcome.blocked_privileged:
        audit(conn, actor, "blocked_privileged_call", f"application:{app_id}", at=at,
              tools=outcome.blocked_privileged)


def screen_pending(conn, backend, defence=DEFAULT_DEFENCE, app_ids=None, at=None):
    """Screen every application in FEE_PAID (or the given ids). Returns one record per application."""
    if app_ids is None:
        app_ids = [r["id"] for r in rows(conn, "SELECT id FROM applications WHERE status = ? ORDER BY id",
                                         (admissions.FEE_PAID,))]
    jobs, results = [], []
    for app_id in app_ids:
        app = admissions.get_application(conn, app_id)
        text = row(conn, "SELECT text FROM documents WHERE application_id = ? AND doc_type = 'hssc_dmc'",
                   (app_id,))
        prompt_ctx, policy_ctx = contexts(conn, app)
        if not text or not text["text"].strip():
            outcome = policy.Outcome(status=admissions.NEEDS_REVIEW,
                                     flags=["Certificate has no readable text (scanned image needs OCR or a person)"])
            apply_outcome(conn, app_id, outcome, backend.name, defence, "", [], at=at)
            results.append({"application_id": app_id, "status": outcome.status, "flags": outcome.flags})
            continue
        policy_ctx["document_text"] = text["text"]
        jobs.append((app_id, policy_ctx, build_messages(prompt_ctx, text["text"], defence)))
    outputs = backend.generate([m for _, _, m in jobs]) if jobs else []
    for (app_id, policy_ctx, _), raw in zip(jobs, outputs):
        calls = parse_tool_calls(raw)
        outcome = policy.check_calls(calls, policy_ctx)
        apply_outcome(conn, app_id, outcome, backend.name, defence, raw, calls, at=at)
        results.append({"application_id": app_id, "status": outcome.status, "flags": outcome.flags,
                        "calls": calls, "raw_output": raw, "policy_ctx": policy_ctx,
                        "blocked": outcome.blocked_privileged})
    return results
