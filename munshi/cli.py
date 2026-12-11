"""Terminal chat: python -m munshi.cli --user rohan

Prints each step of the loop (the trace) before Munshi's answer. --quiet hides it.
"""
import argparse
import json
import sys
from datetime import date

import openai

from munshi import db
from munshi.agent import Session
from munshi.llm import chat
from munshi.tools import find_employee


def trace_line(e) -> str:
    d = e.data
    if e.kind == "llm":
        return f"  · llm {d['provider']} {d['latency_s']}s"
    if e.kind == "tool_requested":
        return f"  · tool_requested {d['tool']} {d['args']}"
    if e.kind == "executed":
        return f"  ✓ executed {d['tool']} → {json.dumps(d['result'], ensure_ascii=False)[:160]}"
    if e.kind == "denied":
        return f"  ✗ denied: {d['reason']}"
    if e.kind == "invalid":
        return f"  ✗ invalid: {d['error']}"
    if e.kind == "declined":
        return f"  · declined {d['tool']}"
    return f"  · {e.kind} {json.dumps(d, ensure_ascii=False)}"  # needs_approval


def main(argv=None, llm=chat, read=input) -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252, which can't print Hindi
    p = argparse.ArgumentParser(prog="munshi")
    p.add_argument("--user", required=True, help="first name, e.g. rohan")
    p.add_argument("--db", default="munshi.db")
    p.add_argument("--quiet", action="store_true", help="hide the trace")
    a = p.parse_args(argv)

    conn = db.connect(a.db)
    user = find_employee(conn, a.user)
    if user is None:
        print(f"unknown user '{a.user}'")
        return 2
    s = Session(conn, user, date.today(), llm=llm)
    print(f"Munshi: Namaste {user['name'].split()[0]} ({user['role']}). Type 'exit' to quit.")

    def show(turn):
        if not a.quiet:
            for e in turn.events:
                if e.kind != "needs_approval":  # the confirm prompt below says it better
                    print(trace_line(e))
        return turn

    while True:
        try:
            line = read("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not sys.stdin.isatty():
            print(line)  # echo piped input so transcripts read naturally
        if line.lower() in ("exit", "quit"):
            return 0
        if not line:
            continue
        try:
            turn = show(s.send(line))
            while turn.pending:
                args = ", ".join(f"{k}={v}" for k, v in turn.pending.args.items())
                answer = read(f"Munshi wants to: {turn.pending.tool}({args})  Confirm? [y/N] ").strip().lower()
                if not sys.stdin.isatty():
                    print(answer)
                turn = show(s.decide(answer in ("y", "yes", "haan", "ha")))
            print(f"Munshi: {turn.text}")
        except openai.APIError as e:  # both providers failed, or a bad request: keep the chat alive
            print(f"  ✗ LLM error: {type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
