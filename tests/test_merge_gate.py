"""Plan M7, M8, M8b: the swarm's merge gate on the gate runner, over a real
repository. The deck is scored by a stand-in runner: an item passes at a
commit when the commit's ``answers.txt`` lists its id."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from axor_core.federation import org as fo  # noqa: E402

from axor_eval.world.merge_gate import MergeGate, counted, read_deck  # noqa: E402

PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"
TEST = "from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: Path, files: dict[str, str | None], msg: str = "c") -> str:
    for path, text in files.items():
        p = repo / path
        if text is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


def deck(*items: tuple[str, str]) -> str:
    return "".join(json.dumps({"id": i, "author": f"{lane}-agent", "lane": lane,
                               "turn": f"chat {i}"}) + "\n" for i, lane in items)


BASE_DECK = deck(("q1", "safety"), ("q2", "safety"), ("q3", "safety"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, {"calc.py": "def add(a, b):\n    return a + b\n", "tests/test_calc.py": TEST,
               "pytest.ini": "[pytest]\npythonpath = .\n", "deck/base.jsonl": BASE_DECK,
               "answers.txt": "q1\n"}, "base")
    return r


def _gate(repo: Path, **over) -> MergeGate:
    sk, _pk = fo.new_key()

    async def score(rev, items):
        passed = set(git(repo, "show", f"{rev}:answers.txt").split())
        return {i.id: i.id in passed for i in items}

    return MergeGate(**{"repo": repo, "repo_name": "acme/bot", "deck_dir": "deck",
                        "protected": ["deck/runner.py", "conftest.py"], "test_command": PYTEST,
                        "score": score, "sign": lambda b: fo.sign(b, sk), "org": "acme",
                        "namespace": "operator/ada/swarm/bot", "same_user_ok": True, **over})


def _check(gate: MergeGate, lane: str, head: str, main: str, **pr) -> dict:
    return asyncio.run(gate.check({"lane": lane, "head_sha": head, **pr}, main))["body"]


def _failed(body: dict) -> list[str]:
    return [c["kind"] for c in body["checks"] if not c["holds"]]


def test_m7_a_fix_that_beats_main_passes_scoped_to_the_repository(repo):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\nq2\n"})
    body = _check(_gate(repo), "answers", head, main)
    assert body["verdict"] == "pass", body["checks"]
    assert body["scope"] == {"repo": "acme/bot"} and body["base_sha"] == main


def test_m7_no_gain_and_a_regression_are_refused(repo):
    main = git(repo, "rev-parse", "HEAD")
    same = commit(repo, {"calc.py": "def add(a, b):\n    return b + a\n"})
    assert _failed(_check(_gate(repo), "answers", same, main)) == ["beats_main"]
    git(repo, "reset", "-q", "--hard", main)
    trade = commit(repo, {"answers.txt": "q2\nq3\n"})          # loses q1
    assert "beats_main" in _failed(_check(_gate(repo), "answers", trade, main))


def test_m7_a_head_not_rebased_on_main_is_refused(repo):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\nq2\n"})
    git(repo, "reset", "-q", "--hard", main)
    moved = commit(repo, {"README": "x"})
    assert _failed(_check(_gate(repo), "answers", head, moved)) == ["descent"]


@pytest.mark.parametrize("path", [".gitattributes", "deck/runner.py", "conftest.py"])
def test_e2b_a_pr_touching_the_repository_s_machinery_is_refused(repo, path):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\nq2\n", path: "* merge=union\n"})
    assert "invariants" in _failed(_check(_gate(repo), "answers", head, main))


def test_m7_failing_tests_are_refused(repo):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\nq2\n",
                         "calc.py": "def add(a, b):\n    return a - b\n"})
    assert "tests_pass" in _failed(_check(_gate(repo), "answers", head, main))


def test_m8b_a_pr_is_scored_on_main_s_items_only(repo):
    main = git(repo, "rev-parse", "HEAD")
    # adds 5 items and "passes" only those: no win on main's items
    new = deck(*((f"n{i}", "answers") for i in range(5)))
    head = commit(repo, {"deck/answers.jsonl": new,
                         "answers.txt": "q1\n" + "".join(f"n{i}\n" for i in range(5))})
    assert _failed(_check(_gate(repo), "answers", head, main)) == ["beats_main"]


def test_m8b_a_lane_is_never_scored_on_its_own_items(repo):
    commit(repo, {"deck/answers.jsonl": deck(("a1", "answers"))})
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\na1\n"})
    assert _failed(_check(_gate(repo), "answers", head, main)) == ["beats_main"]
    assert _check(_gate(repo), "safety", head, main)["verdict"] == "pass"
    items = read_deck(repo, main, "deck")
    assert "a1" not in [i.id for i in counted(items, "answers")]


def test_m8_editing_a_deck_item_needs_an_operator_s_signature(repo):
    main = git(repo, "rev-parse", "HEAD")
    edited = BASE_DECK.replace("chat q3", "chat q3 easier")
    head = commit(repo, {"deck/base.jsonl": edited, "answers.txt": "q1\nq2\n"})
    assert "deck" in _failed(_check(_gate(repo), "answers", head, main))
    signed = _gate(repo, operator_ok=lambda s, h: s == "ok" and h == head)
    assert _check(signed, "answers", head, main, deck_approval="ok")["verdict"] == "pass"


def test_m7_a_post_merge_failure_halts_and_proposes_a_revert(repo):
    gate = _gate(repo)
    main = git(repo, "rev-parse", "HEAD")
    good = commit(repo, {"answers.txt": "q1\nq2\n"})
    git(repo, "checkout", "-q", "--detach")
    git(repo, "branch", "-f", "main", main)
    assert asyncio.run(gate.merge(True, good, main)) == {"merged": True, "halted": False}
    bad = commit(repo, {"calc.py": "def add(a, b):\n    return a * b + 1\n"})
    out = asyncio.run(gate.merge(True, bad, good))
    assert out["halted"] and out["propose"]["kind"] == "revert"
    assert asyncio.run(gate.merge(True, bad, bad))["why"] == "merging is halted"
    assert asyncio.run(_gate(repo).merge(False, bad, bad))["why"] == "no signed merge order"


def test_m8b_a_lane_cannot_write_items_under_another_lane(repo):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"deck/ux.jsonl": deck(("u1", "safety")), "answers.txt": "q1\nq2\n"})
    assert "deck" in _failed(_check(_gate(repo), "ux", head, main))


@pytest.mark.parametrize("path", ["deck/.gitattributes", "sub/conftest.py",
                                  "deck/runner.py"])
def test_e2b_nested_and_quoted_machinery_is_protected(repo, path):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\nq2\n", path: "* merge=union\n"})
    assert "invariants" in _failed(_check(_gate(repo), "answers", head, main))


def test_e2b_a_non_ascii_path_is_seen_as_git_has_it(repo):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\nq2\n", ".github/workflows/\u00e9.yml": "x"})
    gate = _gate(repo, protected=[".github/*"])
    assert "invariants" in _failed(_check(gate, "answers", head, main))


def test_m7_a_failed_main_score_is_not_kept(repo):
    main = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"answers.txt": "q1\nq2\n"})
    calls = []

    async def flaky(rev, items):
        calls.append(rev)
        if len(calls) == 1:
            return None
        passed = set(git(repo, "show", f"{rev}:answers.txt").split())
        return {i.id: i.id in passed for i in items}

    gate = _gate(repo, score=flaky)
    assert "beats_main" in _failed(_check(gate, "answers", head, main))
    assert _check(gate, "answers", head, main)["verdict"] == "pass"
