"""Who may do what. Runs in code before every tool, whatever the prompt says.

authorize() returns None when the call is allowed, or a refusal reason the model will see.
Two layers: the role check (from the TOOLS registry), then a per-tool scope check.
"""
from munshi.tools import TOOLS, Ctx, find_employee, first_name


def _leave_balance(ctx: Ctx, a) -> str | None:
    if not a.employee:
        return None
    target = find_employee(ctx.conn, a.employee)
    if target is None:
        return f"no employee named {a.employee}"
    if target["id"] == ctx.user["id"] or target["manager_id"] == ctx.user["id"]:
        return None
    return f"not allowed: {first_name(target)} is not your direct report"


def _apply_leave(ctx: Ctx, a) -> str | None:
    if a.start < ctx.today:
        return "cannot apply for leave in the past"
    days = (a.end - a.start).days + 1
    balance = ctx.conn.execute("SELECT leave_days FROM employees WHERE id = ?", (ctx.user["id"],)).fetchone()[0]
    if days > balance:  # ponytail: ignores other pending requests; count them if over-booking matters
        return f"insufficient balance: {days} days requested, {balance} available"
    return None


def _approve_leave(ctx: Ctx, a) -> str | None:
    leave = ctx.conn.execute("SELECT * FROM leaves WHERE id = ?", (a.leave_id,)).fetchone()
    if leave is None:
        return f"leave {a.leave_id} not found"
    owner = ctx.conn.execute("SELECT * FROM employees WHERE id = ?", (leave["employee_id"],)).fetchone()
    if owner["id"] == ctx.user["id"]:
        return "not allowed: you cannot approve your own leave"
    if owner["manager_id"] != ctx.user["id"]:
        return f"not allowed: {first_name(owner)} is not your direct report"
    if leave["status"] != "pending":
        return f"leave {a.leave_id} is already {leave['status']}"
    if leave["days"] > owner["leave_days"]:
        return f"insufficient balance: {first_name(owner)} has {owner['leave_days']} days left"
    return None


def _task_row(ctx: Ctx, task_id: int):
    return ctx.conn.execute(
        "SELECT t.*, e.manager_id FROM tasks t JOIN employees e ON e.id = t.assignee_id WHERE t.id = ?",
        (task_id,)).fetchone()


def _get_task(ctx: Ctx, a) -> str | None:
    if a.task_id is None:
        return None
    t = _task_row(ctx, a.task_id)
    if t is None:
        return f"task {a.task_id} not found"
    if ctx.user["id"] in (t["assignee_id"], t["manager_id"]):
        return None
    return f"not allowed: task {a.task_id} is not yours or your team's"


def _update_task(ctx: Ctx, a) -> str | None:
    t = _task_row(ctx, a.task_id)
    if t is None:
        return f"task {a.task_id} not found"
    if t["assignee_id"] != ctx.user["id"]:
        return f"not allowed: only the assignee can update task {a.task_id}"
    return None


SCOPE = {
    "get_leave_balance": _leave_balance,
    "apply_leave": _apply_leave,
    "approve_leave": _approve_leave,
    "get_task_status": _get_task,
    "update_task": _update_task,
    # check_invoice_against_po: the finance role is the whole rule
}


def authorize(ctx: Ctx, tool_name: str, args) -> str | None:
    tool = TOOLS.get(tool_name)
    if tool is None:
        return f"unknown tool {tool_name}"
    if ctx.user["role"] not in tool.roles:
        return f"{tool_name} requires role {' or '.join(tool.roles)}"
    rule = SCOPE.get(tool_name)
    return rule(ctx, args) if rule else None
