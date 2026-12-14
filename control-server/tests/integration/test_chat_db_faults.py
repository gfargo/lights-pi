"""A damaged chat history must not take show control with it (#470)."""
import os
import subprocess
import sys
from pathlib import Path

CONTROL_SERVER = Path(__file__).resolve().parents[2]


def test_the_server_starts_with_a_damaged_chat_database(tmp_path):
    db = tmp_path / "data" / "chat_history.db"
    db.parent.mkdir()
    db.write_bytes(os.urandom(8192))
    env = {k: v for k, v in os.environ.items() if k not in ("QLC_WORKSPACE", "CHAT_DB_PATH")}
    env.update(HOME=str(tmp_path), LIGHTS_DATA_DIR=str(db.parent), LIGHTS_HOST="mock", MOCK_DMX="1")
    code = ("import app; c = app.app.test_client(); "
            "print('STATUS', app.CHAT_DB_STATUS['ok'], bool(app.CHAT_DB_STATUS['moved_to']), "
            "c.get('/show').status_code, c.get('/api/conversations').status_code)")
    done = subprocess.run([sys.executable, "-c", code], cwd=CONTROL_SERVER, env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert "STATUS True True 200 200" in done.stdout
    assert len(list(db.parent.glob("chat_history.db.corrupt-*"))) == 1


def test_conversation_routes_say_the_history_is_unavailable(flask_client, monkeypatch, tmp_path):
    import app as app_module
    flask_client, _recorded = flask_client
    bad = tmp_path / "bad.db"
    bad.write_bytes(os.urandom(8192))
    monkeypatch.setattr(app_module, "CHAT_DB_PATH", bad)
    for response in (flask_client.get("/api/conversations"),
                     flask_client.post("/api/conversations", json={"title": "x"}),
                     flask_client.get("/api/conversations/abc")):
        assert response.status_code == 503
        assert response.get_json()["error"].startswith("Chat history is unavailable")
