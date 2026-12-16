"""The swarm's merge gate (plan M7, M8, M8b) on the gate runner.

The gate runner is the only holder of push rights to main. Before it merges a
pull request, it checks the PR at its post-rebase commit, fetched by sha:

* **descent:** the head descends from current main;
* **invariants (E2b):** the diff touches no protected path, and
  ``.gitattributes`` always counts as protected. The runner configures merge
  drivers from the spec; it never reads them from the PR's tree;
* **tests:** they pass, and they are not weakened (the C2 predicate);
* **the deck:**
  - items are add-only. Editing or removing an item needs an operator's
    signature;
  - every item names its author and lane;
  - ``beats_main`` counts only the items on actual main when the train
    formed. Items the PR adds itself never count, and neither do items its
    own lane wrote (M8b). Head must lose none of the items main passes, and
    must pass more.

The result is signed under the runner's ``service:gate`` certificate, scoped
to the repository:
``{kind: gate_result, scope: {repo}, repo, lane, head_sha, base_sha, verdict,
checks, deck_hash}``.

The client's signer (M13) signs a merge order only on such a result. The
runner then fast-forwards main to the head. If the head fails main's tests
after the merge, the runner halts merging and proposes a revert. It never
reverts by itself.
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axor_wrap.agents import worktrees as wt

from axor_eval.world import gate as _g
from axor_eval.world.gate import _resolve
from axor_eval.world.predicates import Check, World, evaluate, git_ok

Sign = Callable[[dict], dict]
# rev, the items to run -> item id -> passed (None: the deck could not run)
Score = Callable[[str, Sequence["DeckItem"]], Awaitable[Mapping[str, bool] | None]]

ALWAYS_PROTECTED = (".gitattributes",)


@dataclass(frozen=True)
class DeckItem:
    id: str
    author: str
    lane: str
    body: str            # the item's line, canonical


def _names(repo: Path, *args: str) -> list[str]:
    """Paths as git has them, NUL-separated: never C-quoted."""
    return [p for p in wt.git(repo, args[0], "-z", *args[1:], check=False).split("\0") if p]


def _protected(path: str, patterns: Sequence[str]) -> bool:
    """A pattern with no '/' matches the file's name in any folder (a nested
    ``.gitattributes`` or ``conftest.py`` counts); one with '/' the path."""
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, g) or ("/" not in g and fnmatch.fnmatch(name, g))
               for g in patterns)


@contextlib.contextmanager
def _guarded(repo: Path) -> Iterator[bool]:
    """The gate runner's protections for its clone (as run_gate): no hook,
    replace ref, system or global config while it works; a clone changed
    since first use (by node code run on its account) checks nothing until it
    is rebuilt. Yields whether the clone is still clean."""
    key = str(repo.resolve())
    before = _g._fingerprint(repo)
    _g._BASELINE.setdefault(key, before)
    saved = {k: os.environ.get(k) for k in _g._SAFE_ENV}
    os.environ.update(_g._SAFE_ENV)
    clean = key not in _g._TAINTED and before == _g._BASELINE[key]
    try:
        yield clean
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if _g._fingerprint(repo) != before:
            _g._TAINTED.add(key)
        if not clean:
            _g._TAINTED.add(key)


def read_deck(repo: Path, rev: str, deck_dir: str) -> dict[str, DeckItem] | str:
    """The deck at ``rev``: every ``*.jsonl`` under ``deck_dir``. Returns
    the reason as a string when an item lacks an id, author or lane, or when
    an id repeats."""
    out: dict[str, DeckItem] = {}
    listed = _names(repo, "ls-tree", "-r", "--name-only", rev, "--", deck_dir)
    for path in sorted(p for p in listed if p.endswith(".jsonl")):
        text = wt.git(repo, "show", f"{rev}:{path}", check=False)
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                return f"{path}:{n} is not JSON"
            if not isinstance(item, dict) or not all(
                    isinstance(item.get(k), str) and item.get(k)
                    for k in ("id", "author", "lane")):
                return f"{path}:{n} names no id, author and lane"
            if item["id"] in out:
                return f"deck item {item['id']} appears twice"
            out[item["id"]] = DeckItem(item["id"], item["author"], item["lane"],
                                       json.dumps(item, sort_keys=True))
    return out


def deck_hash(items: Mapping[str, DeckItem]) -> str:
    return hashlib.sha256("\n".join(items[k].body for k in sorted(items)).encode()).hexdigest()


def counted(main_items: Mapping[str, DeckItem], lane: str) -> list[DeckItem]:
    """The items a lane's PR is scored on (M8b): those on main when its
    train formed, none of which its own lane wrote."""
    return [main_items[k] for k in sorted(main_items) if main_items[k].lane != lane]


def beats_main(head: Mapping[str, bool], main: Mapping[str, bool],
               items: Sequence[DeckItem]) -> tuple[bool, str]:
    ids = [i.id for i in items]
    lost = [i for i in ids if main.get(i) and not head.get(i)]
    if lost:
        return False, f"loses {len(lost)} item(s) main passes: {', '.join(lost[:5])}"
    won, had = sum(bool(head.get(i)) for i in ids), sum(bool(main.get(i)) for i in ids)
    if won <= had:
        return False, f"passes {won} of {len(ids)} counted items, main {had}: no gain"
    return True, f"passes {won} of {len(ids)} counted items, main {had}"


@dataclass
class MergeGate:
    repo: Path
    repo_name: str
    deck_dir: str
    protected: Sequence[str]
    test_command: str
    score: Score
    sign: Sign
    org: str
    namespace: str
    # a signed operator approval of a deck edit: (statement, head_sha) -> holds
    operator_ok: Callable[[Any, str], bool] = lambda _s, _h: False
    sandbox: Sequence[str] | None = None
    same_user_ok: bool = False
    valid_s: int = 3600
    halted: bool = False
    _main_scores: dict[tuple[str, str], Mapping[str, bool] | None] = field(
        default_factory=dict)

    async def check(self, pr: Mapping[str, Any], main_sha: str,
                    *, now: int | None = None) -> dict:
        """Check a PR (``{lane, head_sha, deck_approval?}``) against
        ``main_sha``, the actual main when its train formed. Always returns
        a signed record."""
        checks: list[Check] = []
        # the lane is the slot's, from its signed spawn (M4), never the PR's
        # word: the signer (M13) checks it against the slot it spawned
        lane = str(pr.get("lane") or "")
        head = main = hashed = ""
        with _guarded(self.repo) as clean:
            if not clean:
                checks.append(Check("runner", False, "the runner's clone changed since this "
                                    "runner first used it: it checks nothing until rebuilt"))
            else:
                head = _resolve(self.repo, str(pr.get("head_sha") or ""))
                main = _resolve(self.repo, main_sha)
                try:
                    hashed = await self._check(pr, lane, head, main, checks)
                except Exception as exc:  # noqa: BLE001 - the runner always answers, signed
                    checks.append(Check("runner", False, f"the gate could not be checked: "
                                        f"{type(exc).__name__}"))
        if str(self.repo.resolve()) in _g._TAINTED and all(c.kind != "runner" for c in checks):
            checks.append(Check("runner", False, "the runner's clone changed while the node's "
                                "code ran: rebuild it"))
        verdict = "pass" if checks and all(c.holds for c in checks) else "fail"
        issued = int(time.time()) if now is None else now
        return self.sign({
            "kind": "gate_result", "org": self.org, "namespace": self.namespace,
            "doc_id": f"gate_result/{self.repo_name}/{head or 'none'}/{main or 'none'}",
            "seq": issued, "issued_at": issued, "not_after": issued + self.valid_s,
            "scope": {"repo": self.repo_name}, "repo": self.repo_name, "lane": lane,
            "head_sha": head, "base_sha": main, "verdict": verdict, "deck_hash": hashed,
            "isolation": "sandbox" if self.sandbox is not None else "same_user",
            "checks": [c.record() for c in checks]})

    async def _check(self, pr: Mapping[str, Any], lane: str, head: str, main: str,
                     checks: list[Check]) -> str:
        if not lane:
            checks.append(Check("lane", False, "the PR names no lane"))
            return ""
        if not head or not main:
            checks.append(Check("commit", False, "the head or main is not in the repository"))
            return ""
        if not git_ok(self.repo, "merge-base", "--is-ancestor", main, head):
            checks.append(Check("descent", False, f"{head[:12]} is not rebased on main "
                                f"{main[:12]}"))
            return ""
        checks.append(Check("descent", True, "rebased on main"))
        changed = _names(self.repo, "diff", "--name-only", "--no-renames", main, head)
        touched = [p for p in changed if _protected(p, (*ALWAYS_PROTECTED, *self.protected))]
        checks.append(Check("invariants", not touched,
                            f"touches protected {', '.join(touched[:5])}" if touched
                            else "no protected path touched"))
        world = World(self.repo, head, main, sandbox=self.sandbox,
                      same_user_ok=self.same_user_ok)
        checks.append(await evaluate("tests_pass", world, {"command": self.test_command}))
        main_items = read_deck(self.repo, main, self.deck_dir)
        head_items = read_deck(self.repo, head, self.deck_dir)
        if isinstance(main_items, str) or isinstance(head_items, str):
            checks.append(Check("deck", False, str(head_items if isinstance(head_items, str)
                                                   else main_items)))
            return ""
        edited = sorted(k for k in main_items
                        if k not in head_items or head_items[k] != main_items[k])
        if edited and not self.operator_ok(pr.get("deck_approval"), head):
            checks.append(Check("deck", False, "edits or removes deck item(s) "
                                f"{', '.join(edited[:5])}: that needs an operator's signature"))
        else:
            # a lane writes items only under its own name: it can never write
            # an item it is later scored on (M8b)
            foreign = sorted(k for k in head_items if k not in main_items
                             and head_items[k].lane != lane)
            if foreign:
                checks.append(Check("deck", False, f"adds item(s) {', '.join(foreign[:5])} "
                                    f"under another lane than {lane}"))
            else:
                checks.append(Check("deck", True, f"{len(head_items) - len(main_items)} "
                                    "item(s) added" + (", edits signed" if edited else "")))
        items = counted(main_items, lane)
        if not items:
            checks.append(Check("beats_main", False, "no deck item on main counts for "
                                f"lane {lane}"))
            return deck_hash(main_items)
        key = (main, deck_hash(main_items))
        main_scores = self._main_scores.get(key)
        if main_scores is None:                     # main's side, cached by sha once it ran
            main_scores = await self.score(main, list(main_items.values()))
            if main_scores is not None:
                self._main_scores[key] = main_scores
        head_scores = await self.score(head, items)
        if main_scores is None or head_scores is None:
            checks.append(Check("beats_main", False, "the deck could not run"))
        else:
            ok, why = beats_main(head_scores, main_scores, items)
            checks.append(Check("beats_main", ok, why))
        return deck_hash(main_items)

    async def merge(self, order_ok: bool, head_sha: str, main_sha: str,
                    *, branch: str = "main") -> dict:
        """Fast-forward ``branch`` to the head of a merge order the signer
        signed (``order_ok``: its envelope verified by the caller), then run
        the tests on the new main. A failure halts merging and proposes a
        revert."""
        if self.halted:
            return {"merged": False, "why": "merging is halted"}
        if not order_ok:
            return {"merged": False, "why": "no signed merge order"}
        with _guarded(self.repo) as clean:
            if not clean:
                return {"merged": False, "why": "the runner's clone changed: rebuild it"}
            return await self._merge(head_sha, main_sha, branch)

    async def _merge(self, head_sha: str, main_sha: str, branch: str) -> dict:
        head, main = _resolve(self.repo, head_sha), _resolve(self.repo, main_sha)
        current = wt.git(self.repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
                         check=False)
        if not head or not main or current != main:
            return {"merged": False, "why": "main has moved: check again on the new main"}
        if not git_ok(self.repo, "merge-base", "--is-ancestor", main, head):
            return {"merged": False, "why": "not a fast-forward"}
        wt.git(self.repo, "update-ref", f"refs/heads/{branch}", head, main)
        world = World(self.repo, head, main, sandbox=self.sandbox,
                      same_user_ok=self.same_user_ok)
        after = await evaluate("tests_pass", world, {"command": self.test_command})
        if not after.holds:
            self.halted = True
            return {"merged": True, "halted": True,
                    "propose": {"kind": "revert", "head_sha": head, "to": main,
                                "why": after.reason}}
        return {"merged": True, "halted": False}
