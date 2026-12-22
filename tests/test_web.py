from datetime import date, timedelta

import httpx
import openai
from fastapi.testclient import TestClient

from fakes import FakeLLM
from munshi import db, web
from munshi.web import create_app

TOMORROW = (date.today() + timedelta(days=1)).isoformat()  # the web app uses the real date
LEAVE = [("apply_leave", {"start": TOMORROW, "end": TOMORROW, "reason": "kaam"})]


def client(*script):
    conn = db.connect()
    return TestClient(create_app(conn, llm=FakeLLM(*script))), conn


def test_page_and_users():
    c, _ = client("hi")
    assert c.get("/").status_code == 200
    assert [u["first"] for u in c.get("/users").json()] == ["asha", "rohan", "priya", "karan", "neha", "imran"]


def test_chat_requires_login():
    c, _ = client("hi")
    assert c.post("/chat", json={"message": "hi"}).status_code == 401


def test_unknown_user_is_404():
    c, _ = client("hi")
    assert c.post("/login", json={"name": "nobody"}).status_code == 404


def test_approval_flow_over_http():
    c, conn = client(LEAVE, "Theek hai.")
    assert c.post("/login", json={"name": "rohan"}).json() == {"name": "Rohan Mehta", "role": "employee"}
    turn = c.post("/chat", json={"message": "kal ki chhutti"}).json()
    assert turn["pending"]["tool"] == "apply_leave" and turn["text"] is None
    assert c.post("/chat", json={"message": "another"}).status_code == 409  # answer the approval first
    turn = c.post("/decide", json={"approve": False}).json()
    assert turn["pending"] is None and turn["text"] == "Theek hai."
    assert c.post("/decide", json={"approve": True}).status_code == 409   # nothing left to decide
    assert conn.execute("SELECT COUNT(*) FROM leaves").fetchone()[0] == 2


def test_identity_comes_from_cookie_not_body():
    c, _ = client([("get_leave_balance", {})], "ok")
    c.post("/login", json={"name": "rohan"})
    turn = c.post("/chat", json={"message": "my balance", "user": "asha"}).json()
    executed = [e for e in turn["events"] if e["kind"] == "executed"][0]
    assert executed["data"]["result"]["employee"] == "Rohan Mehta"


def test_sessions_are_separate_per_browser():
    conn = db.connect()
    app = create_app(conn, llm=FakeLLM([("get_leave_balance", {})], "ok"))
    rohan, asha = TestClient(app), TestClient(app)
    rohan.post("/login", json={"name": "rohan"})
    asha.post("/login", json={"name": "asha"})
    turn = asha.post("/chat", json={"message": "my balance"}).json()
    assert turn["events"][2]["data"]["result"]["employee"] == "Asha Verma"


def test_each_visitor_has_a_daily_limit(monkeypatch):
    monkeypatch.setattr(web, "VISITOR_LIMIT", 2)
    now = [1000.0]
    monkeypatch.setattr(web.time, "time", lambda: now[0])
    c, _ = client("ok")

    def chat(ip):
        c.post("/login", json={"name": "rohan"})  # logging in again doesn't reset the count
        return c.post("/chat", json={"message": "hi"}, headers={"CF-Connecting-IP": ip} if ip else {})
    assert [chat("1.1.1.1").status_code for _ in range(3)] == [200, 200, 429]
    assert "demo messages" in chat("1.1.1.1").json()["detail"]
    assert chat("2.2.2.2").status_code == 200           # someone else is not affected
    assert {chat(None).status_code for _ in range(5)} == {200}  # local use has no limit
    now[0] += web.DAY_S + 1
    assert chat("1.1.1.1").status_code == 200           # a day later


def test_long_messages_are_refused():
    c, _ = client("ok")
    c.post("/login", json={"name": "rohan"})
    assert c.post("/chat", json={"message": "x" * 501}).status_code == 422


def test_used_up_quota_has_a_clear_message():
    def no_quota(messages, tools=None):
        r = httpx.Response(429, request=httpx.Request("POST", "https://example.invalid"))
        raise openai.RateLimitError("429", response=r, body=None)
    c = TestClient(create_app(db.connect(), llm=no_quota))
    c.post("/login", json={"name": "rohan"})
    r = c.post("/chat", json={"message": "hi"})
    assert r.status_code == 503 and "free AI quota" in r.json()["detail"]


def test_preview_image_for_shared_links():
    c, _ = client("ok")
    r = c.get("/preview.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert "/preview.png" in c.get("/").text
