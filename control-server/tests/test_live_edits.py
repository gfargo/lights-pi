"""Saving a timeline while it runs (or is paused) reaches the run at once:
upcoming cues fire as edited, the look here is re-applied only if the edit
changed it, and a new end (a later fade, a song) moves the end of the run."""
import asyncio

import app as app_module

ct = app_module.cue_transport


def pal(at, name, fade=None):
    params = {"palette": name}
    if fade is not None:
        params["fade_ms"] = fade
    return {"at_ms": at, "action": "apply_palette", "parameters": params}


def run(monkeypatch, cues, entry, script, limit=60.0):
    """Run the cue list on a virtual clock. *script*: [(seconds, fn(entry))],
    each called once when the clock passes it. Returns (fired, end time)."""
    fired = []
    virtual = [0.0]

    def record(action_data, target_groups=None, **kw):
        fired.append((action_data["parameters"]["palette"], round(virtual[0], 1),
                      action_data["parameters"].get("fade_ms")))

    monkeypatch.setattr(app_module, "execute_lighting_action", record)
    pending = sorted(script, key=lambda x: x[0])

    def now():
        return virtual[0]

    async def sleep(seconds):
        virtual[0] += min(max(seconds, 0.01), 0.1)
        while pending and virtual[0] >= pending[0][0]:
            pending.pop(0)[1](entry)
        if virtual[0] > limit:
            raise RuntimeError("test clock limit")      # the runner logs it and exits

    asyncio.run(app_module._run_cue_list_async(42, cues, now=now, sleep=sleep, entry=entry))
    return fired, virtual[0]


def entry_at(at_ms=0, paused=False, end_ms=0):
    return {"clock": ct.new_clock(at_ms, 0.0, paused=paused), "end_ms": end_ms}


def update(cues):
    def apply(entry):
        entry["cues_update"] = list(cues)
    return apply


class TestRunning:
    def test_an_upcoming_cue_fires_as_edited(self, monkeypatch):
        cues = [pal(0, "A"), pal(10000, "B")]
        fired, _ = run(monkeypatch, cues, entry_at(), [(5.0, update([pal(0, "A"), pal(8000, "C")]))])
        assert [(n, t) for n, t, _ in fired] == [("A", 0.0), ("C", 8.0)]

    def test_an_unchanged_look_is_not_fired_again(self, monkeypatch):
        cues = [pal(0, "A"), pal(10000, "B")]
        fired, _ = run(monkeypatch, cues, entry_at(), [(5.0, update([pal(0, "A"), pal(12000, "B")]))])
        assert [n for n, _, _ in fired] == ["A", "B"]
        assert fired[1][1] == 12.0

    def test_a_changed_look_here_shows_at_once(self, monkeypatch):
        cues = [pal(0, "A", 2000), pal(10000, "B")]
        fired, _ = run(monkeypatch, cues, entry_at(), [(5.0, update([pal(0, "A2", 2000), pal(10000, "B")]))])
        assert [n for n, _, _ in fired] == ["A", "A2", "B"]
        assert fired[1][1] == 5.0 and fired[1][2] == 0          # its fade was over: a snap

    def test_a_later_end_keeps_the_run_going(self, monkeypatch):
        def longer(entry):
            entry["end_ms"] = 20000
        _, ended = run(monkeypatch, [pal(0, "A"), pal(5000, "B")], entry_at(end_ms=5000), [(3.0, longer)])
        assert 19.9 <= ended <= 20.3


class TestPaused:
    def test_the_edited_look_shows_while_paused(self, monkeypatch):
        cues = [pal(0, "A"), pal(10000, "B")]
        fired, _ = run(monkeypatch, cues, entry_at(3000, paused=True),
                       [(1.0, update([pal(0, "A2"), pal(10000, "B")]))], limit=3.0)
        assert [n for n, _, _ in fired] == ["A", "A2"]

    def test_resume_carries_on_with_the_edit(self, monkeypatch):
        cues = [pal(0, "A"), pal(10000, "B")]

        def resume(entry):
            entry["clock"] = ct.resume(entry["clock"], 2.0)
        fired, _ = run(monkeypatch, cues, entry_at(3000, paused=True),
                       [(1.0, update([pal(0, "A"), pal(6000, "C")])), (2.0, resume)])
        names = [n for n, _, _ in fired]
        assert "B" not in names and names[-1] == "C"
        assert fired[-1][1] == 5.0          # 3 s in at 2 s of wall time: C at 6 s lands at 5 s


class TestLiveUpdate:
    def test_a_save_reaches_the_running_entry(self, monkeypatch):
        entry = entry_at(end_ms=5000)
        monkeypatch.setitem(app_module._active_cue_lists, 777, entry)
        cl = {"id": 777, "duration_ms": 5000, "cues": [pal(0, "A"), pal(5000, "B", 12000)]}
        app_module._cue_list_live_update(cl)
        assert entry["cues_update"] == cl["cues"] and entry["cues_update"] is not cl["cues"]
        assert entry["end_ms"] == 17000

    def test_nothing_running_is_left_alone(self, monkeypatch):
        monkeypatch.delitem(app_module._active_cue_lists, 778, raising=False)
        app_module._cue_list_live_update({"id": 778, "cues": [pal(0, "A")]})
        assert 778 not in app_module._active_cue_lists
