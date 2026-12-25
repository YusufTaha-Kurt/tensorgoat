"""Start and stop scenario services, natively (default) or with Docker.

Native mode launches ``python -m tensorgoat.core.serve`` as a background
process bound to ``127.0.0.1``. The process watches a token file; removing the
file asks it to shut down, so stopping a service never depends on signalling a
PID that the operating system may have recycled.
"""

from __future__ import annotations

import http.client
import json
import os
import secrets
import shutil
import socket
import string
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from tensorgoat.core.scenario import Scenario
from tensorgoat.core.state import HOME_ENV, State

BIND_HOST = "127.0.0.1"
TOKEN_FILE = "service.token"
LOG_FILE = "service.log"
COMPOSE_PROJECT = "tensorgoat"
DOCKER_DIR_ENV = "TENSORGOAT_DOCKER_DIR"
STOP_TIMEOUT = 6.0

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class RunnerError(Exception):
    """A start/stop failure; ``key`` names the catalogue message to show."""

    def __init__(self, key: str, **details: Any) -> None:
        super().__init__(key)
        self.key = key
        self.details = details


# ------------------------------------------------------------------- probing
def service_url(port: int) -> str:
    return f"http://{BIND_HOST}:{port}"


def probe(port: int, timeout: float = 1.0) -> dict[str, Any] | None:
    """``GET /`` on the local service; ``None`` when nothing (valid) answers."""
    try:
        with _NO_PROXY.open(service_url(port) + "/", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, http.client.HTTPException):
        return None  # the last one: whatever listens there does not speak HTTP
    return data if isinstance(data, dict) else None


def call_service(
    port: int,
    method: str,
    path: str,
    body: Any = None,
    *,
    lang: str | None = None,
    timeout: float = 15.0,
    limit: int = 200_000,
) -> tuple[int, Any]:
    """Send one request to a local scenario service; returns ``(status, body)``.

    Used by the web interface's request console. The target is always
    ``127.0.0.1``: ``path`` must start with ``/``, so it cannot name another host.
    Spaces and non-ASCII letters in it are percent-encoded, as a browser does.
    """
    if not path.startswith("/"):
        raise ValueError("path must start with '/'")
    path = urllib.parse.quote(path, safe=string.punctuation)
    headers = {"Accept": "application/json"}
    if lang:
        headers["Accept-Language"] = lang
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        service_url(port) + path, data=data, method=method, headers=headers
    )
    try:
        with _NO_PROXY.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read(limit)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read(limit)
    except (OSError, ValueError, http.client.HTTPException):
        raise RunnerError("errors.service_unreachable", port=port) from None
    text = raw.decode("utf-8", errors="replace")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def port_is_free(port: int) -> bool:
    """True when nothing is listening on the local port.

    On POSIX a port that was just closed stays in TIME_WAIT for a while. A
    plain bind would then fail although no one listens (and although the
    server, which sets SO_REUSEADDR, could bind fine). Setting SO_REUSEADDR
    here makes the check agree with the server. On Windows the option means
    something else (it would allow binding to a port in use), so it is not set.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((BIND_HOST, port))
        except OSError:
            return False
    return True


def _wait_until_port_is_free(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_is_free(port):
            return True
        time.sleep(0.1)
    return port_is_free(port)


def is_running(scenario: Scenario, record: dict[str, Any]) -> bool:
    """True when the recorded port answers as this very scenario."""
    port = record.get("port")
    if not record.get("created") or not port:
        return False
    answer = probe(int(port))
    return bool(answer) and answer.get("scenario") == scenario.id


def _wait_until_ready(scenario: Scenario, port: int, timeout: float, proc: Any = None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        answer = probe(port, timeout=0.5)
        if answer and answer.get("scenario") == scenario.id:
            return True
        time.sleep(0.15)
    return False


def _log_tail(path: Path, lines: int = 15) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


# -------------------------------------------------------------------- native
def native_command(scenario_id: str, port: int, lang: str, token_file: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "tensorgoat.core.serve",
        scenario_id,
        "--host",
        BIND_HOST,
        "--port",
        str(port),
        "--lang",
        lang,
        "--token-file",
        str(token_file),
    ]


def start_native(
    state: State, scenario: Scenario, port: int, lang: str, timeout: float = 45.0
) -> int:
    """Launch the service process and wait until it answers. Returns its PID."""
    if not port_is_free(port):
        raise RunnerError("errors.port_in_use", port=port)
    internal = state.internal_dir(scenario.id)
    internal.mkdir(parents=True, exist_ok=True)
    token_file = internal / TOKEN_FILE
    token_file.write_text(secrets.token_hex(8), encoding="utf-8")
    log_path = internal / LOG_FILE

    # The service must not import files that happen to lie where the player typed
    # the command (a "random.py" there would shadow the standard library).
    env = {
        **os.environ,
        HOME_ENV: str(state.home.absolute()),
        "PYTHONUNBUFFERED": "1",
        "PYTHONSAFEPATH": "1",  # Python 3.11+; the neutral cwd covers 3.10
    }
    options: dict[str, Any] = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(
            native_command(scenario.id, port, lang, token_file.absolute()),
            cwd=state.home,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            **options,
        )
    try:
        ready = _wait_until_ready(scenario, port, timeout, proc)
    except BaseException:  # Ctrl+C while waiting: nobody would know this process
        _abort_native(proc, token_file)
        raise
    if not ready:
        _abort_native(proc, token_file)
        raise RunnerError("errors.service_failed", log=_log_tail(log_path), log_path=str(log_path))
    return proc.pid


def _abort_native(proc: Any, token_file: Path) -> None:
    token_file.unlink(missing_ok=True)
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=10)


def stop_native(state: State, scenario: Scenario, record: dict[str, Any]) -> None:
    """Ask the service to exit by removing its token file, and wait for that.

    Nothing is ever killed by its recorded PID: after a crash or a reboot that
    number may belong to another program, and the same scenario may be served on
    the port from another state directory.
    """
    token_file = state.internal_dir(scenario.id) / TOKEN_FILE
    token_file.unlink(missing_ok=True)
    port = record.get("port")
    if not port:
        return
    deadline = time.monotonic() + STOP_TIMEOUT
    while time.monotonic() < deadline:
        answer = probe(int(port), timeout=0.3)
        if not answer or answer.get("scenario") != scenario.id:
            # It stopped answering; give the process a moment to release the port
            # so that an immediate restart on the same port succeeds.
            _wait_until_port_is_free(int(port), timeout=5.0)
            return
        time.sleep(0.15)


# -------------------------------------------------------------------- docker
def docker_dir() -> Path | None:
    """Locate ``docker/compose.yml`` (repository checkout or explicit override)."""
    override = os.environ.get(DOCKER_DIR_ENV, "").strip()
    candidates = [Path(override)] if override else []
    candidates.append(Path(__file__).resolve().parents[2] / "docker")
    for candidate in candidates:
        if (candidate / "compose.yml").is_file():
            return candidate
    return None


def compose_command(directory: Path, *args: str) -> list[str]:
    compose_file = str(directory / "compose.yml")
    return ["docker", "compose", "-f", compose_file, "-p", COMPOSE_PROJECT, *args]


def _run_docker(command: list[str], env: dict[str, str], timeout: float) -> tuple[int, str]:
    """Run a Docker command; returns ``(exit code, its output)``.

    Docker writes UTF-8 on every system, also where Python would expect a
    legacy Windows code page.
    """
    try:
        result = subprocess.run(
            command,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 1, f"{' '.join(command[:2])}: no result after {timeout:.0f} s"
    except OSError as error:
        return 1, str(error)
    return result.returncode, (result.stderr.strip() or result.stdout.strip())[-2000:]


def _compose_env(state: State, lang: str) -> dict[str, str]:
    home = str(state.home.absolute())  # a relative path would name a Docker volume
    env = {**os.environ, "TENSORGOAT_HOME_DIR": home, "TENSORGOAT_LANG": lang}
    if hasattr(os, "getuid"):
        # Run the container as the host user, so it can read the mounted state
        # directory whatever its permissions are (it is mounted read-only anyway).
        env.setdefault("TENSORGOAT_UID", str(os.getuid()))
        env.setdefault("TENSORGOAT_GID", str(os.getgid()))
    return env


def _compose_logs(directory: Path, state: State, scenario: Scenario, lines: int = 15) -> str:
    command = compose_command(directory, "logs", "--no-color", "--tail", str(lines), scenario.id)
    return _run_docker(command, _compose_env(state, "en"), timeout=60)[1]


def _require_docker() -> Path:
    """The folder of the compose file, once Docker is known to answer."""
    directory = docker_dir()
    if directory is None:
        raise RunnerError("errors.docker_files_missing")
    if shutil.which("docker") is None:
        raise RunnerError("errors.docker_missing")
    code, output = _run_docker(["docker", "version"], dict(os.environ), timeout=60)
    if code != 0:
        raise RunnerError("errors.docker_failed", log=output)
    return directory


def start_docker(state: State, scenario: Scenario, lang: str, timeout: float = 1200.0) -> None:
    directory = _require_docker()
    command = compose_command(directory, "up", "-d", "--build", scenario.id)
    try:
        code, output = _run_docker(command, _compose_env(state, lang), timeout)
        if code != 0:
            raise RunnerError("errors.docker_failed", log=output)
        if not _wait_until_ready(scenario, int(scenario.port or 0), 60.0):
            log = _compose_logs(directory, state, scenario) or "service did not become ready"
            raise RunnerError("errors.docker_failed", log=log)
    except BaseException:  # also Ctrl+C: do not leave a container behind
        stop_docker(state, scenario)
        raise


def stop_docker(state: State, scenario: Scenario) -> None:
    directory = docker_dir()
    if directory is None or shutil.which("docker") is None:
        return
    command = compose_command(directory, "rm", "--stop", "--force", scenario.id)
    _run_docker(command, _compose_env(state, "en"), timeout=120)


# ------------------------------------------------------------------ dispatch
def check_start(scenario: Scenario, record: dict[str, Any], *, port: int, docker: bool) -> None:
    """Find out early that a start cannot work, while the old service still runs.

    Raises :class:`RunnerError`. A port held by this scenario's own running
    service is fine, because that one is stopped before the new one starts.
    """
    if docker:
        _require_docker()
    if port != record.get("port") or not is_running(scenario, record):
        if not _wait_until_port_is_free(port, timeout=1.0):
            raise RunnerError("errors.port_in_use", port=port)


def start(state: State, scenario: Scenario, *, port: int, lang: str, docker: bool) -> int | None:
    """Start a service in the requested mode; returns the PID in native mode."""
    if docker:
        start_docker(state, scenario, lang)
        return None
    return start_native(state, scenario, port, lang)


def stop(state: State, scenario: Scenario, record: dict[str, Any]) -> None:
    if record.get("mode") == "docker":
        stop_docker(state, scenario)
    elif record.get("mode") == "native":
        stop_native(state, scenario, record)
