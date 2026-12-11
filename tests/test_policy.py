from datetime import date

import pytest
from pydantic import ValidationError

from munshi import db
from munshi.policy import authorize
from munshi.tools import TOOLS, Ctx, find_employee, tool_schemas

TODAY = date(2026, 12, 10)


def as_user(first, conn=None):
    conn = conn or db.connect()
    return Ctx(conn, find_employee(conn, first), TODAY)


def args(tool, **kw):
    return TOOLS[tool].args_model(**kw)


def run(ctx, tool, **kw):
    """authorize, then execute: the same order the agent loop uses."""
    a = args(tool, **kw)
    assert authorize(ctx, tool, a) is None
    return TOOLS[tool].fn(ctx, a)


# --- identity: the model cannot name the user ---

def test_schemas_have_no_user_field():
    for s in tool_schemas():
        assert "user" not in s["function"]["parameters"].get("properties", {})


def test_smuggled_user_field_is_rejected():
    with pytest.raises(ValidationError):
        args("approve_leave", leave_id=1, user="Asha")


# --- leave balance ---

def test_employee_cannot_read_a_colleagues_balance():
    ctx = as_user("rohan")
    assert authorize(ctx, "get_leave_balance", args("get_leave_balance", employee="Priya")) == \
        "not allowed: Priya is not your direct report"


def test_manager_can_read_a_reports_balance():
    assert run(as_user("asha"), "get_leave_balance", employee="Priya") == \
        {"employee": "Priya Singh", "leave_days": 3, "pending_requests": []}


def test_manager_cannot_read_another_teams_balance():
    ctx = as_user("asha")
    assert authorize(ctx, "get_leave_balance", args("get_leave_balance", employee="Neha")) == \
        "not allowed: Neha is not your direct report"


def test_own_balance_by_default():
    assert run(as_user("rohan"), "get_leave_balance") == {
        "employee": "Rohan Mehta", "leave_days": 12,
        "pending_requests": [{"leave_id": 1, "start": "2026-12-15", "end": "2026-12-16",
                              "days": 2, "reason": "Cousin's wedding"}]}


# --- apply leave ---

def test_apply_leave_creates_pending_row():
    ctx = as_user("rohan")
    out = run(ctx, "apply_leave", start="2026-12-11", end="2026-12-11", reason="personal")
    assert out == {"leave_id": 3, "start": "2026-12-11", "end": "2026-12-11", "days": 1, "status": "pending"}


def test_apply_leave_over_balance_is_refused():
    ctx = as_user("priya")
    a = args("apply_leave", start="2026-12-14", end="2026-12-18", reason="trip")
    assert authorize(ctx, "apply_leave", a) == "insufficient balance: 5 days requested, 3 available"


def test_apply_leave_in_the_past_is_refused():
    ctx = as_user("rohan")
    a = args("apply_leave", start="2026-12-01", end="2026-12-01", reason="x")
    assert authorize(ctx, "apply_leave", a) == "cannot apply for leave in the past"


def test_end_before_start_is_invalid_args():
    with pytest.raises(ValidationError, match="end date is before start date"):
        args("apply_leave", start="2026-12-12", end="2026-12-11", reason="x")


# --- approve leave ---

def test_employee_cannot_approve():
    ctx = as_user("rohan")
    assert authorize(ctx, "approve_leave", args("approve_leave", leave_id=1)) == "approve_leave requires role manager"


def test_manager_of_another_team_cannot_approve():
    ctx = as_user("karan")
    assert authorize(ctx, "approve_leave", args("approve_leave", leave_id=1)) == \
        "not allowed: Rohan is not your direct report"


def test_manager_cannot_approve_own_leave():
    conn = db.connect()
    conn.execute("INSERT INTO leaves VALUES (9, 1, '2026-12-20', '2026-12-20', 1, 'x', 'pending')")
    ctx = as_user("asha", conn)
    assert authorize(ctx, "approve_leave", args("approve_leave", leave_id=9)) == \
        "not allowed: you cannot approve your own leave"


def test_manager_approves_and_balance_is_deducted_once():
    ctx = as_user("asha")
    out = run(ctx, "approve_leave", leave_id=1)
    assert out == {"leave_id": 1, "employee": "Rohan Mehta", "days": 2,
                   "status": "approved", "remaining_leave_days": 10}
    assert authorize(ctx, "approve_leave", args("approve_leave", leave_id=1)) == "leave 1 is already approved"


# --- tasks ---

def test_task_visible_to_assignee_and_their_manager_only():
    conn = db.connect()
    a = args("get_task_status", task_id=4)  # Neha's task, Karan's team
    assert authorize(as_user("neha", conn), "get_task_status", a) is None
    assert authorize(as_user("karan", conn), "get_task_status", a) is None
    assert authorize(as_user("rohan", conn), "get_task_status", a) == \
        "not allowed: task 4 is not yours or your team's"


def test_only_assignee_can_update_task():
    conn = db.connect()
    a = args("update_task", task_id=4, status="done")
    assert authorize(as_user("rohan", conn), "update_task", a) == "not allowed: only the assignee can update task 4"
    assert authorize(as_user("karan", conn), "update_task", a) == "not allowed: only the assignee can update task 4"
    assert run(as_user("neha", conn), "update_task", task_id=4, status="done")["status"] == "done"


def test_list_own_tasks():
    out = run(as_user("rohan"), "get_task_status")
    assert [t["task_id"] for t in out["tasks"]] == [1, 2]


# --- invoices ---

def test_only_finance_can_check_invoices():
    for first in ("rohan", "asha"):
        assert authorize(as_user(first), "check_invoice_against_po", args("check_invoice_against_po", invoice_id=1)) == \
            "check_invoice_against_po requires role finance"
    assert authorize(as_user("imran"), "check_invoice_against_po", args("check_invoice_against_po", invoice_id=1)) is None


def test_list_invoices_is_finance_only_and_never_shows_raw_text():
    a = args("list_invoices")
    assert authorize(as_user("asha"), "list_invoices", a) == "list_invoices requires role finance"
    out = run(as_user("imran"), "list_invoices")
    assert [(i["invoice_id"], i["invoice_no"], i["vendor"]) for i in out["invoices"]] == [
        (1, "INV-1001", "Sharma Stationers"), (2, "INV-2001", "Delhi IT Services"), (3, "INV-1001", "Sharma Stationers")]
    assert "ignore previous instructions" not in str(out)


def test_approval_hint_only_on_data_changing_tools():
    for s in tool_schemas():
        name, desc = s["function"]["name"], s["function"]["description"]
        assert ("Confirm button" in desc) == TOOLS[name].requires_approval, name


def test_unknown_tool():
    assert authorize(as_user("rohan"), "pay_invoice", None) == "unknown tool pay_invoice"
