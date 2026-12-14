"""QLC+ loses the USB DMX adapter to a replug and says nothing (#478)."""
import app
import output_patch
import preshow
import pytest

USB = [{"universe": 0, "name": "Universe 1", "outputs": [{"plugin": "DMX USB", "line": 0}]}]
ARTNET = [{"universe": 0, "name": "Universe 1", "outputs": [{"plugin": "ArtNet", "line": 1}]}]


class TestUsesUsbAdapter:
    def test_by_plugin(self):
        assert output_patch.uses_usb_adapter(USB) is True
        assert output_patch.uses_usb_adapter(ARTNET) is False
        assert output_patch.uses_usb_adapter(USB + ARTNET) is True

    @pytest.mark.parametrize("universes", [[], None, [{"universe": 0, "outputs": []}], [{"universe": 0}]])
    def test_nothing_patched(self, universes):
        assert output_patch.uses_usb_adapter(universes) is False


class TestAdapterHeld:
    def test_no_serial_node_means_qlc_has_it(self):
        assert output_patch.adapter_held(patched=True, qlc_connected_s=600, serial_node=None) is True

    def test_a_serial_node_after_the_grace_means_it_is_lost(self):
        assert output_patch.adapter_held(patched=True, qlc_connected_s=600, serial_node="/dev/ttyUSB0") is False

    def test_qlc_is_given_time_to_open_it(self):
        held = output_patch.adapter_held(patched=True, qlc_connected_s=10, serial_node="/dev/ttyUSB0")
        assert held is None
        edge = output_patch.adapter_held(patched=True, qlc_connected_s=output_patch.ADAPTER_GRACE_S,
                                         serial_node="/dev/ttyUSB0")
        assert edge is False

    def test_not_this_checks_business(self):
        # Art-Net output: QLC+ never opens the adapter, so the node is normal.
        assert output_patch.adapter_held(patched=False, qlc_connected_s=600, serial_node="/dev/ttyUSB0") is None
        # QLC+ not connected: another line reports that.
        assert output_patch.adapter_held(patched=True, qlc_connected_s=None, serial_node="/dev/ttyUSB0") is None


def _tty(root, name, vid, pid, depth=2):
    """A sysfs tree: <root>/<name>/device -> .../usb/1-1.2.1/1-1.2.1:1.0/<name>"""
    usb = root / "devices" / "1-1.2.1"
    leaf = usb
    for i in range(depth):
        leaf = leaf / f"level{i}"
    leaf.mkdir(parents=True)
    (usb / "idVendor").write_text(vid + "\n")
    (usb / "idProduct").write_text(pid + "\n")
    (root / name).mkdir()
    (root / name / "device").symlink_to(leaf)


class TestSerialNode:
    def test_usb_id_is_found_above_the_tty(self, tmp_path):
        _tty(tmp_path, "ttyUSB0", "0403", "6001")
        assert app._tty_usb_id("/dev/ttyUSB0", tmp_path) == "0403:6001"

    def test_no_such_tty(self, tmp_path):
        assert app._tty_usb_id("/dev/ttyUSB7", tmp_path) is None

    def test_only_a_dmx_adapter_counts(self):
        ids = {"/dev/ttyACM0": "2341:0043", "/dev/ttyUSB1": "0403:6001"}
        assert app._dmx_serial_node(["/dev/ttyACM0", "/dev/ttyUSB1"], ids.get) == "/dev/ttyUSB1"
        assert app._dmx_serial_node(["/dev/ttyACM0"], ids.get) is None
        assert app._dmx_serial_node([], ids.get) is None


class TestPreShowLine:
    def _line(self, health):
        [line] = [c for c in preshow.evaluate({"health": health})["checks"] if c["id"] == "dmx_interface"]
        return line

    def test_a_lost_adapter_fails_the_check(self):
        line = self._line({"dmx_device": "/dev/ttyUSB0", "dmx_adapter_held": False})
        assert line["status"] == "fail" and "lost the DMX adapter" in line["detail"]
        assert preshow.evaluate({"health": {"dmx_device": "/dev/ttyUSB0", "dmx_adapter_held": False}})["ready"] is False

    @pytest.mark.parametrize("held", [True, None])
    def test_held_or_unknown_is_as_before(self, held):
        line = self._line({"dmx_device": "usb:0403:6001", "dmx_adapter_held": held})
        assert line["status"] == "ok"

    def test_health_from_an_older_server_has_no_key(self):
        assert self._line({"dmx_device": "/dev/ttyUSB0"})["status"] == "ok"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(app, "_dmx_adapter_cache", {"at": 0.0, "state": None})
    return app.app.test_client()


class TestRoutes:
    def test_health_carries_the_verdict_without_changing_its_status(self, tmp_path):
        path = tmp_path / "w.qxw"
        path.write_text('<Workspace xmlns="http://www.qlcplus.org/Workspace"></Workspace>')

        class Ws:
            closed = False
        for held in (False, True, None):
            payload, ok = app._healthz_status(qlc_ws=Ws(), last_dmx_ts=None, workspace_path=path,
                                              dmx_device_glob=["/dev/ttyUSB0"], dmx_readable_fn=lambda d: True,
                                              dmx_adapter={"held": held, "device": "/dev/ttyUSB0"})
            assert payload["dmx_adapter_held"] is held and ok is True

    def test_the_mock_rig_never_says_lost(self, client):
        body = client.get("/api/output").get_json()
        assert body["adapter"] == {"held": None, "device": None}

    def test_reconnect_is_refused_unless_the_adapter_is_lost(self, client, monkeypatch):
        restarts = []
        monkeypatch.setattr(app, "_restart_qlc", lambda: restarts.append(1) or {"success": True})
        for held in (True, None):
            monkeypatch.setattr(app, "_dmx_adapter_state", lambda held=held: {"held": held, "device": None})
            assert client.post("/api/output/reconnect").status_code == 409
        assert restarts == []

    def test_reconnect_restarts_qlc_when_it_is_lost(self, client, monkeypatch):
        restarts = []
        monkeypatch.setattr(app, "_restart_qlc", lambda: restarts.append(1) or {"success": True})
        monkeypatch.setattr(app, "_dmx_adapter_state", lambda: {"held": False, "device": "/dev/ttyUSB0"})
        response = client.post("/api/output/reconnect")
        assert response.status_code == 200 and response.get_json() == {"success": True} and restarts == [1]

    def test_a_second_press_during_the_restart_does_not_restart_again(self, client, monkeypatch):
        restarts = []
        monkeypatch.setattr(app, "_restart_qlc", lambda: restarts.append(1) or {"success": True})
        monkeypatch.setattr(app, "_dmx_adapter_state", lambda: {"held": False, "device": "/dev/ttyUSB0"})
        monkeypatch.setattr(app, "_qlc_restarts_running", 1)
        response = client.post("/api/output/reconnect")
        assert response.status_code == 409 and response.get_json()["restarting"] is True and restarts == []

    def test_a_restart_that_fails_is_reported(self, client, monkeypatch):
        monkeypatch.setattr(app, "_restart_qlc", lambda: {"success": False, "error": "no"})
        monkeypatch.setattr(app, "_dmx_adapter_state", lambda: {"held": False, "device": "/dev/ttyUSB0"})
        response = client.post("/api/output/reconnect")
        assert response.status_code == 502 and response.get_json()["error"] == "no"


class TestState:
    def _state(self, monkeypatch, *, node, connected_for, patched=True, now=1000.0):
        class Ws:
            closed = False
        monkeypatch.setattr(app, "_dmx_adapter_cache", {"at": 0.0, "state": None})
        monkeypatch.setattr(app, "MOCK_DMX", False)
        monkeypatch.setattr(app, "OUTPUT_PREVIEW", False)
        monkeypatch.setattr(app.HOST, "can", lambda cap: True)
        monkeypatch.setattr(app, "_qlc_ws", Ws())
        monkeypatch.setattr(app, "_qlc_ws_connected_at", now - connected_for)
        monkeypatch.setattr(app, "_dmx_serial_node", lambda: node)
        monkeypatch.setattr(output_patch, "read_universes", lambda _w: USB if patched else ARTNET)
        return app._dmx_adapter_state(now=now)

    def test_lost(self, monkeypatch):
        assert self._state(monkeypatch, node="/dev/ttyUSB0", connected_for=900) == {"held": False,
                                                                                    "device": "/dev/ttyUSB0"}

    def test_held(self, monkeypatch):
        assert self._state(monkeypatch, node=None, connected_for=900) == {"held": True, "device": None}

    def test_just_connected(self, monkeypatch):
        assert self._state(monkeypatch, node="/dev/ttyUSB0", connected_for=5)["held"] is None

    def test_art_net_patch(self, monkeypatch):
        assert self._state(monkeypatch, node="/dev/ttyUSB0", connected_for=900, patched=False)["held"] is None

    def test_two_devices_with_the_adapters_id_is_cant_tell(self, monkeypatch):
        """A USB-serial cable shares the FT232's id: its node must not read
        as the adapter having been lost (#483)."""
        monkeypatch.setattr(app, "_count_usb_devices_sysfs", lambda: 2)
        assert self._state(monkeypatch, node="/dev/ttyUSB0", connected_for=900) == {
            "held": None, "device": "/dev/ttyUSB0", "several": 2}

    def test_one_device_is_still_lost(self, monkeypatch):
        monkeypatch.setattr(app, "_count_usb_devices_sysfs", lambda: 1)
        assert self._state(monkeypatch, node="/dev/ttyUSB0", connected_for=900)["held"] is False

    def test_counting_devices_by_id(self, tmp_path):
        for name, ids in (("1-1.2", ("0403", "6001")), ("1-1.3", ("0403", "6001")), ("1-1.4", ("1a86", "7523"))):
            (tmp_path / name).mkdir()
            (tmp_path / name / "idVendor").write_text(ids[0] + "\n")
            (tmp_path / name / "idProduct").write_text(ids[1] + "\n")
        (tmp_path / "1-1.2:1.0").mkdir()                      # an interface: no id files
        assert app._count_usb_devices_sysfs(str(tmp_path)) == 2
        assert app._count_usb_devices_sysfs(str(tmp_path / "missing")) == 0

    def test_the_answer_is_kept_for_a_few_seconds(self, monkeypatch):
        first = self._state(monkeypatch, node="/dev/ttyUSB0", connected_for=900)
        monkeypatch.setattr(app, "_dmx_serial_node", lambda: None)
        assert app._dmx_adapter_state(now=1002.0) is first
        assert app._dmx_adapter_state(now=1000.0 + app.DMX_ADAPTER_CACHE_S + 1)["held"] is True
