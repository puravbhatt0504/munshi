"""Web chat: python -m munshi.web  ->  http://127.0.0.1:8000

Same Session as the CLI. The user comes from the sid cookie set at login, never from a request body.
"""
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import asdict
from datetime import date
from pathlib import Path

import openai
from fastapi import Cookie, FastAPI, Header, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from munshi import db
from munshi.agent import Session
from munshi.llm import chat
from munshi.tools import find_employee

STATIC = Path(__file__).parent / "static"
VISITOR_LIMIT = 20  # messages per visitor per 24 h. Everyone shares one set of free-tier keys.
DAY_S = 24 * 3600


class LoginBody(BaseModel):
    name: str


class ChatBody(BaseModel):
    message: str = Field(max_length=500)


class DecideBody(BaseModel):
    approve: bool


def create_app(conn, llm=chat) -> FastAPI:
    app = FastAPI(title="Munshi")
    sessions: dict[str, Session] = {}  # ponytail: in memory, one process. Use a real store if deployed.
    lock = threading.Lock()  # ponytail: one request at a time, because the SQLite connection is shared

    # ponytail: in memory, so a restart resets the counts. IPv6 visitors can rotate addresses; bucket by /64 if abused.
    sent: dict[str, deque] = defaultdict(deque)

    def check_limit(ip: str | None) -> None:
        """ip is Cloudflare's CF-Connecting-IP, which the visitor can't set (X-Forwarded-For can be faked).
        Without that header the app is running locally, and nothing is limited."""
        if ip is None:
            return
        now, times = time.time(), sent[ip]
        while times and now - times[0] > DAY_S:
            times.popleft()
        if len(times) >= VISITOR_LIMIT:
            raise HTTPException(429, f"You've used today's {VISITOR_LIMIT} demo messages. "
                                     "The demo runs on free AI quotas, so each visitor gets a daily limit.")
        times.append(now)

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
            except openai.RateLimitError:  # every provider in the chain is out of quota
                raise HTTPException(503, "The demo's free AI quota is used up for now. Please try again later.")
            except openai.APIError as e:
                raise HTTPException(502, f"LLM error: {type(e).__name__}")

    @app.get("/")
    def page():
        return FileResponse(STATIC / "index.html")

    @app.get("/preview.png")
    def preview():  # the image shown when the link is shared
        return FileResponse(STATIC / "preview.png")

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
    def send(body: ChatBody, sid: str | None = Cookie(None), cf_connecting_ip: str | None = Header(None)):
        s = session_for(sid)
        check_limit(cf_connecting_ip)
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
