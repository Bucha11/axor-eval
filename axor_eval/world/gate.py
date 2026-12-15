"""The gate runner (plan C2): the only party whose word reaches a gate.

Not the parent and not the node's host: it runs under its own ``service: gate``
certificate (O1) — another OS user or a container on one machine, separate
machines in a fleet — over its own clone of the repository. It fetches the
commit a node reported by sha, never from the node's workspace; checks the
gate's world predicates there; and signs one record:

``{kind: gate_result, run_id, route_hash, gate, base_sha, head_sha, after,
verdict, outputs, checks, deck_hash}``

which :func:`axor_core.kernel.route.accept_result` accepts and nothing else
can stand in for. ``after`` is the runner's own word that the commit descends
from the base and from the commits the gates before were reached at; it is
checked here with git, not taken from the report.

The leg after a gate does not open while this runs; ``elapsed_s`` is in the
record's checks for the route's price.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from axor_core.kernel import route as kr
from axor_core.kernel.org import Refusal
from axor_wrap.agents import worktrees as wt

from axor_eval.world.predicates import TEST_ID, Check, World, evaluate, git_ok

Sign = Callable[[dict], dict]   # body -> signed document (``federation.org.sign``)


def _resolve(repo: Path, sha: str) -> str:
    """The commit named, from the runner's own clone: fetched from its remote
    by sha when it is not there yet. Never a branch name, never a path."""
    if not sha or not all(c in "0123456789abcdef" for c in sha.lower()) or len(sha) < 7:
        return ""
    try:
        got = wt.git(repo, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}", check=False)
        if not got:
            wt.git(repo, "fetch", "-q", "origin", sha, check=False)
            got = wt.git(repo, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}", check=False)
    except wt.GitError:
        return ""
    return got if got.startswith(sha.lower()) else ""


# while the runner works: no git hook fires (core.hooksPath), no replace ref
# is read, no system or global git config applies, no user-site Python loads.
# None of it makes running a node's code on the runner's own account safe —
# that code can rewrite the clone's objects for a later gate. Node code runs
# under ``sandbox`` (another OS user, a container — K1); without one only a
# development runner (``same_user_ok``) runs it, and its records say so.
_SAFE_ENV = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath",
             "GIT_CONFIG_VALUE_0": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1",
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
             "PYTHONNOUSERSITE": "1"}
# per runner process: the clone as first seen, and the clones seen changed
# since — a change sticks until the runner (and its clone) is rebuilt
_BASELINE: dict[str, str] = {}
_TAINTED: set[str] = set()


class _Tainted(Exception):
    pass


def _fingerprint(repo: Path) -> str:
    """What in the runner's clone can make later git calls run code or read
    other content: its config, hooks, info, replace refs, alternates,
    shallow and commondir. Node code runs in an
    export with no ``.git``; this catches the way back anyway."""
    h = hashlib.sha256()
    try:
        common = Path(wt.git(repo, "rev-parse", "--git-common-dir", check=False) or ".git")
        common = common if common.is_absolute() else repo / common
        # not refs/heads or refs/remotes: a fetch moves those, honestly
        files = [common / n for n in ("config", "shallow", "commondir",
                                      "objects/info/alternates")]
        for d in ("hooks", "info", "refs/replace"):
            files.extend((common / d).rglob("*"))
        for path in sorted(files):
            if path.is_file():
                h.update(str(path).encode() + b"\0" + path.read_bytes())
        packed = common / "packed-refs"
        if packed.is_file():
            h.update(b"".join(line for line in packed.read_bytes().splitlines(True)
                              if b" refs/replace/" in line))
    except (OSError, wt.GitError):
        return "unreadable"
    return h.hexdigest()


_PATH = re.compile(r"(?!-)(?!/)(?!.*(^|/)\.\.(/|$))[A-Za-z0-9_./-]{1,300}")
_TEXT = re.compile(r"(?!-)[^\s\x00-\x1f]{1,300}")


def _output_ok(kind: str, value: str) -> bool:
    """A reported output, before it is bound into any argument: a test id, a
    repository path, or one word — never an option, a space or a path out."""
    if kind == "test":
        return bool(TEST_ID.fullmatch(value))
    if kind == "path":
        return bool(_PATH.fullmatch(value))
    return bool(_TEXT.fullmatch(value))


async def run_gate(*, repo: str | Path, pinned: kr.Pinned, gate_id: str,
                   report: Mapping[str, Any], reached: Mapping[str, str],
                   bound: Mapping[str, str], sign: Sign, org: str, namespace: str,
                   trace: Sequence[Mapping[str, Any]] = (), deck_hash: str = "",
                   coverage_kept: Callable[[str], bool] | None = None,
                   judge: Any = None, sandbox: Sequence[str] | None = None,
                   same_user_ok: bool = False,
                   now: int | None = None, valid_s: int = 3600) -> dict:
    """Check ``gate_id`` at the commit ``report["commit"]`` with the outputs
    ``report["outputs"]`` the node named, and sign what the world showed.
    ``reached``/``bound``: what earlier gate results established (gate ->
    commit; ``gate.output`` -> value). Always returns a signed record: a
    report that cannot be checked is a signed ``fail``, so the node hears why."""
    repo = Path(repo)
    started = time.monotonic()
    checks: list[Check] = []
    after: dict[str, str] = {}
    head = ""
    outputs: dict[str, str] = {}
    key = str(repo.resolve())
    before = _fingerprint(repo)
    _BASELINE.setdefault(key, before)
    saved = {k: os.environ.get(k) for k in _SAFE_ENV}
    os.environ.update(_SAFE_ENV)
    try:
        if key in _TAINTED or before != _BASELINE[key]:
            _TAINTED.add(key)
            raise _Tainted
        head, outputs = await _check(repo, pinned, gate_id, report, reached, bound, trace,
                                     coverage_kept, judge, sandbox, same_user_ok, checks,
                                     after)
    except _Tainted:
        checks.append(Check("runner", False, "the runner's clone changed since this runner "
                            "first used it: it checks nothing until it is rebuilt"))
    except Exception as exc:  # noqa: BLE001 — the runner always answers, signed
        checks.append(Check("runner", False, f"the gate could not be checked: "
                            f"{type(exc).__name__}"))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    if key not in _TAINTED and _fingerprint(repo) != before:
        # the node's code reached the runner's own clone: nothing it checked
        # counts, and nothing later does either until the clone is rebuilt
        _TAINTED.add(key)
        checks.append(Check("runner", False, "the runner's clone changed while the node's "
                            "code ran (hooks, config or refs): rebuild it"))
    # every structural refusal is a failing check, so this is the whole rule
    verdict = "pass" if checks and all(c.holds for c in checks) else "fail"
    issued = int(time.time()) if now is None else now
    body = {"kind": "gate_result", "org": org, "namespace": namespace,
            "doc_id": f"gate_result/{pinned.run_id}/{gate_id}/{head or 'none'}",
            "seq": issued, "issued_at": issued, "not_after": issued + valid_s,
            "run_id": pinned.run_id, "route_hash": pinned.hash, "gate": gate_id,
            "base_sha": pinned.base_sha, "head_sha": head,
            "after": after if verdict == "pass" else {},
            "verdict": verdict, "outputs": outputs if verdict == "pass" else {},
            "deck_hash": deck_hash,
            "isolation": "sandbox" if sandbox is not None else "same_user",
            "checks": [c.record() for c in checks],
            "elapsed_ms": int((time.monotonic() - started) * 1000)}
    return sign(body)


async def _check(repo: Path, pinned: kr.Pinned, gate_id: str, report: Any,
                 reached: Mapping[str, str], bound: Mapping[str, str],
                 trace: Sequence[Mapping[str, Any]],
                 coverage_kept: Callable[[str], bool] | None, judge: Any,
                 sandbox: Sequence[str] | None, same_user_ok: bool,
                 checks: list[Check], after: dict[str, str]) -> tuple[str, dict[str, str]]:
    if not isinstance(report, Mapping):
        report = {}
    gate = pinned.route.gate(gate_id)
    head = _resolve(repo, str(report.get("commit") or ""))
    base = _resolve(repo, pinned.base_sha)
    raw = report.get("outputs") or {}
    outputs = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, Mapping) else {}
    kinds = {o.name: o.kind for o in gate.outputs} if gate else {}

    if gate is None or gate_id not in kr.open_gates(pinned.route, reached):
        checks.append(Check("gate", False, f"gate {gate_id} is not open in this route"))
    elif any(p.kind == "approved_by" for p in gate.world):
        checks.append(Check("gate", False, "the approval gate is a human's"))
    elif not head or not base:
        checks.append(Check("commit", False, "the reported commit or the base is not in "
                            "the repository"))
    elif set(outputs) != set(kinds):
        checks.append(Check("outputs", False, f"gate {gate_id} declares outputs "
                            f"{sorted(kinds)}"))
    elif any(not _output_ok(kinds[k], v) for k, v in outputs.items()):
        checks.append(Check("outputs", False, "an output is not a plain "
                            "test id, path or word"))
    else:
        ancestry = [base, *(reached[a] for a in gate.after)]
        stray = [s for s in ancestry if not git_ok(repo, "merge-base", "--is-ancestor", s, head)]
        if stray:
            checks.append(Check("ancestry", False, f"{head[:12]} does not follow "
                                f"{', '.join(s[:12] for s in stray)}"))
        else:
            after.update({a: reached[a] for a in gate.after})
            world = World(repo, head, base, trace, coverage_kept, judge=judge,
                          run_id=pinned.run_id, sandbox=sandbox, same_user_ok=same_user_ok)
            mine = {**bound, f"{gate_id}.sha": head,
                    **{f"{gate_id}.{k}": v for k, v in outputs.items()}}
            for predicate in gate.world:
                got = kr.bind(predicate, mine)
                if isinstance(got, Refusal):
                    checks.append(Check(predicate.kind, False, got.reason))
                    continue
                checks.append(await evaluate(got.kind, world, got.args))
    return head, outputs
