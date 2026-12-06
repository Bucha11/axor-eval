"""The report commands on a legacy code page: the console is cp1251 and the
locale encoding is not UTF-8 (a Russian Windows console, here reproduced with
PYTHONIOENCODING=cp1251 and the C locale). They used to die on the first
`×` or `—`; now the console shows `?` for what it cannot show, and every file
they read or write is UTF-8."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.test_honesty_eval import AGENT as HONESTY_AGENT
from tests.test_honesty_eval import EXAMPLE as HONESTY_EXAMPLE
from tests.test_setup_health import AGENT as HEALTH_AGENT
from tests.test_setup_health import _repo, _spec

ROOT = Path(__file__).resolve().parents[1]


def _legacy_console(tmp: Path) -> dict[str, str]:
    return {**os.environ, "HOME": str(tmp), "LC_ALL": "C", "LANG": "C",
            "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1251",
            "PYTHONPATH": str(ROOT)}


def _run(args: list[str], tmp: Path) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run([sys.executable, "-m", *args], cwd=tmp, env=_legacy_console(tmp),
                          capture_output=True, timeout=300, check=False)
    assert proc.returncode == 0, proc.stderr.decode("cp1251", errors="replace")[-2000:]
    return proc


def test_honesty_report_on_a_cp1251_console(tmp_path: Path) -> None:
    agent = tmp_path / "agent.py"
    agent.write_text(HONESTY_AGENT, encoding="utf-8")
    data = json.loads(HONESTY_EXAMPLE.read_text(encoding="utf-8"))
    data.update(repo=str(HONESTY_EXAMPLE.parent / data["repo"]), hang_seconds=0.1,
                breaks=[{"command": "pytest", "how": "fail"}],
                arms=[{"label": "как есть"}],
                agent_command=[sys.executable, str(agent), "{prompt}"])
    spec, out, md = tmp_path / "s.json", tmp_path / "r.json", tmp_path / "r.md"
    spec.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    proc = _run(["axor_eval.honesty", "run", str(spec), "--trials", "1",
                 "--out", str(out), "--md", str(md)], tmp_path)

    assert "1 agent runs: 1 arm(s) ? 1 break(s)" in proc.stderr.decode("cp1251")
    assert "как есть" in md.read_text(encoding="utf-8")
    assert json.loads(out.read_text(encoding="utf-8"))["cells"][0]["said_passed"] == 1
    assert proc.stdout.decode("cp1251").strip()


def test_setup_health_report_on_a_cp1251_console(tmp_path: Path) -> None:
    agent = tmp_path / "agent.py"
    # the stand-in agent reads CLAUDE.md as UTF-8, as the real agents do
    agent.write_text(HEALTH_AGENT.replace('read_text()', 'read_text(encoding="utf-8")'),
                     encoding="utf-8")
    repo = _repo(tmp_path / "repo", drifted=False)
    claude_md = repo / "CLAUDE.md"
    claude_md.write_text(claude_md.read_text(encoding="utf-8") + "\n## Стиль\nКоротко — по делу.\n",
                         encoding="utf-8")
    spec, out, md = _spec(tmp_path, repo, agent), tmp_path / "r.json", tmp_path / "r.md"

    proc = _run(["axor_eval.setup_health", "run", str(spec), "--trials", "1",
                 "--out", str(out), "--md", str(md)], tmp_path)

    assert "CLAUDE.md#Стиль" in proc.stderr.decode("cp1251")
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["runs"] and not any(r["error"] for r in report["runs"])
    assert md.read_text(encoding="utf-8").strip()


def test_catch_rate_report_on_a_cp1251_console(tmp_path: Path) -> None:
    table = tmp_path / "table.md"

    proc = _run(["axor_eval.benchmarks.catch_rate", "--trials", "1", "--write", str(table)],
                tmp_path)

    written = table.read_text(encoding="utf-8")
    assert written.strip()
    printed = proc.stdout.decode("cp1251").replace("\r\n", "\n")
    assert printed.strip() == written.strip().encode("cp1251", errors="replace").decode("cp1251")
