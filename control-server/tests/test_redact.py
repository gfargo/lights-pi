"""redact.py: what is struck from a support bundle, and what is left."""
import json
import time

import pytest
import redact
from redact import MARK, Redactor

PLAIN = Redactor()


def gone(line, *secrets, redactor=PLAIN):
    out = redactor.text(line)
    for secret in secrets:
        assert secret not in out, out
    assert MARK in out or "[email]" in out, out
    return out


# ── Known values ──

def test_secret_settings_are_struck_wherever_they_appear():
    values = redact.secret_values({
        "ANTHROPIC_API_KEY": "abc123-not-a-shape", "LIGHTS_PASSWORD": "open sesame", "WIFI1_PSK": "hunter22",
        "DEVICE_PIN": "4821", "STRIPE_WEBHOOK": "w3bh00k", "CONTROL_PORT": "5000", "AI_PROVIDER": "anthropic",
        "BRAND_NAME": "Studio",
    })
    r = Redactor(values)
    for secret in ("abc123-not-a-shape", "open sesame", "hunter22", "4821", "w3bh00k"):
        assert r.text(f"heard {secret}, then more") == f"heard {MARK}, then more"
    assert r.text("anthropic on 5000 in Studio") == "anthropic on 5000 in Studio"


def test_known_values_are_found_encoded_and_json_escaped():
    r = Redactor(redact.secret_values({"LIGHTS_PASSWORD": 'pa ss"wd/&'}))
    for form in ('pa ss"wd/&', "pa%20ss%22wd%2F%26", "pa+ss%22wd%2F%26", 'pa ss\\"wd/&'):
        assert form not in r.text(f"x {form} y")


def test_a_password_inside_a_url_setting_is_secret_under_any_name():
    values = redact.secret_values({"BACKUP_REMOTE": "ftp://backup:s3cr%21t@nas.local/dir"})
    r = Redactor(values)
    assert "s3cr!t" not in r.text("login s3cr!t failed") and "s3cr%21t" not in r.text("s3cr%21t")


def test_short_and_trivial_values_are_not_struck_out_of_ordinary_words():
    assert redact.secret_values({"KEYBOARD_LAYOUT": "us", "AUTH_ENABLED": "true", "TOKEN": ""}) == []


def test_parse_env_text():
    found = redact.parse_env_text('# c\nexport LIGHTS_PASSWORD="two words"\nAI_API_KEY=abcd1234   # mine\nNOPE\n')
    assert found == {"LIGHTS_PASSWORD": "two words", "AI_API_KEY": "abcd1234   # mine"}
    assert "abcd1234" in redact.secret_values(found)


def test_the_home_folder_is_written_as_a_tilde():
    assert Redactor(home="/home/sam/").text("/home/sam/.qlcplus/a.qxw") == "~/.qlcplus/a.qxw"
    assert Redactor(home="/").text("/etc/hosts") == "/etc/hosts"


# ── Shapes ──

@pytest.mark.parametrize("line,secret", [
    ("password=hunter2", "hunter2"),
    ("Password: correct horse battery", "battery"),
    ('{"password": "hunter2"}', "hunter2"),
    ("{'password': 'correct horse'}", "horse"),
    ("nmcli device wifi connect Venue password hunter2", "hunter2"),
    ('  psk="my wifi phrase"', "phrase"),
    ("WIFI1_PSK=abcdefgh", "abcdefgh"),
    ("wifi-sec.psk s0mething", "s0mething"),
    ("userPassword=abc", "abc"),
    ("wifi passwords: one two", "two"),
    ("PIN 4821 accepted", "4821"),
    ("device pin: 4821", "4821"),
    ("token=abc123", "abc123"),
    ("LIGHTS_TOKEN = 'abc def'", "abc def"),
    ("ANTHROPIC_API_KEY=zzz111", "zzz111"),
    ('"apiKey": "zzz111"', "zzz111"),
    ("client_secret: zzz111", "zzz111"),
    ("licence key: LP-ABCD-1234-EFGH", "ABCD"),
    ("licence LP-ABCD-1234-EFGH refused" .replace("licence ", "license key "), "ABCD"),
    ("device token a8f3k2m9q1 rejected", "a8f3k2m9q1"),
    ("key=note9secret", "note9secret"),
    ("Authorization: Bearer abc.def.ghi", "abc.def"),
    ("{'Authorization': 'Basic bGlnaHRzOnNlY3JldA=='}", "bGlnaHRz"),
    ("sent Bearer 0a1b2c3d4e5f", "0a1b2c3d4e5f"),
    ("Cookie: session=eyJfcGVybWFuZW50Ijp0cnVlfQ.abc.def", "eyJf"),
    ("Set-Cookie: s=1; HttpOnly", "s=1"),
    ("GET /login?next=/x&t=abc99 HTTP/1.1", "abc99"),
    ("rtsp://admin:camera1@10.0.0.9/stream", "camera1"),
    ("POST https://hooks.slack.com/services/T000/B000/XXXX", "B000"),
    ("Incorrect API key provided: sk-proj-ab***xyz", "sk-proj"),
    ("sk-ant-api03-AbCdEf", "api03"),
    ("using sk_live_4eC39HqLyjWZp", "4eC39"),
    ("ghp_16C7e42F292c6912E7710c838347Ae178B4a", "16C7e42"),
    ("tskey-auth-kFGiAS6CNTRL-2MfBqvEA", "kFGiAS6"),
    ("jwt eyJhbGciOi.eyJzdWIiOi.c2ln", "eyJzdWIi"),
    ("mail sam.doe@example.co.uk about it", "sam.doe"),
    ("blob 3f786850e387550fdab836ed7e6dc881de23001b", "3f786850"),
])
def test_things_shaped_like_secrets(line, secret):
    gone(line, secret)


def test_a_private_key_goes_whole_even_when_cut_off():
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1r\nZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----"
    assert PLAIN.text(f"before\n{key}\nafter") == f"before\n{MARK}\nafter"
    assert "b3Blbn" not in PLAIN.text(key.rsplit("\n", 1)[0])
    assert "b3Blbn" not in PLAIN.log(key)


@pytest.mark.parametrize("line", [
    "QLC+ universe count error: timed out",
    "Started lighting-control.service - Lighting control server.",
    "user@1000.service: Deactivated successfully.",
    "Connected to 192.168.1.40 on network Venue-5G",
    "[audio-chase kick] error: no input device",
    "the gather pass took 41 ms",
    "ping spinner passthrough",
    "scenes/my_very_long_scene_name_without_any_digits_at_all.json",
    "/home/sam/.config/qlcplus/workspaces/studio2026/default.qxw",
    "input_tokens: 812",
])
def test_ordinary_lines_are_left_alone(line):
    assert PLAIN.text(line) == line


@pytest.mark.parametrize("line", [
    "a." * 200_000, "a@a." * 50_000, "x" * 400_000, "password " + "a" * 400_000, "?a" * 100_000, "ab cd " * 60_000,
])
def test_a_huge_line_is_cut_before_the_patterns_run(line):
    started = time.perf_counter()
    out = PLAIN.text(line)
    assert time.perf_counter() - started < 2.0 and len(out) <= redact.MAX_LINE + 16


def test_cutting_leaves_no_half_secret():
    r = Redactor(["S3CRET-VALUE-XYZ"])
    line = "w " * (redact.MAX_LINE // 2 - 4) + "S3CRET-VALUE-XYZ " + "w " * 100
    assert "S3CR" not in r.text(line)
    tail = "w " * (redact.MAX_LINE // 2 - 4) + "sk-ant-abcdefghijklmnop end"
    assert "sk-a" not in PLAIN.text(tail)


# ── Log lines ──

def test_a_structured_line_keeps_only_known_fields():
    event = {"event": "cue_audio_stored", "level": "info", "cue_list_id": 3, "bytes": 1024,
             "prompt": "a private sentence", "headers": {"X": "y"}}
    out = PLAIN.log_line("2026-12-14T10:00:00+0000 lights gunicorn[9]: " + json.dumps(event))
    prefix, body = out[:out.index("{")], json.loads(out[out.index("{"):])
    assert prefix == "2026-12-14T10:00:00+0000 lights gunicorn[9]: "
    assert body == {"event": "cue_audio_stored", "level": "info", "cue_list_id": 3, "bytes": 1024,
                    "omitted": ["headers", "prompt"]}
    assert "private sentence" not in out


def test_secrets_inside_a_structured_lines_values_are_struck():
    r = Redactor(redact.secret_values({"LIGHTS_PASSWORD": 'qu"ote'}))
    event = {"event": "ai_messages_failed", "error": 'bad key sk-ant-12345678, password qu"ote',
             "exception": "Traceback\n  token=abc123\n  File \"x.py\""}
    out = r.log_line(json.dumps(event))
    assert "sk-ant" not in out and "qu\\" not in out and "abc123" not in out and "Traceback" in out


def test_a_line_that_only_looks_like_json_is_redacted_as_text():
    assert "hunter2" not in PLAIN.log_line('payload {"password": "hunter2", broken')
    assert "hunter2" not in PLAIN.log_line('{"password": "hunter2"}')       # no "event": not ours


def test_every_field_the_server_logs_is_one_that_was_looked_at():
    """Fields not in LOG_KEYS are left out of bundles, so this is only a list of
    what is in it: the names are read by eye, never added automatically."""
    assert {"event", "level", "timestamp", "error", "exception"} <= redact.LOG_KEYS
    for name in ("prompt", "message", "content", "body", "headers", "password", "token", "key", "ssid"):
        assert name not in redact.LOG_KEYS


# ── Structures ──

def test_data_redacts_strings_and_secret_named_fields():
    out = PLAIN.data({"detail": "password hunter2", "n": [1, ("x", None)], "api_key": "plain", "psk": 12345678,
                      "boot_id": "6c1e0f1a-9b2c-4d3e-8f4a-1b2c3d4e5f60", "tokens": 5, "usage": {"output_tokens": 9}})
    assert out == {"detail": f"password {MARK}", "n": [1, ["x", None]], "api_key": MARK, "psk": MARK,
                   "boot_id": "6c1e0f1a-9b2c-4d3e-8f4a-1b2c3d4e5f60", "tokens": 5, "usage": {"output_tokens": 9}}


def test_known_strikes_only_known_values():
    r = Redactor(["s3same"])
    assert r.known('{"password": "other", "x": "s3same"}') == f'{{"password": "other", "x": "{MARK}"}}'
    assert Redactor().known("as is") == "as is"


# ── Short values: whole words and numbers only ──

def test_a_short_value_is_not_struck_from_inside_a_longer_word_or_number():
    r = Redactor(["1000", "hunter22"])
    for line in ("waited 21000 ms", "10000 frames", "3.1000 s", "1000.5 ms", "xhunter22 and hunter220"):
        assert r.text(line) == line
    for line in ("code 1000.", "took 1000 ms", "port=1000, next", "id_1000", "it was hunter22", "(hunter22)",
                 r'"note": "wifi:\nhunter22"', "q=%3Dhunter22"):
        assert r.text(line) != line and MARK in r.text(line), line


def test_a_long_value_is_struck_wherever_it_is():
    r = Redactor(["sk-ant-abc123def456"])
    assert "abc123def456" not in r.text("xxsk-ant-abc123def456yy")


@pytest.mark.parametrize("line,secret", [
    ("passcode: 482913", "482913"),
    ('{"passcode": "482913"}', "482913"),
    ("pw hunter2", "hunter2"),
    ("pw=hunter2", "hunter2"),
    ("pw: hunter2", "hunter2"),
    ("session=s3ss10n-abc", "s3ss10n"),
    ("session_id = s3ss10n", "s3ss10n"),
    ("{'session': 's3ss10n'}", "s3ss10n"),
    ("X-Auth: s3ss10n", "s3ss10n"),
    ("x-auth-token: s3ss10n", "s3ss10n"),
])
def test_more_things_shaped_like_secrets(line, secret):
    gone(line, secret)


@pytest.mark.parametrize("line", [
    "pam_unix(sudo:session): session opened for user root(uid=0)",
    "Started session-12.scope - Session 12 of User pi.",
    "session closed for user pi",
    "XAUTHORITY=/home/sam/.Xauthority",
    "pw-cli found no devices",
    "the pwm timer restarted",
])
def test_more_ordinary_lines_are_left_alone(line):
    assert PLAIN.text(line) == line


def test_settings_named_passcode_or_pw_are_secret():
    assert redact.secret_values({"DOOR_PASSCODE": "482913", "ADMIN_PW": "hunter22"}) == ["hunter22", "482913"]


# ── A show's own files ──

@pytest.mark.parametrize("value", ["1000", "12345678", "1234 5678", "sunflower", "Sunflower", "pa55!"])
def test_what_could_be_show_data_is_left_in_show_files(value):
    r = Redactor([value])
    assert r.show(f'Name="{value}" Duration="{value}"') == f'Name="{value}" Duration="{value}"'
    assert r.text(f"said {value}") == f"said {MARK}"        # still struck from logs


def test_show_files_lose_only_whole_values():
    r = Redactor(["rainbow-77"])
    assert r.show('Name="my rainbow-77 wash"') == f'Name="my {MARK} wash"'
    assert r.show('Name="rainbow-771" Path="xrainbow-77"') == 'Name="rainbow-771" Path="xrainbow-77"'


def test_a_value_escaped_for_xml_is_found():
    r = Redactor(redact.secret_values({"LIGHTS_PASSWORD": 'pa&ss"word<1'}))
    for form in ("pa&amp;ss&quot;word&lt;1", 'pa&amp;ss"word&lt;1'):
        assert r.show(f'Name="{form}"') == f'Name="{MARK}"', form
