"""Small fixes from the review: chat search punctuation, failed chat turns,
the tap-tempo grid, MCP waits for slow actions, and lightsctl's .env reader."""
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import app as app_module
import chat_store
import httpx
import pytest

REPO = Path(__file__).resolve().parent.parent.parent


# -- chat search --------------------------------------------------------------

@pytest.fixture
def db(tmp_path):
    path = tmp_path / "chat.db"
    chat_store.init_db(path)
    return path


class TestSearchPunctuation:
    def test_fts_query_quotes_each_word(self):
        assert chat_store.fts_query('key-light AND "x') == '"key-light" "AND" """x"'

    @pytest.mark.parametrize("query", ["key-light", "don't", "3200K?", "AND", '"unbalanced', "a:b (c"])
    def test_punctuation_searches_instead_of_failing(self, db, query):
        conv = chat_store.create_conversation(db, title="Rig")
        chat_store.append_messages(db, conv, [{"role": "user", "content": "the key-light at 3200K, don't dim"}])
        assert isinstance(chat_store.search_conversations(db, query), list)

    def test_hyphenated_words_are_found(self, db):
        conv = chat_store.create_conversation(db, title="Rig")
        chat_store.append_messages(db, conv, [{"role": "user", "content": "bring up the key-light"}])
        assert [r["conversation_id"] for r in chat_store.search_conversations(db, "key-light")] == [conv]


# -- failed chat turns ----------------------------------------------------------

class TestFailedChatTurn:
    USER = {"role": "user", "content": "warm it up"}
    HALF = [{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}, {"role": "tool", "content": "ok"}]

    def test_a_failed_turn_keeps_the_message_and_drops_the_half_answer(self):
        failed = {"stop_reason": "error", "messages": [self.USER, *self.HALF]}
        assert app_module._chat_turns_to_store([self.USER], failed, 0) == [self.USER]

    def test_the_retry_after_a_failure_stores_the_whole_answer(self):
        # The message is already stored (count 1); the browser sends it again.
        answer = {"role": "assistant", "content": "done"}
        good = {"stop_reason": "end_turn", "messages": [self.USER, *self.HALF, answer]}
        assert app_module._chat_turns_to_store([self.USER], good, 1, self.USER) == [*self.HALF, answer]

    def test_a_good_turn_stores_everything_new(self):
        earlier = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
        answer = {"role": "assistant", "content": "done"}
        good = {"stop_reason": "end_turn", "messages": [*earlier, self.USER, answer]}
        assert app_module._chat_turns_to_store([*earlier, self.USER], good, 2) == [self.USER, answer]


# -- tap-tempo grid -------------------------------------------------------------

class TestTapNextStep:
    def test_send_time_does_not_stretch_the_step(self):
        due, pause = app_module._tap_next_step(10.0, 0.5, 10.02)     # the send took 20 ms
        assert (due, pause) == (10.5, pytest.approx(0.48))

    def test_steps_stay_on_the_grid(self):
        due, now = 0.0, 0.0
        for _ in range(100):
            due, pause = app_module._tap_next_step(due, 0.5, now + 0.01)
            now = now + 0.01 + pause
        assert due == pytest.approx(50.0)

    def test_a_stall_starts_a_new_grid_without_a_burst(self):
        assert app_module._tap_next_step(10.0, 0.5, 13.0) == (13.0, 0.0)

    def test_a_tempo_change_applies_from_the_next_step(self):
        assert app_module._tap_next_step(10.0, 0.25, 10.0)[0] == 10.25


# -- MCP waits ------------------------------------------------------------------

@pytest.fixture(scope="module")
def mcp_server():
    pytest.importorskip("mcp")
    spec = importlib.util.spec_from_file_location("lights_mcp_server", REPO / "mcp-server" / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestMcpWaits:
    def test_slow_actions_get_longer_waits(self, mcp_server):
        at = mcp_server._action_timeout
        assert at("/api/action", {"action": "fade", "parameters": {"duration": "120"}}) == 135.0
        assert at("/api/action", {"action": "fade", "parameters": {"duration": "9999"}}) == 615.0
        assert at("/api/action", {"action": "fade", "parameters": {"duration": "soon"}}) == 18.0
        assert at("/api/action", {"action": "generate_scene", "groups": ["a", "b"]}) == 150.0
        assert at("/api/action", {"action": "blackout"}) == 0.0
        assert at("/api/scenes", {"action": "fade"}) == 0.0

    def test_a_timeout_is_an_answer_not_an_exception(self, mcp_server, monkeypatch):
        waits = []

        class Client:
            def request(self, method, path, json=None, timeout=None):
                waits.append(timeout)
                raise httpx.ReadTimeout("slow")

        monkeypatch.setattr(mcp_server, "_http", lambda: Client())
        out = mcp_server._post("/api/action", {"action": "fade", "parameters": {"duration": "60"}})
        assert waits == [75.0]
        assert out["success"] is False and out["timed_out"] is True
        assert "get_status" in out["error"]


# -- lightsctl .env reader --------------------------------------------------------

def load_env(tmp_path, text, names, preset=""):
    env_file = tmp_path / "test.env"
    env_file.write_text(text)
    source = (REPO / "lightsctl.sh").read_text()
    start = source.index("function load_env_file() {")
    function = source[start:source.index("\n}\n", start) + 3]
    script = f'{preset}\nENV_FILE="{env_file}"\n{function}\nload_env_file\n' + "\n".join(
        f'printf "%s\\n" "${{{n}-<unset>}}"' for n in names)
    # lightsctl.sh needs bash 4.2+ ([[ -v ]]); macOS's /bin/bash is 3.2.
    bash = shutil.which("bash")
    version = subprocess.run([bash, "-c", "echo ${BASH_VERSINFO[0]}${BASH_VERSINFO[1]}"],
                             capture_output=True, text=True).stdout.strip()
    if not version.isdigit() or int(version) < 42:
        pytest.skip("needs bash 4.2 or newer")
    out = subprocess.run([bash, "-c", script], capture_output=True, text=True, check=True,
                         env={"PATH": os.environ["PATH"], "HOME": "/home/op"})
    return out.stdout.splitlines()


class TestEnvReader:
    def test_hashes_spaces_and_quotes(self, tmp_path):
        text = ('# a comment\nA=ab#cd\nB="x#y z"   # trailing\nC=two words\n'
                "D='q\"r'\nPORT=5000              # Port\nexport E=1\n  F = padded\n")
        assert load_env(tmp_path, text, "A B C D PORT E F".split()) == [
            "ab#cd", "x#y z", "two words", 'q"r', "5000", "1", "padded"]

    def test_values_are_never_run(self, tmp_path):
        marker = tmp_path / "ran"
        text = f"A=$(touch {marker})\nB=`touch {marker}`\nC=x; touch {marker}\n"
        assert load_env(tmp_path, text, ["A"]) == [f"$(touch {marker})"]
        assert not marker.exists()

    def test_home_and_precedence(self, tmp_path):
        assert load_env(tmp_path, "KEY=~/.ssh/id\nPI_HOST=from-file\nbad key=1\n",
                        ["KEY", "PI_HOST"], preset="PI_HOST=from-shell") == ["/home/op/.ssh/id", "from-shell"]
