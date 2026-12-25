"""Scenario operations shared by the command line and the local web interface.

Both front ends do the same things to a scenario (create, destroy, open a hint,
check a flag, find the walkthrough). The logic lives here once; the front ends
only decide how to show the result.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tensorgoat.core import flags, i18n, runner
from tensorgoat.core.scenario import Scenario
from tensorgoat.core.state import State

PACKAGE_DIR = Path(__file__).resolve().parent.parent
WALKTHROUGH = "WALKTHROUGH"
REMOVE_ATTEMPTS = 25


def leftover(state: State, scenario_id: str) -> Path | None:
    """One file (or folder) of the scenario that still exists, if there is any."""
    for root in (state.workspace_dir(scenario_id), state.internal_dir(scenario_id)):
        if root.exists():
            return next((path for path in sorted(root.rglob("*")) if path.is_file()), root)
    return None


def remove_files(state: State, scenario_id: str) -> None:
    """Delete workspace and internals; retry while a stopping service holds files.

    Raises :class:`runner.RunnerError` when something cannot be deleted. On
    Windows that is the case while another program has a file open, or while a
    terminal is inside the workspace folder. The internal folder is only used by
    our own service, so on a slow computer it is worth waiting longer for that.
    """
    for attempt in range(3 * REMOVE_ATTEMPTS):
        state.remove_scenario_files(scenario_id)
        remaining = leftover(state, scenario_id)
        if remaining is None:
            return
        ours = remaining.is_relative_to(state.internal_dir(scenario_id))
        if attempt + 1 >= REMOVE_ATTEMPTS and not ours:
            break
        time.sleep(0.2)
    raise runner.RunnerError("errors.files_in_use", path=str(leftover(state, scenario_id)))


def create(
    state: State,
    scenario: Scenario,
    *,
    lang: str,
    port: int | None = None,
    docker: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Generate the artefacts and (re)start the service. Returns the new record.

    ``progress`` receives the catalogue key of each step as it begins. Raises
    :class:`runner.RunnerError` when a file cannot be written or the service
    cannot be started; the files then stay, and creating again is the retry.
    """
    notify = progress or (lambda key: None)
    previous = state.record(scenario.id)
    chosen_port = int(scenario.port or 0)
    if scenario.is_service:
        if not docker:
            # A port chosen once stays the scenario's port until "destroy".
            chosen_port = port or previous["port"] or chosen_port
        runner.check_start(scenario, previous, port=chosen_port, docker=docker)
        # Creating again restarts the service (and resets its counters).
        runner.stop(state, scenario, previous)

    notify("create.generating")
    try:
        scenario.generate(state)
    except PermissionError as error:
        path = error.filename or state.workspace_dir(scenario.id)
        raise runner.RunnerError("errors.files_in_use", path=str(path)) from None
    record = state.update_record(scenario.id, created=True, mode=None, port=None, pid=None)

    if scenario.is_service:
        # Recorded first, so that "destroy" also finds a start that was cut off.
        mode = "docker" if docker else "native"
        state.update_record(scenario.id, mode=mode, port=chosen_port)
        notify("create.starting_service")
        pid = runner.start(state, scenario, port=chosen_port, lang=lang, docker=docker)
        record = state.update_record(scenario.id, pid=pid)
    return record


def stop(state: State, scenario: Scenario) -> None:
    """Stop the service but keep the workspace; creating again starts it."""
    runner.stop(state, scenario, state.record(scenario.id))
    state.update_record(scenario.id, pid=None)


def destroy(state: State, scenario: Scenario) -> None:
    """Stop the service and delete the scenario's files; progress is kept.

    Only what lies in this scenario's own folders is deleted, including files
    the player put there. If files remain, the scenario stays "created", so that
    it can be destroyed again once they are free.
    """
    runner.stop(state, scenario, state.record(scenario.id))
    remove_files(state, scenario.id)
    state.update_record(scenario.id, created=False, mode=None, port=None, pid=None)


def can_destroy(state: State, scenario: Scenario) -> bool:
    """True when there is something to clean up, recorded or left on disk."""
    return state.record(scenario.id)["created"] or leftover(state, scenario.id) is not None


def reset(state: State, scenarios: list[Scenario]) -> None:
    """Stop every service and delete everything TensorGoat created.

    The configuration and the progress go last: if a file is in use, they are
    still there and the command can simply be repeated.
    """
    for scenario in scenarios:
        if can_destroy(state, scenario):
            destroy(state, scenario)
    state.reset()


def submit(state: State, scenario: Scenario, flag: str) -> tuple[bool, bool]:
    """Check a flag. Returns ``(correct, was_already_solved)``."""
    if not flags.verify_flag(state.install_secret(), scenario.id, scenario.slug, flag):
        return False, bool(state.record(scenario.id)["solved"])
    already = bool(state.record(scenario.id)["solved"])
    state.update_record(scenario.id, solved=True)
    return True, already


def solutions_dir() -> Path | None:
    """Where the walkthroughs live: inside an installed package, or in a checkout."""
    for candidate in (PACKAGE_DIR / "_solutions", PACKAGE_DIR.parent / "solutions"):
        if candidate.is_dir():
            return candidate
    return None


def walkthrough_path(scenario: Scenario, lang: str) -> tuple[Path | None, bool]:
    """``(path, fell_back_to_english)`` of a scenario's walkthrough, if it is installed."""
    root = solutions_dir()
    if root is None:
        return None, False
    path, fell_back = i18n.localized_path(root / scenario.id, WALKTHROUGH, "md", lang)
    return (path, fell_back) if path.is_file() else (None, False)
