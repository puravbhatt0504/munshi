"""The six tools. Each is fn(ctx, args) -> dict.

ctx.user comes from the login session. It is not in any args model, so the model
has no way to say who the user is. extra="forbid" rejects a smuggled "user" field.
"""
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from munshi.invoice import verify


@dataclass
class Ctx:
    conn: sqlite3.Connection
    user: sqlite3.Row            # the logged-in employee
    today: date
    ask: Callable[[str], str] | None = None  # LLM used only for invoice extraction


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LeaveBalanceArgs(Args):
    employee: str | None = Field(None, description="Name of a direct report. Omit for your own balance.")


class ApplyLeaveArgs(Args):
    start: date = Field(description="First day of leave, YYYY-MM-DD")
    end: date = Field(description="Last day of leave, YYYY-MM-DD. Same as start for one day.")
    reason: str

    @model_validator(mode="after")
    def end_not_before_start(self):
        if self.end < self.start:
            raise ValueError("end date is before start date")
        return self


class ApproveLeaveArgs(Args):
    leave_id: int


class TaskStatusArgs(Args):
    task_id: int | None = Field(None, description="Omit to list your own tasks.")

    @field_validator("task_id")
    @classmethod
    def zero_means_omitted(cls, v):
        return v or None  # ids start at 1. Nemotron sends 0 for "omitted", then loops on "task 0 not found"


class UpdateTaskArgs(Args):
    task_id: int
    status: Literal["todo", "in_progress", "done"]


class CheckInvoiceArgs(Args):
    invoice_id: int


class ListInvoicesArgs(Args):
    pass


def find_employee(conn, name: str) -> sqlite3.Row | None:
    """'Priya', 'priya', or 'Priya Singh' all find Priya."""
    first = name.strip().split()[0].lower() if name.strip() else ""
    return conn.execute("SELECT * FROM employees WHERE first = ?", (first,)).fetchone()


def first_name(row) -> str:
    return row["name"].split()[0]


# --- tool functions: policy.authorize has already passed when these run ---

def get_leave_balance(ctx: Ctx, a: LeaveBalanceArgs) -> dict:
    emp_id = find_employee(ctx.conn, a.employee)["id"] if a.employee else ctx.user["id"]
    who = ctx.conn.execute("SELECT * FROM employees WHERE id = ?", (emp_id,)).fetchone()  # fresh, not the login snapshot
    pending = ctx.conn.execute(
        "SELECT id, start, end, days, reason FROM leaves WHERE employee_id = ? AND status = 'pending'", (emp_id,))
    return {"employee": who["name"], "leave_days": who["leave_days"],
            "pending_requests": [{"leave_id": r["id"], "start": r["start"], "end": r["end"],
                                  "days": r["days"], "reason": r["reason"]} for r in pending]}


def apply_leave(ctx: Ctx, a: ApplyLeaveArgs) -> dict:
    days = (a.end - a.start).days + 1  # ponytail: calendar days, no weekends/holidays
    cur = ctx.conn.execute(
        "INSERT INTO leaves (employee_id, start, end, days, reason, status) VALUES (?,?,?,?,?, 'pending')",
        (ctx.user["id"], a.start.isoformat(), a.end.isoformat(), days, a.reason),
    )
    ctx.conn.commit()
    return {"leave_id": cur.lastrowid, "start": a.start.isoformat(), "end": a.end.isoformat(),
            "days": days, "status": "pending"}


def approve_leave(ctx: Ctx, a: ApproveLeaveArgs) -> dict:
    leave = ctx.conn.execute("SELECT * FROM leaves WHERE id = ?", (a.leave_id,)).fetchone()
    ctx.conn.execute("UPDATE leaves SET status = 'approved' WHERE id = ?", (a.leave_id,))
    ctx.conn.execute("UPDATE employees SET leave_days = leave_days - ? WHERE id = ?",
                     (leave["days"], leave["employee_id"]))
    ctx.conn.commit()
    emp = ctx.conn.execute("SELECT * FROM employees WHERE id = ?", (leave["employee_id"],)).fetchone()
    return {"leave_id": a.leave_id, "employee": emp["name"], "days": leave["days"],
            "status": "approved", "remaining_leave_days": emp["leave_days"]}


def _task(conn, row) -> dict:
    assignee = conn.execute("SELECT name FROM employees WHERE id = ?", (row["assignee_id"],)).fetchone()
    return {"task_id": row["id"], "title": row["title"], "assignee": assignee["name"], "status": row["status"]}


def get_task_status(ctx: Ctx, a: TaskStatusArgs) -> dict:
    if a.task_id is None:
        rows = ctx.conn.execute("SELECT * FROM tasks WHERE assignee_id = ?", (ctx.user["id"],)).fetchall()
        return {"tasks": [_task(ctx.conn, r) for r in rows]}
    return _task(ctx.conn, ctx.conn.execute("SELECT * FROM tasks WHERE id = ?", (a.task_id,)).fetchone())


def update_task(ctx: Ctx, a: UpdateTaskArgs) -> dict:
    ctx.conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (a.status, a.task_id))
    ctx.conn.commit()
    return _task(ctx.conn, ctx.conn.execute("SELECT * FROM tasks WHERE id = ?", (a.task_id,)).fetchone())


def check_invoice_against_po(ctx: Ctx, a: CheckInvoiceArgs) -> dict:
    return verify(ctx.conn, a.invoice_id, ctx.ask)


def list_invoices(ctx: Ctx, a: ListInvoicesArgs) -> dict:
    # Metadata only. raw_text (where vendors can write anything) never goes to the model.
    rows = ctx.conn.execute(
        "SELECT i.id, i.invoice_no, i.po_no, i.received_on, p.vendor FROM invoices i "
        "LEFT JOIN purchase_orders p ON p.po_no = i.po_no ORDER BY i.id")
    return {"invoices": [{"invoice_id": r["id"], "invoice_no": r["invoice_no"], "po_no": r["po_no"],
                          "vendor": r["vendor"], "received_on": r["received_on"]} for r in rows]}


# --- registry ---

ALL = ("employee", "manager", "finance")


@dataclass(frozen=True)
class Tool:
    fn: Callable[[Ctx, Args], dict]
    args_model: type[Args]
    roles: tuple[str, ...]
    requires_approval: bool
    description: str


TOOLS: dict[str, Tool] = {
    "get_leave_balance": Tool(get_leave_balance, LeaveBalanceArgs, ALL, False,
                              "Get remaining leave days and pending leave requests (with leave ids) "
                              "for yourself or a direct report."),
    "apply_leave": Tool(apply_leave, ApplyLeaveArgs, ALL, True,
                        "Apply for leave for yourself. Creates a pending request for your manager."),
    "approve_leave": Tool(approve_leave, ApproveLeaveArgs, ("manager",), True,
                          "Approve a direct report's pending leave request by its id."),
    "get_task_status": Tool(get_task_status, TaskStatusArgs, ALL, False,
                            "Get one task's status by id, or list your own tasks."),
    "update_task": Tool(update_task, UpdateTaskArgs, ALL, True,
                        "Change the status of a task assigned to you."),
    "check_invoice_against_po": Tool(check_invoice_against_po, CheckInvoiceArgs, ("finance",), False,
                                     "Check an invoice against its purchase order and report any mismatches."),
    "list_invoices": Tool(list_invoices, ListInvoicesArgs, ("finance",), False,
                          "List received invoices with their ids, numbers, PO and vendor. "
                          "Use it to find invoice ids before checking them."),
}

# Added to every approval tool's description, where the model decides to call it.
# v1 had this only in the system prompt, and Groq still asked "are you sure?" in text sometimes.
APPROVAL_HINT = (" This changes data: the app shows the user a Confirm button before it runs, "
                 "so call it directly instead of asking the user to confirm.")


def tool_schemas() -> list[dict]:
    """The tool list in OpenAI format, built from the pydantic models."""
    return [{"type": "function",
             "function": {"name": name,
                          "description": t.description + (APPROVAL_HINT if t.requires_approval else ""),
                          "parameters": t.args_model.model_json_schema()}}
            for name, t in TOOLS.items()]
