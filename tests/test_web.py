from datetime import date, timedelta

from fastapi.testclient import TestClient

from fakes import FakeLLM
from munshi import db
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
