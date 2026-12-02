"""The agent CLI as Windows can start it (axor_eval.agent_cli): npm installs
``claude`` and ``codex`` as ``.cmd`` shims, which a bare name does not find and
which would hand the prompt to cmd.exe. Skill evals, setup health and the
honesty eval all start the agent through ``agent_argv``.

Most run everywhere, with the Windows branch switched on; the one marked
``windows`` needs the real thing and node."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from axor_eval import agent_cli
from axor_eval.setup_health import runner as health_runner
from axor_eval.skills.runner import agent_argv
from axor_eval.skills.spec import EvalSpec

# what npm writes for a package's bin (cmd-shim), trimmed to the line that matters
SHIM = ('@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\n'
        'CALL :find_dp0\r\n\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n'
        ') ELSE (\r\n  SET "_prog=node"\r\n  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n)\r\n\r\n'
        'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
        '"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n')

PROMPT = 'fix "the" tests & echo %PATH% | more'


def _npm(folder: Path, script: str = "") -> Path:
    """An npm global folder with claude.cmd; the script it wraps."""
    target = folder / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    target.parent.mkdir(parents=True)
    target.write_text(script or "// the agent\n", encoding="utf-8")
    (folder / "claude.cmd").write_text(SHIM, encoding="utf-8")
    return target


def _spec(agent: str = "claude-code") -> EvalSpec:
    return EvalSpec(skills=(), arms=(), tasks=(), agent=agent)


def test_npms_cmd_runs_as_the_node_script_it_wraps(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    script = _npm(tmp_path)
    (tmp_path / "node.exe").write_text("")
    monkeypatch.setattr(agent_cli, "IS_WINDOWS", True)
    monkeypatch.setattr(agent_cli.shutil, "which",
                        lambda name: str(tmp_path / "claude.cmd") if name == "claude" else None)
    argv = agent_argv(_spec(), PROMPT)
    # node next to the shim first, as npm's shim does; the prompt one argument, untouched
    assert argv[:4] == [str(tmp_path / "node.exe"), str(script), "-p", PROMPT]
    assert argv[4:6] == ["--output-format", "stream-json"]
    # setup health starts the agent through the very same function
    assert health_runner.agent_argv is agent_argv


def test_without_a_node_beside_it_the_one_on_path(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    script = _npm(tmp_path)
    found = {"claude": str(tmp_path / "claude.cmd"), "node": "/bin/node"}
    monkeypatch.setattr(agent_cli, "IS_WINDOWS", True)
    monkeypatch.setattr(agent_cli.shutil, "which", found.get)
    assert agent_cli.resolve(["claude", "-p", "x"]) == ["/bin/node", str(script), "-p", "x"]


def test_an_exe_by_its_path_and_elsewhere_nothing_changes(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    exe = str(tmp_path / "codex.exe")
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: exe)
    monkeypatch.setattr(agent_cli, "IS_WINDOWS", False)
    assert agent_argv(_spec("codex"), "hi")[0] == "codex"
    monkeypatch.setattr(agent_cli, "IS_WINDOWS", True)
    assert agent_argv(_spec("codex"), "hi")[:2] == [exe, "exec"]
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: None)
    # not installed: as given, so the runner says which CLI is missing
    assert agent_argv(_spec(), "hi")[0] == "claude"


def test_a_cmd_that_is_not_npms_is_left_to_windows(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    own = tmp_path / "claude.cmd"
    own.write_text("@echo off\r\nmy-agent %*\r\n", encoding="utf-8")
    monkeypatch.setattr(agent_cli, "IS_WINDOWS", True)
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: str(own))
    assert agent_cli.resolve(["claude", "-p", "x"]) == [str(own), "-p", "x"]


@pytest.mark.skipif(os.name != "nt" or shutil.which("node") is None,
                    reason="needs native Windows and node")
def test_on_windows_the_prompt_reaches_an_npm_agent_as_typed(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _npm(tmp_path, "console.log(JSON.stringify(process.argv.slice(2)))\n")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    out = subprocess.run(agent_argv(_spec(), PROMPT), capture_output=True, text=True,
                         timeout=60, check=True).stdout
    assert json.loads(out)[:2] == ["-p", PROMPT]
