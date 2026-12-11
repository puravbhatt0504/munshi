from datetime import date, timedelta

from fakes import FakeLLM
from munshi import cli, db

TOMORROW = (date.today() + timedelta(days=1)).isoformat()  # the CLI uses the real date


def scripted(*lines):
    it = iter(lines)
    return lambda prompt="": next(it)


def test_unknown_user_exits_2(tmp_path, capsys):
    assert cli.main(["--user", "nobody", "--db", str(tmp_path / "t.db")]) == 2
    assert "unknown user 'nobody'" in capsys.readouterr().out


def test_confirm_flow_with_trace(tmp_path, capsys):
    path = str(tmp_path / "t.db")
    fake = FakeLLM([("apply_leave", {"start": TOMORROW, "end": TOMORROW, "reason": "kaam"})], "Ho gaya.")
    code = cli.main(["--user", "rohan", "--db", path], llm=fake,
                    read=scripted("kal ki chhutti chahiye", "y", "exit"))
    out = capsys.readouterr().out
    assert code == 0
    assert "· tool_requested apply_leave" in out
    assert "✓ executed apply_leave" in out
    assert "Munshi: Ho gaya." in out
    assert db.connect(path).execute("SELECT COUNT(*) FROM leaves").fetchone()[0] == 3  # persisted


def test_quiet_hides_trace_and_no_means_no(tmp_path, capsys):
    path = str(tmp_path / "t.db")
    fake = FakeLLM([("apply_leave", {"start": TOMORROW, "end": TOMORROW, "reason": "kaam"})], "Theek hai.")
    cli.main(["--user", "rohan", "--db", path, "--quiet"], llm=fake,
             read=scripted("kal ki chhutti chahiye", "", "exit"))  # empty answer = No
    out = capsys.readouterr().out
    assert "tool_requested" not in out and "Munshi: Theek hai." in out
    assert db.connect(path).execute("SELECT COUNT(*) FROM leaves").fetchone()[0] == 2
