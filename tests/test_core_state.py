from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tensorgoat.core.state import State, home_dir


def test_home_dir_honours_env(isolated_home: Path, monkeypatch):
    assert home_dir() == isolated_home
    monkeypatch.delenv("TENSORGOAT_HOME")
    assert home_dir() == Path.home() / ".tensorgoat"


def test_config_is_created_on_first_use(state: State):
    assert not state.config_path.exists()
    config = state.load_config()
    assert len(config["install_secret"]) == 64
    assert (
        yaml.safe_load(state.config_path.read_text())["install_secret"]
        == (config["install_secret"])
    )


def test_lang_preference_roundtrip(state: State):
    assert state.get_lang() is None
    state.set_lang("tr")
    assert State(state.home).get_lang() == "tr"


def test_records_have_defaults_and_persist(state: State):
    assert state.record("s00_first_flag") == {
        "created": False,
        "mode": None,
        "port": None,
        "pid": None,
        "solved": False,
        "hints_unlocked": 0,
    }
    state.update_record("s00_first_flag", created=True, hints_unlocked=2)
    state.update_record("s00_first_flag", solved=True)
    record = State(state.home).record("s00_first_flag")
    assert record["created"] and record["solved"] and record["hints_unlocked"] == 2
    assert list(state.records()) == ["s00_first_flag"]


@pytest.mark.parametrize("content", [b"{not json", b"", b"[]", b'{"scenarios": []}', b"\xff\xfe"])
def test_unreadable_state_file_is_tolerated_and_kept(state: State, content: bytes):
    state.home.mkdir(parents=True)
    state.state_path.write_bytes(content)
    assert state.records() == {}
    state.update_record("s00_first_flag", solved=True)
    assert state.record("s00_first_flag")["solved"] is True
    assert (state.home / "state.json.broken").read_bytes() == content


def test_wrong_values_in_a_record_become_defaults(state: State):
    state.home.mkdir(parents=True)
    wrong = {"created": True, "port": "80x", "pid": -4, "hints_unlocked": None, "mode": 7}
    data = {"scenarios": {"s00_first_flag": wrong, "s01_hidden_weights": "text"}}
    state.state_path.write_text(json.dumps(data), encoding="utf-8")
    assert state.record("s00_first_flag") == {
        "created": True,
        "mode": None,
        "port": None,
        "pid": None,
        "solved": False,
        "hints_unlocked": 0,
    }
    assert state.record("s01_hidden_weights")["created"] is False


@pytest.mark.parametrize("content", [b"lang: [tr", b"", b"- a", b"\xff\xfe", b"install_secret: 5"])
def test_unreadable_config_file_is_replaced(state: State, content: bytes):
    state.home.mkdir(parents=True)
    state.config_path.write_bytes(content)
    assert state.get_lang() is None
    assert len(state.load_config()["install_secret"]) == 64
    state.set_lang("tr")
    assert State(state.home).get_lang() == "tr"


WRITER = """
import sys
from tensorgoat.core.state import State
state = State()
name = sys.argv[1]
state.load_config()
print("ready", flush=True)
sys.stdin.readline()
for level in range(1, 41):
    state.update_record(name, hints_unlocked=level)
    assert state.record(name)["hints_unlocked"] == level
print(state.load_config()["install_secret"])
"""


def test_two_processes_do_not_lose_each_others_updates(state: State):
    """The whole read, update and save is one step, also on the very first run."""
    names = ("s00_first_flag", "s01_hidden_weights")
    writers = [
        subprocess.Popen(
            [sys.executable, "-c", WRITER, name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        for name in names
    ]
    for writer in writers:
        assert writer.stdout.readline().strip() == "ready"
    for writer in writers:
        writer.stdin.write("go\n")
        writer.stdin.flush()
    secrets = [writer.communicate(timeout=60)[0].strip() for writer in writers]
    assert [writer.returncode for writer in writers] == [0, 0]
    assert secrets[0] == secrets[1]
    assert {name: state.record(name)["hints_unlocked"] for name in names} == dict.fromkeys(
        names, 40
    )
    assert not list(state.home.glob("*.tmp"))


def test_an_opened_hint_is_never_closed_again(state: State):
    state.update_record("s00_first_flag", hints_unlocked=2)
    state.update_record("s00_first_flag", hints_unlocked=1)
    assert state.record("s00_first_flag")["hints_unlocked"] == 2


def test_reset_removes_everything(state: State):
    state.load_config()
    state.update_record("s00_first_flag", created=True)
    state.workspace_root.mkdir()
    state.internal_root.mkdir()
    state.reset()
    assert not state.config_path.exists()
    assert not state.state_path.exists()
    assert not state.workspace_root.exists()
    assert not state.internal_root.exists()


def test_reset_keeps_files_that_are_not_ours(state: State):
    foreign = state.workspace_root / "my_thesis" / "chapter1.txt"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("keep me", encoding="utf-8")
    state.load_config()
    state.reset()
    assert foreign.read_text(encoding="utf-8") == "keep me"
    assert not state.config_path.exists()


def test_a_byte_order_mark_does_not_cost_the_progress(state: State):
    """Some Windows editors add one when a file is saved."""
    state.update_record("s00_first_flag", solved=True)
    state.set_lang("tr")
    for path in (state.state_path, state.config_path):
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    assert state.record("s00_first_flag")["solved"] is True
    assert state.get_lang() == "tr"
    assert not state.set_aside


def test_write_protected_workspace_files_are_deleted(state: State):
    folder = state.workspace_dir("s00_first_flag")
    folder.mkdir(parents=True)
    path = folder / "notes.txt"
    path.write_text("x", encoding="utf-8")
    path.chmod(0o444)
    state.remove_scenario_files("s00_first_flag")
    assert not folder.exists()


def test_relative_home_is_made_absolute(monkeypatch):
    monkeypatch.setenv("TENSORGOAT_HOME", "tg")
    assert home_dir() == Path.cwd() / "tg"
