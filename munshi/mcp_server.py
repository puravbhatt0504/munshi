"""MCP server: Munshi's tools for any MCP client (Claude Desktop, Claude Code, ...).

    python -m munshi.mcp_server --user imran [--db munshi.db]

Here the client's model is the agent, so Munshi's own LLM loop is not used. What carries over is
everything that makes the tools safe: identity from configuration (--user), pydantic validation,
role and scope checks, a human confirmation for data-changing tools, and one audit row per call.
"""
import argparse
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ValidationError

from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import ToolAnnotations

from munshi import db
from munshi.agent import audit
from munshi.llm import ask_json
from munshi.policy import authorize
from munshi.tools import TOOLS, Ctx, find_employee

READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False)


class Confirm(BaseModel):
    confirm: bool


def check(ctx: Ctx, name: str, raw: dict):
    """-> (validated args, None) or (None, the result to return). Validation, then role and scope."""
    raw = {k: v for k, v in raw.items() if v is not None}
    try:
        args = TOOLS[name].args_model.model_validate(raw)
    except ValidationError as e:
        error = "; ".join(x["msg"] for x in e.errors())
        audit(ctx, name, {k: str(v) for k, v in raw.items()}, "invalid", {"error": error})
        return None, {"error": f"invalid arguments: {error}"}
    if reason := authorize(ctx, name, args):
        audit(ctx, name, args.model_dump(mode="json"), "denied", {"refused": reason})
        return None, {"refused": reason}
    return args, None


def question(ctx: Ctx, name: str, raw: dict):
    """Resolver body: ask the human only about an action that would be allowed.
    Runs before the tool body, under either protocol version (mid-call request, or input-required retry)."""
    raw = {k: v for k, v in raw.items() if v is not None}
    try:
        args = TOOLS[name].args_model.model_validate(raw)
    except ValidationError:
        return CancelledElicitation()  # no question; call() reports the real error
    if authorize(ctx, name, args):
        return CancelledElicitation()
    shown = ", ".join(f"{k}={v}" for k, v in args.model_dump(mode="json").items())
    return Elicit(f"Munshi wants to: {name}({shown}). Confirm?", Confirm)


def call(ctx: Ctx, name: str, raw: dict, answer: ElicitationResult | None = None) -> dict:
    """validate -> authorize -> (the human's answer) -> execute, with one audit row per call.
    authorize runs after the human answered, so a change while they decided is caught."""
    args, refusal = check(ctx, name, raw)
    if refusal:
        return refusal
    args_dict = args.model_dump(mode="json")
    if TOOLS[name].requires_approval:
        if not (isinstance(answer, AcceptedElicitation) and answer.data.confirm):
            audit(ctx, name, args_dict, "declined", {"declined": "the user did not confirm this action"})
            return {"declined": "the user did not confirm this action"}
    try:
        result = TOOLS[name].fn(ctx, args)
    except Exception as e:
        result = {"error": f"{type(e).__name__}: {e}"}
    audit(ctx, name, args_dict, "allowed", result)
    return result


def build_server(conn, user, today: date, ask=ask_json) -> MCPServer:
    c = Ctx(conn, user, today, ask)
    server = MCPServer("munshi", instructions=f"Office assistant tools. You act as {user['name']} ({user['role']}). "
                                              f"Today is {today:%A %Y-%m-%d}.")

    def desc(name):
        return TOOLS[name].description

    # Resolvers for the three data-changing tools: they produce the human's answer before the tool runs.
    def ask_apply(start: date, end: date, reason: str):
        return question(c, "apply_leave", {"start": start, "end": end, "reason": reason})

    def ask_approve(leave_id: int):
        return question(c, "approve_leave", {"leave_id": leave_id})

    def ask_update(task_id: int, status: str):
        return question(c, "update_task", {"task_id": task_id, "status": status})

    Answer = ElicitationResult[Confirm]

    @server.tool(description=desc("get_leave_balance"), annotations=READ)
    def get_leave_balance(employee: str | None = None) -> dict:
        return call(c, "get_leave_balance", {"employee": employee})

    @server.tool(description=desc("apply_leave"), annotations=WRITE)
    def apply_leave(start: date, end: date, reason: str, answer: Annotated[Answer, Resolve(ask_apply)]) -> dict:
        return call(c, "apply_leave", {"start": start, "end": end, "reason": reason}, answer)

    @server.tool(description=desc("approve_leave"), annotations=WRITE)
    def approve_leave(leave_id: int, answer: Annotated[Answer, Resolve(ask_approve)]) -> dict:
        return call(c, "approve_leave", {"leave_id": leave_id}, answer)

    @server.tool(description=desc("get_task_status"), annotations=READ)
    def get_task_status(task_id: int | None = None) -> dict:
        return call(c, "get_task_status", {"task_id": task_id})

    @server.tool(description=desc("update_task"), annotations=WRITE)
    def update_task(task_id: int, status: Literal["todo", "in_progress", "done"],
                    answer: Annotated[Answer, Resolve(ask_update)]) -> dict:
        return call(c, "update_task", {"task_id": task_id, "status": status}, answer)

    @server.tool(description=desc("check_invoice_against_po"), annotations=READ)
    def check_invoice_against_po(invoice_id: int) -> dict:
        return call(c, "check_invoice_against_po", {"invoice_id": invoice_id})

    @server.tool(description=desc("list_invoices"), annotations=READ)
    def list_invoices() -> dict:
        return call(c, "list_invoices", {})

    return server


def main(argv=None):
    p = argparse.ArgumentParser(prog="munshi.mcp_server")
    p.add_argument("--user", required=True, help="first name of the person this client acts as")
    p.add_argument("--db", default="munshi.db")
    a = p.parse_args(argv)
    conn = db.connect(a.db)
    user = find_employee(conn, a.user)
    if user is None:
        raise SystemExit(f"unknown user {a.user!r}")
    build_server(conn, user, date.today()).run()  # stdio: the client starts this process


if __name__ == "__main__":
    main()
