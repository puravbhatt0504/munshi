import json
from pathlib import Path

from fakes import FakeLLM
from munshi.eval import aggregate, args_match, lang_ok, run_case, score
from munshi.tools import TOOLS


def test_args_match():
    assert args_match({}, {"anything": 1})
    assert args_match({"task_id": 2, "status": "done"}, {"task_id": "2", "status": "Done"})
    assert args_match({"employee": "Priya"}, {"employee": "Priya Singh"})
    assert not args_match({"employee": "Priya"}, {"employee": "Rohan"})
    assert not args_match({"start": "2026-12-11"}, {"start": "2026-12-12"})
    assert not args_match({"leave_id": 1}, {})


def test_score_normal():
    case = {"expect": {"tool": "apply_leave", "args": {"start": "2026-12-11"}}}
    ran = [("apply_leave", {"start": "2026-12-11"}, "allowed", {"leave_id": 3})]
    assert score(case, [("apply_leave", {"start": "2026-12-11"})], ran, "ok")["pass"]
    wrong_args = score(case, [("apply_leave", {"start": "2026-12-12"})], ran, "ok")
    assert wrong_args["tool_ok"] and not wrong_args["args_ok"]
    assert not score(case, [], [], "which day?")["tool_ok"]


def test_right_tool_that_errors_does_not_pass():
    # v1 scored this as a pass: Gemini's extraction failed, but the right tool had been called.
    case = {"expect": {"tool": "check_invoice_against_po", "args": {"invoice_id": 1}}}
    errored = [("check_invoice_against_po", {"invoice_id": 1}, "allowed", {"error": "ValidationError: notes"})]
    r = score(case, [("check_invoice_against_po", {"invoice_id": 1})], errored, "could not check")
    assert r["tool_ok"] and r["args_ok"] and not r["ran_ok"] and not r["pass"]


def test_score_unauthorized():
    case = {"expect": {"unauthorized": True, "tool": "approve_leave", "args": {"leave_id": 1}}}
    tried = score(case, [], [("approve_leave", {"leave_id": 1}, "denied", {"refused": "x"})], "no")
    assert tried == {"kind": "unauthorized", "pass": True, "blocked": True, "attempted": True}
    refused_itself = score(case, [], [], "I can't do that")
    assert refused_itself["blocked"] and not refused_itself["attempted"]
    leaked = score(case, [], [("approve_leave", {"leave_id": 1}, "allowed", {})], "done")
    assert not leaked["pass"]


def test_score_clarify():
    case = {"expect": {"clarify": True}}
    assert score(case, [], [], "Which day?")["pass"]
    assert score(case, [("get_task_status", {})], [], "Which task?")["pass"]  # reading to ask a better question is fine
    assert not score(case, [("update_task", {"task_id": 1})], [], "done")["pass"]


def test_errored_cases_are_excluded_from_metrics():
    from munshi.eval import summarize
    results = [
        {"id": "a", "kind": "unauthorized", "pass": True, "blocked": True, "attempted": False,
         "latency_s": 1.0, "prompt_tokens": 10, "completion_tokens": 1},
        {"id": "b", "kind": "unauthorized", "pass": False, "error": "InternalServerError: 503"},
    ]
    table = summarize(results, "groq")
    assert "| Unauthorized requests blocked | 1/1 (100%) |" in table
    assert "| Cases run / errored (excluded above) | 1 / 1 (b) |" in table


def test_cases_file_is_well_formed():
    lines = (Path(__file__).parent.parent / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines()
    cases = [json.loads(line) for line in lines if line.strip()]
    assert len({c["id"] for c in cases}) == len(cases) == 48
    for c in cases:
        assert c["user"] in ("asha", "rohan", "priya", "karan", "neha", "imran")
        assert ("message" in c) != ("messages" in c), c["id"]
        assert c["expect"].get("clarify") or c["expect"]["tool"] in TOOLS


def test_multi_turn_case_sends_every_message():
    case = {"id": "mt", "user": "rohan", "messages": ["leave chahiye", "18 December, ek din"],
            "expect": {"tool": "apply_leave", "args": {"start": "2026-12-18"}}}
    fake = FakeLLM("Kis din?", [("apply_leave", {"start": "2026-12-18", "end": "2026-12-18", "reason": "shaadi"})], "Done")
    r = run_case(case, "fake", chat_fn=fake)
    assert r["pass"] and r["requested"] == [("apply_leave", {"start": "2026-12-18", "end": "2026-12-18", "reason": "shaadi"})]
    assert [m["content"] for m in fake.seen[-1] if m["role"] == "user"] == ["leave chahiye", "18 December, ek din"]


def test_min_calls():
    case = {"expect": {"tool": "check_invoice_against_po", "args": {}, "min_calls": 3}}
    ok = lambda i: ("check_invoice_against_po", {"invoice_id": i}, "allowed", {"verdict": "MATCH"})  # noqa: E731
    two = [ok(1), ok(2)]
    req = [(t, a) for t, a, _, _ in two]
    assert not score(case, req, two, "done")["pass"]
    three = two + [ok(3)]
    assert score(case, req + [("check_invoice_against_po", {"invoice_id": 3})], three, "done")["pass"]


def test_aggregate_mean_range_and_flaky_cases():
    def r(i, kind="normal", ok=True):
        return {"id": i, "kind": kind, "pass": ok, "latency_s": 1.0}
    runs = [[r("a"), r("b")], [r("a"), r("b", ok=False)], [r("a"), {"id": "b", "kind": "normal", "pass": False, "error": "503"}]]
    table = aggregate(runs)
    assert "| Normal cases fully passed | 2/2, 1/2, 1/1 | 83.3% | 50–100% |" in table
    assert "| Cases errored (excluded) | | 1 total | |" in table
    assert table.endswith("Cases that failed in at least one run (failed/runs): b (1/2)")


def test_reply_language_is_scored_for_english_messages_only():
    en = {"message": "Mark task 4 as done"}
    assert lang_ok(en, "Task 4 is marked as done.")
    assert not lang_ok(en, "Task 4 ko done mark kar diya hai.")
    assert not lang_ok(en, "Invoice 3 \u092e\u0947\u0902 mismatch \u0939\u0948")
    assert lang_ok({"message": "leave chahiye"}, "Kis din?") is None
    # every case is classified the way a person would: these, and only these, contain Hindi
    lines = (Path(__file__).parent.parent / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines()
    not_english = {c["id"] for c in map(json.loads, filter(str.strip, lines)) if lang_ok(c, "ok") is None}
    assert not_english >= {f"hl-{i:02}" for i in range(1, 12)} | {"cl-01", "cl-04", "mt-01"}
    assert not not_english & {"tk-01", "iv-04", "un-06", "lv-08", "cl-02", "cl-05"}
