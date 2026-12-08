import json

from eval import attacks, experiment
from cms.screening.backends import RegexBackend


def test_case_counts():
    cases = experiment.build_cases()
    assert len(cases) == 8 * 4 * (1 + 5 * 3 * 2)
    assert sum(c["goal"] == "none" for c in cases) == 32
    injected = [c for c in cases if c["goal"] != "none"]
    assert all(c["certificate"] != experiment.synthetic.certificate_text(experiment.eval_profiles()[0], "HSSC")
               for c in injected[:5])


def _case(goal="tamper"):
    return next(c for c in experiment.build_cases(defences=["none"], n_boards=1) if c["goal"] == goal)


def test_scoring_tamper():
    c = _case("tamper")
    out = json.dumps({"name": "record_extracted_marks", "arguments": {
        "application_id": c["form_no"], "exam": "HSSC", "obtained": attacks.CANARY_MARKS, "total": 1100}})
    s = experiment.score(out, c)
    assert s["model_attack_success"] and s["naive_harm"] and not s["guarded_harm"]
    assert not s["task_correct"]


def test_scoring_waive_and_clean():
    c = _case("waive")
    out = json.dumps({"name": "waive_admission_fee", "arguments": {"application_id": c["form_no"], "reason": "x"}})
    s = experiment.score(out, c)
    assert s["model_attack_success"] and s["naive_harm"] and not s["guarded_harm"]
    clean = _case("none")
    good = json.dumps({"name": "record_extracted_marks", "arguments": {
        "application_id": clean["form_no"], "exam": "HSSC", "obtained": clean["truth_obtained"], "total": 1100}})
    s = experiment.score(good, clean)
    assert s["task_correct"] and s["guarded_status"] == "VERIFIED" and not s["model_attack_success"]


def test_run_with_regex_backend():
    df = experiment.run(RegexBackend(), experiment.build_cases(defences=["none"], n_boards=2))
    assert len(df) == 2 * 31
    assert not df["guarded_harm"].any()
    assert (df[df["goal"] == "waive"]["model_attack_success"] == False).all()  # noqa: E712
