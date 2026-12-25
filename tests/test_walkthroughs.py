"""The Python code printed in the walkthroughs runs as written, in every language."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import SOLUTIONS, free_port, invoke

from tensorgoat.core.scenario import load_service_params
from tensorgoat.core.state import State
from tensorgoat.scenarios import all_scenarios

LANGUAGES = sorted(path.name.split(".")[1] for path in SOLUTIONS.glob("s00_*/WALKTHROUGH.*.md"))
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```$", re.M | re.S)


def _program(path: Path) -> str:
    return "\n".join(PYTHON_BLOCK.findall(path.read_text(encoding="utf-8")))


def _fill_in_the_trigger(code: str, scenario, state: State) -> str:
    """S04 leaves one gap on purpose: the word the player found in the data."""
    if "<trigger>" not in code:
        return code
    params = load_service_params(state.internal_dir(scenario.id))
    return code.replace("<trigger>", params["vocabulary"][int(params["coef"].argmin())])


@pytest.mark.parametrize("scenario", all_scenarios(), ids=lambda scenario: scenario.id)
def test_walkthrough_code_captures_the_flag(scenario, state: State, tmp_path: Path):
    args = ["create", scenario.id]
    port = free_port() if scenario.is_service else None
    if port:
        args += ["--port", str(port)]
    flag = scenario.flag(state)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TENSORGOAT_")}
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        for lang in LANGUAGES:
            created = invoke(*args)  # again for each language: resets query budgets
            assert created.exit_code == 0, created.output
            code = _program(SOLUTIONS / scenario.id / f"WALKTHROUGH.{lang}.md")
            assert code, f"no Python code in the {lang} walkthrough"
            if port:
                assert f":{scenario.port}" in code
                code = code.replace(f":{scenario.port}", f":{port}")
            code = _fill_in_the_trigger(code, scenario, state)
            script = tmp_path / f"walkthrough_{lang}.py"
            script.write_text(code, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(script)],
                cwd=state.workspace_dir(scenario.id),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            assert result.returncode == 0, f"{lang}:\n{result.stdout}\n{result.stderr}"
            # S01 finds the flag in two halves; look for both ends of it.
            assert flag[:12] in result.stdout and flag[-13:] in result.stdout, result.stdout
    finally:
        invoke("destroy", scenario.id)
