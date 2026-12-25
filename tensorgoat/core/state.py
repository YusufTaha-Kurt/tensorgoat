"""State directory management (``~/.tensorgoat`` or ``$TENSORGOAT_HOME``).

Layout::

    config.yml               install_secret (32 bytes, hex) and the ``lang`` preference
    state.json               per-scenario records: created, mode, port, pid, solved, hints
    workspace/<scenario_id>  files the player works with
    internal/<scenario_id>   service-side artefacts (models, logs) the player should not need
    state.lock               held while one of the two files above is being changed

Several processes may use the same directory at once (two terminals, or the
command line next to the web interface), so every read-modify-write happens
under a lock, and files are replaced atomically.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from tensorgoat.core import flags

HOME_ENV = "TENSORGOAT_HOME"
SEED_ENV = "TENSORGOAT_SEED"
LANG_ENV = "TENSORGOAT_LANG"

LOCK_TIMEOUT = 10.0
RETRY_SECONDS = 2.0
# POSIX reports the second one when the state directory itself is a file.
_MISSING = (FileNotFoundError, NotADirectoryError)
BROKEN_SUFFIX = ".broken"


def home_dir() -> Path:
    """Resolve the state directory, honouring ``TENSORGOAT_HOME``."""
    override = os.environ.get(HOME_ENV, "").strip()
    if override:
        # Absolute, because services and Docker resolve it from another folder.
        return Path(override).expanduser().absolute()
    return Path.home() / ".tensorgoat"


def _retry_while_shared(action: Any) -> Any:
    """Run ``action``; on Windows, retry while another process has the file open.

    There, replacing a file fails while someone reads it, and opening it fails
    at the moment it is being replaced. Both last a few milliseconds.
    """
    deadline = time.monotonic() + (RETRY_SECONDS if os.name == "nt" else 0.0)
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _read_text(path: Path) -> str:
    # "-sig" also accepts the byte order mark some Windows editors add.
    return _retry_while_shared(lambda: path.read_text(encoding="utf-8-sig"))


def _remove_tree(root: Path) -> None:
    """Delete a folder as far as possible, including write-protected files."""

    def unprotect_and_retry(function: Any, path: str, _error: Any) -> None:
        if os.name != "nt":
            return  # there, the permissions of the folder decide
        try:
            os.chmod(path, stat.S_IWRITE)
            function(path)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(root, onexc=unprotect_and_retry)
    else:
        shutil.rmtree(root, onerror=unprotect_and_retry)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        _retry_while_shared(lambda: os.replace(tmp, path))
    finally:
        tmp.unlink(missing_ok=True)


def _try_lock(handle: Any) -> bool:
    """Take an exclusive lock without waiting. The system drops it if we die."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    # On POSIX closing the file releases the lock.


class State:
    """Read/write access to everything TensorGoat persists between commands."""

    def __init__(self, home: Path | None = None) -> None:
        self.home = Path(home) if home is not None else home_dir()
        # Unreadable files that were replaced; the front end tells the player.
        self.set_aside: list[Path] = []

    # ------------------------------------------------------------------ paths
    @property
    def config_path(self) -> Path:
        return self.home / "config.yml"

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    @property
    def lock_path(self) -> Path:
        return self.home / "state.lock"

    @property
    def workspace_root(self) -> Path:
        return self.home / "workspace"

    @property
    def internal_root(self) -> Path:
        return self.home / "internal"

    def workspace_dir(self, scenario_id: str) -> Path:
        return self.workspace_root / scenario_id

    def internal_dir(self, scenario_id: str) -> Path:
        return self.internal_root / scenario_id

    # ------------------------------------------------------------------ files
    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Keep other processes and threads from changing the files meanwhile.

        Not reentrant. A lock is held for milliseconds, so running into the
        timeout means that the file system has no working locks (some network
        drives); going on without one is then better than refusing to work.
        """
        self.home.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "ab") as handle:
            deadline = time.monotonic() + LOCK_TIMEOUT
            while not (locked := _try_lock(handle)) and time.monotonic() < deadline:
                time.sleep(0.01)
            try:
                yield
            finally:
                if locked:
                    _unlock(handle)

    def _set_aside(self, path: Path) -> None:
        """Keep an unreadable file as ``<name>.broken`` instead of overwriting it."""
        if path.is_file():
            kept = path.with_name(path.name + BROKEN_SUFFIX)
            os.replace(path, kept)
            self.set_aside.append(kept)

    # ----------------------------------------------------------------- config
    def _read_config(self) -> dict[str, Any] | None:
        """The stored configuration; ``None`` when it is missing or unreadable."""
        try:
            loaded = yaml.safe_load(_read_text(self.config_path))
        except (*_MISSING, UnicodeDecodeError, yaml.YAMLError):
            return None
        return loaded if isinstance(loaded, dict) else None

    def load_config(self) -> dict[str, Any]:
        """Load ``config.yml``, creating it (with a fresh secret) on first run."""
        config = self._read_config()
        if config is None or not _is_valid_secret(config.get("install_secret")):
            with self._locked():
                config = self._load_config_locked()
        return config

    def _load_config_locked(self) -> dict[str, Any]:
        config = self._read_config()  # another process may have just created it
        if config is not None and _is_valid_secret(config.get("install_secret")):
            return config
        if config is None:
            self._set_aside(self.config_path)
        config = {**(config or {}), "install_secret": secrets.token_hex(32)}
        self._save_config(config)
        return config

    def _save_config(self, config: dict[str, Any]) -> None:
        _atomic_write(self.config_path, yaml.safe_dump(config, sort_keys=True))

    def install_secret(self) -> str:
        """The per-install secret. ``TENSORGOAT_SEED`` overrides it deterministically."""
        seed = os.environ.get(SEED_ENV, "")
        if seed:
            return flags.derive_secret_from_seed(seed)
        return str(self.load_config()["install_secret"])

    def get_lang(self) -> str | None:
        lang = (self._read_config() or {}).get("lang")
        return lang if isinstance(lang, str) and lang else None

    def set_lang(self, lang: str) -> None:
        with self._locked():
            self._save_config({**self._load_config_locked(), "lang": lang})

    # ------------------------------------------------------------------ state
    def _read_state(self) -> dict[str, Any] | None:
        try:
            data = json.loads(_read_text(self.state_path))
        except (*_MISSING, ValueError):  # includes JSON and Unicode errors
            return None
        return data if isinstance(data, dict) and isinstance(data.get("scenarios"), dict) else None

    def records(self) -> dict[str, dict[str, Any]]:
        stored = (self._read_state() or {"scenarios": {}})["scenarios"]
        return {scenario_id: _clean_record(record) for scenario_id, record in stored.items()}

    def record(self, scenario_id: str) -> dict[str, Any]:
        """Return the record of one scenario (with defaults filled in)."""
        return self.records().get(scenario_id) or _default_record()

    def update_record(self, scenario_id: str, **fields: Any) -> dict[str, Any]:
        """Change some fields of one record; everything else stays as it is on disk."""
        with self._locked():
            data = self._read_state()
            if data is None:
                self._set_aside(self.state_path)
                data = {"scenarios": {}}
            record = {**_clean_record(data["scenarios"].get(scenario_id)), **fields}
            if "hints_unlocked" in fields:
                # Another window may have opened a later hint in the meantime.
                stored = _clean_record(data["scenarios"].get(scenario_id))
                record["hints_unlocked"] = max(stored["hints_unlocked"], fields["hints_unlocked"])
            data["scenarios"][scenario_id] = record
            _atomic_write(self.state_path, json.dumps(data, indent=2, sort_keys=True) + "\n")
        return record

    # ---------------------------------------------------------------- cleanup
    def remove_scenario_files(self, scenario_id: str) -> None:
        _remove_tree(self.workspace_dir(scenario_id))
        _remove_tree(self.internal_dir(scenario_id))

    def reset(self) -> None:
        """Delete configuration and progress, and the folders if they are empty.

        The scenario folders are removed before this, one by one: the home
        folder is the player's choice and may hold files that are not ours.
        """
        for root in (self.workspace_root, self.internal_root):
            try:
                root.rmdir()
            except OSError:
                pass
        for path in (self.config_path, self.state_path):
            path.unlink(missing_ok=True)
            path.with_name(path.name + BROKEN_SUFFIX).unlink(missing_ok=True)
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass  # another command is using it right now


def _default_record() -> dict[str, Any]:
    return {
        "created": False,
        "mode": None,
        "port": None,
        "pid": None,
        "solved": False,
        "hints_unlocked": 0,
    }


def _clean_record(stored: Any) -> dict[str, Any]:
    """A complete record; values a hand-edited file got wrong become defaults."""
    record = _default_record()
    if not isinstance(stored, dict):
        return record
    for name in ("created", "solved"):
        record[name] = stored.get(name) is True
    if stored.get("mode") in ("native", "docker"):
        record["mode"] = stored["mode"]
    for name, low, high in (("port", 1, 65535), ("pid", 1, None), ("hints_unlocked", 0, None)):
        value = stored.get(name)
        if type(value) is int and value >= low and (high is None or value <= high):
            record[name] = value
    return record


def _is_valid_secret(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True
