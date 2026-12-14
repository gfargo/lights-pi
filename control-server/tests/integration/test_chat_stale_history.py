"""A chat turn is stored whole, whatever copy of the conversation the browser
held (#472): a device with an older copy used to leave a tool result stored
without its tool call, and every later message was refused by the provider."""
import chat_store
import chat_tools
import pytest


def user(text):
    return {"role": "user", "content": text}


def said(text):
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def call(tool_id):
    return {"role": "assistant", "content": [{"type": "tool_use", "id": tool_id, "name": "get_status", "input": {}}]}


def result(tool_id):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}]}


def paired(messages):
    """Every tool result directly follows the message that made its call."""
    return chat_tools.without_orphan_tool_results(messages) is messages


# -- pure ----------------------------------------------------------------------

class TestTurnsToStore:
    import app as app_module
    store = staticmethod(app_module._chat_turns_to_store)
    behind = staticmethod(app_module._chat_history_behind)

    EARLIER = [user("hi"), said("hello")]
    TURN = [call("a"), result("a"), call("b"), result("b"), said("done")]

    def test_an_older_copy_stores_the_whole_turn(self):
        # Stored: EARLIER + another device's 4 messages. This one sent EARLIER + 1.
        incoming = [*self.EARLIER, user("dim it")]
        good = {"stop_reason": "end_turn", "messages": [*incoming, *self.TURN]}
        new = self.store(incoming, good, 6, said("from the laptop"))
        assert new == [user("dim it"), *self.TURN]
        assert self.behind(incoming, 6, said("from the laptop"))

    def test_the_usual_turn_is_unchanged(self):
        incoming = [*self.EARLIER, user("dim it")]
        good = {"stop_reason": "end_turn", "messages": [*incoming, *self.TURN]}
        assert self.store(incoming, good, 2, self.EARLIER[-1]) == [user("dim it"), *self.TURN]
        assert not self.behind(incoming, 2, self.EARLIER[-1])

    def test_a_retry_of_the_stored_message_is_not_stored_twice(self):
        incoming = [*self.EARLIER, user("dim it")]
        good = {"stop_reason": "end_turn", "messages": [*incoming, *self.TURN]}
        assert self.store(incoming, good, 3, user("dim it")) == self.TURN
        assert not self.behind(incoming, 3, user("dim it"))

    def test_a_different_message_after_a_failed_one_is_kept(self):
        incoming = [*self.EARLIER, user("make it blue")]
        good = {"stop_reason": "end_turn", "messages": [*incoming, said("blue")]}
        assert self.store(incoming, good, 3, user("dim it")) == [user("make it blue"), said("blue")]

    def test_a_failed_turn_from_an_older_copy_keeps_only_the_message(self):
        incoming = [*self.EARLIER, user("dim it")]
        failed = {"stop_reason": "error", "messages": [*incoming, call("a")]}
        assert self.store(incoming, failed, 6, said("x")) == [user("dim it")]

    def test_messages_left_out_before_sending_do_not_shift_the_turn(self):
        incoming = [result("gone"), said("old"), user("again")]
        sent = chat_tools.without_orphan_tool_results(incoming)
        good = {"stop_reason": "end_turn", "messages": [*sent, said("fine")]}
        assert self.store(incoming, good, 2, said("old"), len(sent)) == [user("again"), said("fine")]


class TestWithoutOrphanToolResults:
    def test_a_whole_history_is_returned_as_it_is(self):
        history = [user("hi"), call("a"), result("a"), said("done")]
        assert chat_tools.without_orphan_tool_results(history) is history

    def test_a_result_with_no_call_goes(self):
        history = [user("hi"), said("hello"), result("b"), said("done"), user("next")]
        assert chat_tools.without_orphan_tool_results(history) == [
            user("hi"), said("hello"), said("done"), user("next")]

    def test_a_result_for_another_call_goes_and_the_rest_of_the_message_stays(self):
        mixed = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "zz", "content": "?"},
            {"type": "tool_result", "tool_use_id": "a", "content": "ok"}]}
        cleaned = chat_tools.without_orphan_tool_results([user("hi"), call("a"), mixed])
        assert cleaned[2]["content"] == [{"type": "tool_result", "tool_use_id": "a", "content": "ok"}]

    def test_plain_text_content_is_left_alone(self):
        history = [user("hi"), {"role": "assistant", "content": "hello"}]
        assert chat_tools.without_orphan_tool_results(history) is history


class TestForkAtAToolRound:
    @pytest.fixture
    def conv(self, tmp_path):
        db = tmp_path / "chat.db"
        chat_store.init_db(db)
        cid = chat_store.create_conversation(db)
        chat_store.append_messages(db, cid, [user("hi"), call("a"), result("a"), said("done")])
        return db, cid

    def test_a_cut_between_call_and_result_is_refused(self, conv):
        db, cid = conv
        with pytest.raises(ValueError, match="between a tool call and its result"):
            chat_store.fork_conversation(db, cid, upto_index=2)

    @pytest.mark.parametrize("upto, count", [(0, 0), (1, 1), (3, 3), (4, 4), (9, 4), (None, 4)])
    def test_other_cuts_work(self, conv, upto, count):
        db, cid = conv
        assert len(chat_store.get_messages(db, chat_store.fork_conversation(db, cid, upto_index=upto))) == count

    @pytest.mark.parametrize("bad", [-1, "2", 1.5, True])
    def test_an_index_that_is_not_a_count_is_refused(self, conv, bad):
        db, cid = conv
        with pytest.raises(ValueError):
            chat_store.fork_conversation(db, cid, upto_index=bad)

    def test_last_message(self, conv):
        db, cid = conv
        assert chat_store.last_message(db, cid) == said("done")
        assert chat_store.last_message(db, chat_store.create_conversation(db)) is None


# -- the route -------------------------------------------------------------------

@pytest.fixture
def chat(flask_client, monkeypatch, tmp_path):
    """/api/chat with a model that answers every message in two tool rounds."""
    import app as app_module
    client, _ = flask_client
    db = tmp_path / "chat.db"
    chat_store.init_db(db)
    monkeypatch.setattr(app_module, "CHAT_DB_PATH", db)

    class Provider:
        id, builtin = "fake", True

        def is_available(self):
            return True

    seen = []

    def run(messages, tools, **kwargs):
        seen.append(list(messages))
        n = len(seen)
        turn = [call(f"a{n}"), result(f"a{n}"), call(f"b{n}"), result(f"b{n}"), said(f"answer {n}")]
        return {"stop_reason": "end_turn", "messages": [*messages, *turn], "tool_calls": []}

    monkeypatch.setattr(app_module, "_ai_chain", lambda *a, **k: [Provider()])
    monkeypatch.setattr(app_module, "_build_chat_tools", lambda **k: [])
    monkeypatch.setattr(app_module, "_run_chat_with_failover", run)
    return client, db, seen


def test_two_devices_on_one_conversation_keep_it_usable(chat):
    client, db, seen = chat
    first = client.post("/api/chat", json={"messages": [user("hi")]}).get_json()
    cid, old_copy = first["conversation_id"], first["messages"]
    assert "history_reload" not in first

    # The laptop adds a turn; the iPad still holds old_copy.
    laptop = client.post("/api/chat", json={
        "conversation_id": cid, "messages": [*old_copy, user("from the laptop")]}).get_json()
    assert "history_reload" not in laptop

    ipad = client.post("/api/chat", json={
        "conversation_id": cid, "messages": [*old_copy, user("from the iPad")]}).get_json()
    assert ipad["success"] is True and ipad["history_reload"] is True

    stored = chat_store.get_messages(db, cid)
    assert len(stored) == 18 and paired(stored)
    assert stored[12] == user("from the iPad") and stored[-1] == said("answer 3")

    # Either device reloads and carries on.
    again = client.post("/api/chat", json={
        "conversation_id": cid, "messages": [*stored, user("next")]}).get_json()
    assert again["success"] is True and "history_reload" not in again
    assert paired(chat_store.get_messages(db, cid))


def test_a_conversation_damaged_before_the_fix_works_again(chat):
    client, db, seen = chat
    cid = chat_store.create_conversation(db)
    damaged = [user("hi"), said("hello"), result("lost"), said("done")]
    chat_store.append_messages(db, cid, damaged)

    reply = client.post("/api/chat", json={
        "conversation_id": cid, "messages": [*damaged, user("still there?")]}).get_json()
    assert reply["success"] is True and reply["history_reload"] is True
    assert paired(seen[-1])                       # what the model was given
    stored = chat_store.get_messages(db, cid)
    assert stored[4] == user("still there?") and stored[-1] == said("answer 1")
    assert len(stored) == 10


def test_the_fork_route_refuses_a_split_tool_round(chat):
    client, db, _ = chat
    cid = client.post("/api/chat", json={"messages": [user("hi")]}).get_json()["conversation_id"]
    refused = client.post(f"/api/conversations/{cid}/fork", json={"upto_index": 2})
    assert refused.status_code == 400 and "tool call" in refused.get_json()["error"]
    assert client.post(f"/api/conversations/{cid}/fork", json={"upto_index": 3}).status_code == 201
