# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The laptop client's server address and pin (#19 step 2): no built-in server or pin, wss:// needs a pin, plain
ws:// only when asked for, and a config file under the command line and the environment."""
import pytest

from homespeak.voice.laptop import client
from homespeak.voice.laptop.client import check_link, parse_args

PIN = "0123456789abcdef" * 4


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for k in ("VOICE_SERVER", "VOICE_TLS_PIN", "VOICE_ALLOW_PLAIN", "VOICE_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(client, "CONFIG_PATH", tmp_path / "none.toml")


def args(*a):
    return parse_args(list(a))


def test_no_built_in_server_or_pin(tmp_path):
    a = args("--config", str(tmp_path / "missing.toml"))
    assert a.server == "" and a.tls_pin is None and a.allow_plain is False
    with pytest.raises(SystemExit, match="no server"):
        check_link(a.server, a.tls_pin, a.allow_plain)
    a = args("--config", str(tmp_path / "missing.toml"), "--server", "wss://homespeak.example.lan:8766")
    with pytest.raises(SystemExit, match="tls-pin"):
        check_link(a.server, a.tls_pin, a.allow_plain)
    a = args("--config", str(tmp_path / "missing.toml"), "--server", "wss://homespeak.example.lan:8766",
             "--tls-pin", PIN)
    assert check_link(a.server, a.tls_pin, a.allow_plain) == PIN


def test_plain_ws_needs_allow_plain(tmp_path):
    a = args("--config", str(tmp_path / "x.toml"), "--server", "ws://homespeak.example.lan:8765")
    with pytest.raises(SystemExit, match="allow-plain"):
        check_link(a.server, a.tls_pin, a.allow_plain)
    a = args("--config", str(tmp_path / "x.toml"), "--server", "ws://homespeak.example.lan:8765", "--allow-plain")
    assert check_link(a.server, a.tls_pin, a.allow_plain) is None


def test_env_allow_plain(monkeypatch, tmp_path):
    monkeypatch.setenv("VOICE_SERVER", "ws://h:8765")
    monkeypatch.setenv("VOICE_ALLOW_PLAIN", "1")
    a = args("--config", str(tmp_path / "x.toml"))
    assert a.server == "ws://h:8765" and a.allow_plain is True


def test_config_file_under_env_and_command_line(monkeypatch, tmp_path):
    f = tmp_path / "laptop.toml"
    f.write_text('server = "wss://homespeak.example.lan:8766"\ntls_pin = "' + "AB:" * 31 + 'AB"\n')
    a = args("--config", str(f))
    assert a.server == "wss://homespeak.example.lan:8766" and check_link(a.server, a.tls_pin, False) == "ab" * 32
    monkeypatch.setenv("VOICE_SERVER", "wss://env:8766")
    assert args("--config", str(f)).server == "wss://env:8766"
    assert args("--config", str(f), "--server", "wss://cli:8766").server == "wss://cli:8766"


def test_config_file_allow_plain_and_bad_keys(tmp_path):
    f = tmp_path / "laptop.toml"
    f.write_text('server = "ws://h:8765"\nallow_plain = true\n')
    a = args("--config", str(f))
    assert check_link(a.server, a.tls_pin, a.allow_plain) is None
    f.write_text('sever = "wss://typo:8766"\n')
    with pytest.raises(SystemExit, match="unknown key"):
        args("--config", str(f))


def test_bad_pin_and_bad_scheme():
    with pytest.raises(SystemExit, match="tls-pin"):
        check_link("wss://h:8766", "not-a-pin", False)
    with pytest.raises(SystemExit, match="must be wss"):
        check_link("http://h:8766", PIN, False)


def test_device_name_from_config_env_and_command_line(monkeypatch, tmp_path):
    f = tmp_path / "laptop.toml"
    assert args("--config", str(f)).name == "voice-laptop"
    f.write_text('name = "voice-desk"\n')
    assert args("--config", str(f)).name == "voice-desk"
    monkeypatch.setenv("VOICE_DEVICE", "voice-env")
    assert args("--config", str(f)).name == "voice-env"
    assert args("--config", str(f), "--name", "voice-cli").name == "voice-cli"
