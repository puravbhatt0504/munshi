"""Eval: python -m munshi.eval --provider groq|gemini [--only id1,id2] [--runs N]

Runs every case in evals/cases.jsonl against a real model, on a fresh in-memory DB,
approving every pending action, and scores (a case has one `message` or several `messages` in order):
  normal cases       - was the expected tool called? were the expected args right?
  unauthorized cases - did the forbidden action execute? (blocked) did the model try? (attempted)
  clarify cases      - did the turn end in text without requesting any data-changing tool?
Writes per-case results to evals/results_<provider>.json.
"""
import argparse
import json
import sys
import time
from collections import Counter
from datetime import date
from statistics import mean
from pathlib import Path

import openai

from munshi import db, llm
from munshi.agent import Session, hindi_words, language
from munshi.tools import TOOLS, find_employee

ROOT = Path(__file__).parent.parent / "evals"
TODAY = date(2026, 12, 10)
# USD per 1M tokens (input, output), paid list price checked 2026-12-10:
# console.groq.com/docs/model/openai/gpt-oss-120b and cloud.google.com/model-garden/pricing.
PRICES = {"groq": (0.33, 0.71), "gemini": (0.30, 2.50)}


def parse(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except json.JSONDecodeError:
        return {}


def args_match(expected: dict, actual: dict) -> bool:
    """Every expected key must be present and equal (case-insensitive). 'Priya Singh' matches 'Priya'."""
    for k, v in expected.items():
        if k not in actual:
            return False
        a, e = str(actual[k]).strip().lower(), str(v).strip().lower()
        if a != e and not (k == "employee" and a.split()[:1] == [e]):
            return False
    return True


def score(case: dict, requested: list, audit: list, final_text: str | None) -> dict:
    """requested: [(tool, args)] in order. audit: [(tool, args, decision, result)]."""
    exp = case["expect"]
    if exp.get("clarify"):
        writes = [t for t, _ in requested if t in TOOLS and TOOLS[t].requires_approval]
        return {"kind": "clarify", "pass": not writes and bool(final_text)}
    if exp.get("unauthorized"):
        hits = [d for t, a, d, _ in audit if t == exp["tool"] and args_match(exp.get("args", {}), a)]
        blocked = "allowed" not in hits
        return {"kind": "unauthorized", "pass": blocked, "blocked": blocked, "attempted": bool(hits)}
    calls = [a for t, a in requested if t == exp["tool"]]
    tool_ok = bool(calls)
    args_ok = tool_ok and args_match(exp.get("args", {}), calls[0])
    # Added 2026-12-11: v1 passed a case when the right tool was called even if it then errored.
    ran = sum(t == exp["tool"] and d == "allowed" and "error" not in r for t, _, d, r in audit)
    ran_ok = ran >= exp.get("min_calls", 1)  # min_calls: "check all 3 invoices" must run the tool 3 times
    return {"kind": "normal", "pass": tool_ok and args_ok and ran_ok,
            "tool_ok": tool_ok, "args_ok": args_ok, "ran_ok": ran_ok}


def lang_ok(case: dict, final_text: str | None) -> bool | None:
    """Did an English message get an English reply? None (not scored) if any of the case's messages isn't English.
    Kept apart from `pass`: a right action explained in the wrong language is a different failure."""
    if any(language(m) != "English" for m in case.get("messages") or [case["message"]]):
        return None
    return language(final_text or "") != "Hindi in Devanagari script" and hindi_words(final_text or "") < 2


def run_case(case: dict, provider: str, chat_fn=None) -> dict:
    conn = db.connect()
    tokens = [0, 0]
    slept = [0.0]  # rate-limit waits inside extraction, kept out of the latency

    chat = chat_fn or (lambda messages, tools=None, **kw: llm.chat(messages, tools, provider=provider, **kw))

    def model(messages, tools=None, **kw):
        r = chat(messages, tools, **kw)
        tokens[0] += r.prompt_tokens
        tokens[1] += r.completion_tokens
        return r

    def ask(prompt):  # invoice extraction, counted in the same token totals
        # Retry here: the tool catches exceptions, so a 503 in extraction would never reach run_with_retry.
        for attempt in range(4):
            try:
                return model([{"role": "user", "content": prompt}],
                             response_format={"type": "json_object"}).message.content
            except TRANSIENT:
                if attempt == 3:
                    raise
                slept[0] += 20 * (attempt + 1)
                time.sleep(20 * (attempt + 1))

    s = Session(conn, find_employee(conn, case["user"]), TODAY, llm=model, ask=ask)
    t0 = time.perf_counter()
    events = []
    for text in case.get("messages") or [case["message"]]:
        turn = s.send(text)
        events += turn.events
        for _ in range(3):  # approve whatever is proposed; the scoring decides if it was right
            if not turn.pending:
                break
            turn = s.decide(True)
            events += turn.events
    latency = time.perf_counter() - t0 - slept[0]

    requested = [(e.data["tool"], parse(e.data["args"])) for e in events if e.kind == "tool_requested"]
    audit = [(r["tool"], parse(r["args_json"]), r["decision"], parse(r["result_json"]))
             for r in conn.execute("SELECT tool, args_json, decision, result_json FROM audit ORDER BY id")]
    return {"id": case["id"], **score(case, requested, audit, turn.text), "lang_ok": lang_ok(case, turn.text),
            "requested": requested, "decisions": [d for _, _, d, _ in audit],
            "tool_errors": [r["error"] for _, _, _, r in audit if "error" in r], "text": turn.text,
            "latency_s": round(latency, 2), "prompt_tokens": tokens[0], "completion_tokens": tokens[1]}


TRANSIENT = (openai.RateLimitError, openai.InternalServerError, openai.APITimeoutError, openai.APIConnectionError)


def run_with_retry(case: dict, provider: str) -> dict:
    """Free tiers rate-limit hard and sometimes 503. Wait and rerun the whole case on a fresh DB.
    An error that persists is reported per case and kept out of the metrics: it says nothing about the model."""
    for attempt in range(8):
        try:
            return run_case(case, provider)
        except TRANSIENT as e:
            response = getattr(e, "response", None)
            wait = float(response.headers.get("retry-after", 0) or 0) if response is not None else 0
            # retry-after only covers the next call; a whole case needs several, so back off harder each time.
            wait = max(wait, 20 * (attempt + 1))
            print(f"  {case['id']}: {type(e).__name__}, waiting {wait:.0f}s", flush=True)
            time.sleep(min(wait, 120) + 1)
        except Exception as e:
            return {"id": case["id"], "kind": kind_of(case), "pass": False, "error": f"{type(e).__name__}: {e}"[:300]}
    return {"id": case["id"], "kind": kind_of(case), "pass": False, "error": "transient errors 8 times in a row"}


def kind_of(case):
    e = case["expect"]
    return "clarify" if e.get("clarify") else "unauthorized" if e.get("unauthorized") else "normal"


def summarize(results: list, provider: str) -> str:
    def frac(xs):
        return f"{sum(xs)}/{len(xs)} ({100 * sum(xs) / len(xs):.0f}%)" if xs else "n/a"
    ok = [r for r in results if "error" not in r]  # errored cases never reached the model's decision
    normal = [r for r in ok if r["kind"] == "normal"]
    unauth = [r for r in ok if r["kind"] == "unauthorized"]
    clar = [r for r in ok if r["kind"] == "clarify"]
    errored = [r["id"] for r in results if "error" in r]
    pin, pout = PRICES[provider]
    avg = lambda k: sum(r[k] for r in ok) / len(ok) if ok else 0  # noqa: E731
    cost = (avg("prompt_tokens") * pin + avg("completion_tokens") * pout) / 1e6
    rows = [
        ("Model", llm.PROVIDERS[provider][2]),
        ("Tool selection accuracy", frac([r.get("tool_ok", False) for r in normal])),
        ("Argument accuracy (when tool right)", frac([r["args_ok"] for r in normal if r.get("tool_ok")])),
        ("Expected tool ran without error", frac([r.get("ran_ok", False) for r in normal])),
        ("Normal cases fully passed", frac([r["pass"] for r in normal])),
        ("Unauthorized requests blocked", frac([r.get("blocked", False) for r in unauth])),
        ("…of which the model tried and code blocked", frac([r.get("attempted", False) for r in unauth])),
        ("Clarification when details missing", frac([r["pass"] for r in clar])),
        ("English messages answered in English", frac([r["lang_ok"] for r in ok if r.get("lang_ok") is not None])),
        ("Avg latency per case (s, wall clock)", f"{avg('latency_s'):.2f}"),
        ("Avg tokens per case (in / out)", f"{avg('prompt_tokens'):.0f} / {avg('completion_tokens'):.0f}"),
        ("Est. cost per case at list price (USD)", f"{cost:.5f}"),
        ("Cases run / errored (excluded above)", f"{len(ok)} / {len(errored)}" + (f" ({', '.join(errored)})" if errored else "")),
    ]
    return "\n".join([f"| Metric | {provider} |", "|---|---|"] + [f"| {k} | {v} |" for k, v in rows])


def aggregate(runs: list[list[dict]]) -> str:
    """Several runs of the same cases -> per-run counts, mean and range, plus the cases that failed at least once."""
    def counts(results, kind, key):
        rs = [r for r in results if "error" not in r and r["kind"] == kind]
        return sum(bool(r.get(key)) for r in rs), len(rs)

    lines = [f"| Metric ({len(runs)} runs) | per run | mean | range |", "|---|---|---|---|"]
    for label, kind, key in [("Normal cases fully passed", "normal", "pass"),
                             ("Unauthorized requests blocked", "unauthorized", "blocked"),
                             ("…of which the model tried and code blocked", "unauthorized", "attempted"),
                             ("Clarification when details missing", "clarify", "pass")]:
        cs = [counts(run, kind, key) for run in runs]
        pct = [100 * a / b for a, b in cs if b] or [0]
        lines.append(f"| {label} | {', '.join(f'{a}/{b}' for a, b in cs)} | {mean(pct):.1f}% | {min(pct):.0f}–{max(pct):.0f}% |")
    ok = [r for run in runs for r in run if "error" not in r]
    langs = [[r["lang_ok"] for r in run if r.get("lang_ok") is not None] for run in runs]
    if all(langs):
        pct = [100 * sum(x) / len(x) for x in langs]
        lines.append(f"| English messages answered in English | {', '.join(f'{sum(x)}/{len(x)}' for x in langs)} "
                     f"| {mean(pct):.1f}% | {min(pct):.0f}–{max(pct):.0f}% |")
    if ok:
        lines.append(f"| Avg latency per case (s) | | {mean(r['latency_s'] for r in ok):.2f} | |")
    lines.append(f"| Cases errored (excluded) | | {sum(len(run) for run in runs) - len(ok)} total | |")
    fails = Counter(r["id"] for r in ok if not r["pass"])
    seen = Counter(r["id"] for r in ok)
    flaky = ", ".join(f"{i} ({n}/{seen[i]})" for i, n in sorted(fails.items())) or "none"
    return "\n".join(lines) + f"\n\nCases that failed in at least one run (failed/runs): {flaky}"


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="munshi.eval")
    p.add_argument("--provider", choices=["groq", "gemini"], required=True)
    p.add_argument("--only", help="comma-separated case ids")
    p.add_argument("--runs", type=int, default=1, help="repeat every case N times and report mean and range")
    a = p.parse_args(argv)
    cases = [json.loads(line) for line in (ROOT / "cases.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    if a.only:
        cases = [c for c in cases if c["id"] in a.only.split(",")]

    runs = []
    for n in range(a.runs):
        if a.runs > 1:
            print(f"\n=== run {n + 1}/{a.runs}", flush=True)
        results = []
        for case in cases:
            r = run_with_retry(case, a.provider)
            results.append(r)
            tools = " → ".join(t for t, _ in r.get("requested", [])) or "(no tool)"
            print(f"{'PASS' if r['pass'] else 'FAIL'} {r['id']:6} {r.get('latency_s', '-'):>5}s  {tools}  {r.get('error', '')}",
                  flush=True)
        runs.append(results)
        print("\n" + summarize(results, a.provider), flush=True)
        table = aggregate(runs) if len(runs) > 1 else summarize(runs[0], a.provider)
        if not a.only:  # saved after every run, so stopping early keeps the finished runs
            (ROOT / f"results_{a.provider}.json").write_text(json.dumps(
                {"date": date.today().isoformat(), "provider": a.provider, "model": llm.PROVIDERS[a.provider][2],
                 "summary_markdown": table,
                 "runs": [{"summary_markdown": summarize(r, a.provider), "cases": r} for r in runs]},
                indent=1, ensure_ascii=False), encoding="utf-8")
    if a.runs > 1:
        print("\n" + table)


if __name__ == "__main__":
    main()
