"""Web chat: python -m munshi.web  ->  http://127.0.0.1:8000

Same Session as the CLI. The user comes from the sid cookie set at login, never from a request body.
"""
import os
import secrets
import threading
from dataclasses import asdict
from datetime import date
from pathlib import Path

import openai
from fastapi import Cookie, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from munshi import db
from munshi.agent import Session
from munshi.llm import chat
from munshi.tools import find_employee

PAGE = Path(__file__).parent / "static" / "index.html"


class LoginBody(BaseModel):
    name: str


class ChatBody(BaseModel):
    message: str


class DecideBody(BaseModel):
    approve: bool


def create_app(conn, llm=chat) -> FastAPI:
    app = FastAPI(title="Munshi")
    sessions: dict[str, Session] = {}  # ponytail: in memory, one process. Use a real store if deployed.
    lock = threading.Lock()  # ponytail: one request at a time, because the SQLite connection is shared

    def session_for(sid: str | None) -> Session:
        if sid not in sessions:
            raise HTTPException(401, "log in first")
        return sessions[sid]

    def run(fn):
        with lock:
            try:
                return asdict(fn())
            except ValueError as e:  # "nothing to decide" / "an action is waiting for approval"
                raise HTTPException(409, str(e))
            except openai.APIError as e:
                raise HTTPException(502, f"LLM error: {type(e).__name__}")

    @app.get("/")
    def page():
        return FileResponse(PAGE)

    @app.get("/users")
    def users():
        return [{"first": r["first"], "name": r["name"], "role": r["role"]}
                for r in conn.execute("SELECT first, name, role FROM employees ORDER BY id")]

    @app.post("/login")
    def login(body: LoginBody, response: Response):
        user = find_employee(conn, body.name)
        if user is None:
            raise HTTPException(404, f"unknown user '{body.name}'")
        sid = secrets.token_urlsafe(16)
        sessions[sid] = Session(conn, user, date.today(), llm=llm)
        response.set_cookie("sid", sid, httponly=True, samesite="strict")
        return {"name": user["name"], "role": user["role"]}

    @app.post("/chat")
    def send(body: ChatBody, sid: str | None = Cookie(None)):
        s = session_for(sid)
        return run(lambda: s.send(body.message))

    @app.post("/decide")
    def decide(body: DecideBody, sid: str | None = Cookie(None)):
        s = session_for(sid)
        return run(lambda: s.decide(body.approve))

    return app


if __name__ == "__main__":
    import uvicorn
    # Locally 127.0.0.1:8000. A host such as Render sets PORT and needs HOST=0.0.0.0.
    uvicorn.run(create_app(db.connect("munshi.db")),
                host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 8000)))
