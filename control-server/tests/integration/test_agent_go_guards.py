"""An agent's GO can't land twice (#468), and a chat turn that fails after a
tool ran says so (#471).

The MCP tools run against the real Flask routes; the chat turns run with the
provider scripted at requests.post (the rig of test_ai_provider_chain)."""
# The fixtures are borrowed from two other test modules, so their names are
# both imported and used as arguments.
# ruff: noqa: F811
import chat_tools
import pytest

from tests.integration.test_ai_provider_chain import _calls, _chat, _ok, _refuses, _says, rig  # noqa: F401
from tests.integration.test_mcp_effects import mcp  # noqa: F401


def _stack(m, cues=3):
    made = m.create_cue_stack("Act 1", cues=[{"number": n, "look": {"values": {"1": n * 10}}}
                                               for n in range(1, cues + 1)])
    assert made["success"], made
    return made["cue_stack"]["cues"]


def _on(reply):
    return (reply["state"]["current"] or {}).get("number")


class TestStackGuard:
    def test_a_go_sent_twice_moves_one_cue(self, mcp):
        m, _app = mcp
        _stack(m)
        assert _on(m.cue_stack_go("Act 1", from_cue="none")) == 1
        again = m.cue_stack_go("Act 1", from_cue="none")
        assert again["success"] is False and again["status_code"] == 409
        assert _on(again) == 1                    # the answer says where the show is

    def test_from_cue_takes_a_number_or_an_id(self, mcp):
        m, _app = mcp
        cues = _stack(m)
        m.cue_stack_go("Act 1")
        assert _on(m.cue_stack_go("Act 1", from_cue="1")) == 2
        assert _on(m.cue_stack_go("Act 1", from_cue=cues[1]["id"])) == 3
        assert m.cue_stack_go("Act 1", from_cue="1")["status_code"] == 409

    def test_back_sent_twice_goes_back_one_cue(self, mcp):
        m, _app = mcp
        _stack(m)
        m.cue_stack_go("Act 1", cue="3")
        assert _on(m.cue_stack_back("Act 1", from_cue="3")) == 2
        again = m.cue_stack_back("Act 1", from_cue="3")
        assert again["status_code"] == 409 and _on(again) == 2

    def test_a_from_cue_that_is_no_cue_is_refused_not_ignored(self, mcp):
        m, _app = mcp
        _stack(m)
        m.cue_stack_go("Act 1")
        bad = m.cue_stack_go("Act 1", from_cue="99")
        assert bad["status_code"] == 400 and "99" in bad["error"] and _on(bad) == 1

    def test_an_unknown_stack_is_still_a_404(self, mcp):
        m, _app = mcp
        assert m.cue_stack_go("No such stack", from_cue="1")["status_code"] == 404

    def test_without_from_cue_it_steps_as_before(self, mcp):
        m, _app = mcp
        _stack(m)
        assert _on(m.cue_stack_go("Act 1")) == 1
        assert _on(m.cue_stack_go("Act 1")) == 2
        assert _on(m.cue_stack_back("Act 1")) == 1

    def test_show_modes_from_still_wins(self, mcp):
        _m, app_module = mcp
        cues = [{"id": "a", "number": 1.0}, {"id": "b", "number": 2.0}]
        assert app_module.stack_expect_from({"from": None, "from_cue": "2"}, cues) == (None, None)
        assert app_module.stack_expect_from({"from_cue": "2"}, cues) == ("b", None)
        assert app_module.stack_expect_from({"from_cue": "NONE"}, cues) == (None, None)
        assert app_module.stack_expect_from({}, cues)[0] is app_module.STACK_FROM_ANY
        assert app_module.stack_expect_from({"from_cue": ""}, cues)[0] is app_module.STACK_FROM_ANY


class TestListGuard:
    @pytest.fixture
    def song(self, mcp):
        m, app_module = mcp
        made = m.create_cue_list("Song 3", cues=[
            {"at": "0:00", "action": "set_channel", "parameters": {"channel": 1, "value": 10}},
            {"at": "5:00", "action": "set_channel", "parameters": {"channel": 1, "value": 20}}])
        assert made["success"], made
        yield m, app_module
        m.stop_cue_list("Song 3")

    def test_a_second_go_leaves_a_running_list_alone(self, song):
        m, app_module = song
        first = m.go_cue_list("Song 3")
        assert first["success"], first
        run = app_module._active_cue_lists[first["cue_list"]["id"]]
        again = m.go_cue_list("Song 3")
        assert again["success"] is False and again["status_code"] == 409 and again["already_running"] is True
        assert again["runtime"]["running"] is True
        assert app_module._active_cue_lists[first["cue_list"]["id"]] is run       # the same run

    def test_restart_is_there_when_asked_for(self, song):
        m, app_module = song
        first = m.go_cue_list("Song 3")
        run = app_module._active_cue_lists[first["cue_list"]["id"]]
        assert m.go_cue_list("Song 3", restart=True)["success"]
        assert app_module._active_cue_lists[first["cue_list"]["id"]] is not run

    def test_a_stopped_list_starts(self, song):
        m, _app = song
        m.go_cue_list("Song 3")
        m.stop_cue_list("Song 3")
        assert m.go_cue_list("Song 3", at="1:00")["at_ms"] == 60000


class TestWhatRanBeforeTheError:
    def test_reads_are_left_out_and_failures_marked(self):
        ran = chat_tools.ran_before_error([
            {"name": "list_cue_stacks", "input": {}, "output": {"cue_stacks": []}},
            {"name": "cue_stack_go", "input": {"cue_stack": "S"}, "output": {"success": True}},
            {"name": "blackout", "input": {}, "output": {"success": False, "error": "x"}},
            {"name": "preshow_check", "input": {}, "output": {}},
        ])
        assert ran == [{"name": "cue_stack_go", "input": {"cue_stack": "S"}, "ok": True},
                       {"name": "blackout", "input": {}, "ok": False}]

    def test_the_note_names_the_calls(self):
        note = chat_tools.retry_note([{"name": "cue_stack_go", "input": {"cue_stack": "S"}, "ok": True}])
        assert 'cue_stack_go({"cue_stack": "S"})' in note and "Do not run these again" in note
        assert chat_tools.retry_note([]) == ""

    def test_an_unknown_tool_counts_as_a_change(self):
        assert chat_tools.tool_changes_things("brand_new_tool")
        assert not chat_tools.tool_changes_things("describe_cue_stack")


class TestChatTurnThatFailsAfterATool:
    @pytest.fixture
    def show(self, rig, monkeypatch):
        app_module = rig["app"]

        class _Handle:
            """The cue's fade is not what these tests are about, and letting it
            run tries a real QLC+ connection whose back-off outlives the test."""
            def __init__(self, coro):
                coro.close()

            def done(self):
                return False

            def cancel(self):
                return True

        monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: _Handle(coro))
        monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: {})
        monkeypatch.setattr(app_module, "_ANTHROPIC_API_KEY", "")        # one provider, as usual
        monkeypatch.setattr(app_module, "_chat_half_turns", {})
        made = _ok(rig["client"].post("/api/cue_stacks", json={
            "name": "S", "cues": [{"number": n, "look": {"values": {"1": n}}} for n in (1, 2, 3)]}))
        assert made["success"], made
        return rig

    def _cue(self, show):
        return (_ok(show["client"].get("/api/cue_stacks/active"))["current"] or {}).get("number")

    def test_the_reply_says_what_ran(self, show):
        show["script"]["gateway"] += [_calls("cue_stack_go", {"cue_stack": "S"}), _refuses(529, "Overloaded")]
        body = _ok(_chat(show, "next cue"))
        assert body["success"] is False and self._cue(show) == 1
        assert body["ran_before_error"] == [{"name": "cue_stack_go", "input": {"cue_stack": "S"}, "ok": True}]
        assert [c["name"] for c in body["tool_calls"]] == ["cue_stack_go"]
        # Still only the user's message is stored: the retry sends it again.
        kept = _ok(show["client"].get(f"/api/conversations/{body['conversation_id']}"))["messages"]
        assert [m["role"] for m in kept] == ["user"]

    def test_the_retry_is_told_and_a_good_turn_clears_it(self, show):
        show["script"]["gateway"] += [_calls("cue_stack_go", {"cue_stack": "S"}), _refuses(529, "Overloaded")]
        conv = _ok(_chat(show, "next cue"))["conversation_id"]

        def again(text):
            show["script"]["gateway"].append(_says("Already on cue 1."))
            body = _ok(show["client"].post("/api/chat", json={
                "messages": [{"role": "user", "content": text}], "conversation_id": conv}))
            assert body["success"] and "ran_before_error" not in body
            return show["sent"][-1]["body"]["system"]

        system = again("next cue")
        assert "ALREADY RUN" in system and "cue_stack_go" in system
        assert self._cue(show) == 1                               # the scripted model pressed nothing
        assert "ALREADY RUN" not in str(again("thanks"))          # told once

    def test_a_turn_that_fails_before_any_tool_adds_nothing(self, show):
        show["script"]["gateway"].append(_refuses(529, "Overloaded"))
        body = _ok(_chat(show, "next cue"))
        assert body["success"] is False and "ran_before_error" not in body and body["tool_calls"] == []

    def test_a_read_before_the_error_is_not_a_warning(self, show):
        show["script"]["gateway"] += [_calls("list_cue_stacks", {}), _refuses(529, "Overloaded")]
        body = _ok(_chat(show, "what stacks are there"))
        assert body["success"] is False and "ran_before_error" not in body
