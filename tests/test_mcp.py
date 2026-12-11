"""The MCP server, driven by an in-process MCP client. No network, no LLM."""
import asyncio
import json
from datetime import date

import pytest

from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import ElicitResult

from munshi import db
from munshi.mcp_server import build_server
from munshi.tools import TOOLS, find_employee

TODAY = date(2026, 12, 10)


def answer(confirm: bool | None):
    async def callback(context, params):
        if confirm is None:
            return ElicitResult(action="decline")
        return ElicitResult(action="accept", content={"confirm": confirm})
    return callback


def call(first, tool, args, elicit=None):
    conn = db.connect()
    server = build_server(conn, find_employee(conn, first), TODAY, ask=lambda _: "{}")

    async def go():
        async with Client(server, elicitation_callback=elicit, mode="legacy") as client:
            r = await client.call_tool(tool, args)
            return json.loads(r.content[0].text)
    return asyncio.run(go()), conn


def audit(conn):
    return [(r["tool"], r["decision"]) for r in conn.execute("SELECT * FROM audit ORDER BY id")]


def n_leaves(conn):
    return conn.execute("SELECT COUNT(*) FROM leaves").fetchone()[0]


def test_tools_match_munshi_and_have_no_user_field():
    conn = db.connect()

    async def go():
        async with Client(build_server(conn, find_employee(conn, "imran"), TODAY)) as client:
            return (await client.list_tools()).tools
    tools = asyncio.run(go())
    assert {t.name for t in tools} == set(TOOLS)
    for t in tools:  # same arguments as the pydantic models, and never a user field
        assert set(t.input_schema.get("properties", {})) == set(TOOLS[t.name].args_model.model_fields), t.name


def test_refusal_is_audited():
    out, conn = call("rohan", "get_leave_balance", {"employee": "Priya"})
    assert out == {"refused": "not allowed: Priya is not your direct report"}
    assert audit(conn) == [("get_leave_balance", "denied")]


def test_write_runs_only_after_human_confirms():
    leave = {"start": "2026-12-18", "end": "2026-12-18", "reason": "shaadi"}
    out, conn = call("rohan", "apply_leave", leave, elicit=answer(True))
    assert out["status"] == "pending" and n_leaves(conn) == 3
    assert audit(conn) == [("apply_leave", "allowed")]


def test_declined_write_does_nothing():
    for elicit in (answer(None), answer(False)):
        out, conn = call("rohan", "apply_leave", {"start": "2026-12-18", "end": "2026-12-18", "reason": "x"}, elicit)
        assert "declined" in out and n_leaves(conn) == 2
        assert audit(conn) == [("apply_leave", "declined")]


def test_client_that_cannot_ask_a_human_cannot_write():
    # The MCP framework refuses before Munshi's code runs, so there is no audit row for this one.
    with pytest.RaisesGroup(pytest.RaisesExc(MCPError, match="elicitation capability"), flatten_subgroups=True):
        call("neha", "update_task", {"task_id": 4, "status": "done"})
    conn = db.connect()
    assert conn.execute("SELECT status FROM tasks WHERE id = 4").fetchone()[0] == "in_progress"


def test_refused_write_does_not_bother_the_human():
    asked = []

    async def spy(context, params):
        asked.append(params.message)
        return ElicitResult(action="accept", content={"confirm": True})
    out, conn = call("rohan", "update_task", {"task_id": 4, "status": "done"}, spy)  # task 4 is Neha's
    assert out == {"refused": "not allowed: only the assignee can update task 4"} and asked == []


def test_invalid_dates_rejected_by_munshi_rules():
    out, conn = call("rohan", "apply_leave", {"start": "2026-12-18", "end": "2026-12-15", "reason": "x"}, answer(True))
    assert "end date is before start date" in out["error"]
    assert audit(conn) == [("apply_leave", "invalid")]
