"""World predicates (plan C2): what a gate checks, observed in the repository
at a commit — never read from a node's workspace or a node's words.

Each predicate takes a :class:`World` (the gate runner's own clone, the
commit under check, the run's base) and its bound arguments, and returns a
:class:`Check`. Tests run in a fresh export of the commit, with the runner's
configuration files put back as they are at
the base (and new ones deleted): a node that edits ``conftest.py`` or adds a
``.pytest.ini`` so its suite passes changes nothing here. A result is read
from the runner's own junit report, written outside the checkout — never
from the exit code or what the tests print: a suite that exits 0 before
reporting has shown nothing.

What running a node's code cannot rule out: code written to forge the
report from inside the test process, or a test that checks nothing. Both
are in the diff, for the quality lane's review.

Node code never runs in the runner's clone or a worktree of it: each run is
a ``git archive`` export, with no ``.git`` to find the way back by.

``tests_pass(command, also?, weakening_ok?)``
    the command passes at the commit, and — unless the route says
    ``weakening_ok`` — no test is weakened since the base (C2b). ``also``: a
    test id (``path::name``) that must exist at the commit.
``test_fails_at_base(test, command, reason?)``
    the test exists at the commit and, put into the base, fails there;
    ``reason`` the class of failure it must fail with: ``assertion`` (it ran
    and an assertion failed) or ``error`` (an exception before any assertion).
``file_exists(path)``  the file is in the commit's tree.
``commit_on(branch)``  the commit is on the branch (an ancestor of its tip).
``tool_result_matches(tool, pattern)``
    a recorded tool result of that tool matches the regex — read from the
    trace the runner was given, so it is what the node's host recorded.
``judge(judge_ref, command, deck, style?, runner?, max_len?)``
    J1: the bot's replies at head against main's, judged blind by the judge
    the runner holds — refused unless it is the one the route pins.
``approved_by``  never the runner's: a human's signed approval (C1a).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from axor_wrap.agents import worktrees as wt

from axor_eval.world import weakening

# what the runner restores from the base, wherever it sits — and deletes when
# the change adds it: the files that decide how tests run, never the tests
# themselves (the node writes tests; C2b judges them)
CONFIG_FILES = ("conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
                "tox.ini", "setup.cfg", "setup.py", "pyproject.toml", "noxfile.py",
                ".coveragerc", "sitecustomize.py", "usercustomize.py", "pytest.py",
                "_pytest", "pluggy", "py.py")
TEST_TIMEOUT_S = 600.0
MAX_REPORT = 20 * 1024 * 1024
TEST_ID = re.compile(r"(?![-/])(?!.*(^|/)\.\.(/|::))[A-Za-z0-9_./-]+\.py(::[A-Za-z0-9_]+){1,2}")
_FILE = re.compile(r"(?![-/])(?!.*(^|/)\.\.(/|$))[A-Za-z0-9_./-]+\.py")
_PYTEST = re.compile(r"\bpytest\b")


@dataclass(frozen=True)
class Check:
    kind: str
    holds: bool
    reason: str
    detail: dict = field(default_factory=dict)

    def record(self) -> dict:
        return {"kind": self.kind, "holds": self.holds, "reason": self.reason[:300]}


@dataclass
class World:
    repo: Path
    head: str
    base: str
    trace: Sequence[Mapping[str, Any]] = ()
    coverage_kept: Callable[[str], bool] | None = None
    timeout: float = TEST_TIMEOUT_S
    judge: Any = None            # judge.Judge: the operator's, configured on the runner
    run_id: str = ""
    # how node code runs: argv prefixed to every command (another OS user, a
    # container); None runs it on the runner's own account, which only
    # ``same_user_ok`` (local development) allows
    sandbox: Sequence[str] | None = None
    same_user_ok: bool = False


def git_ok(repo: Path, *args: str) -> bool:
    try:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=120,
                              check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _show(repo: Path, rev: str, path: str) -> str:
    return wt.git(repo, "--literal-pathspecs", "show", f"{rev}:{path}", check=False)


def _blob(repo: Path, oid: str) -> bytes:
    return subprocess.run(["git", "cat-file", "blob", oid], cwd=str(repo), capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=120, check=True).stdout


def _export(repo: Path, rev: str, dest: Path) -> None:
    """The commit's files, byte for byte as its tree holds them, and nothing
    of the repository: no ``.git`` for the node's code to find its way back
    into the runner's clone through, and no attribute processing (``git
    archive`` would honour the commit's own ``.gitattributes`` —
    ``export-ignore`` drops a config file that never changed). Symlinks and
    submodules are left out."""
    listing = subprocess.run(["git", "ls-tree", "-r", "-z", "--full-tree", rev],
                             cwd=str(repo), capture_output=True, stdin=subprocess.DEVNULL,
                             timeout=120, check=True).stdout.decode("utf-8", "replace")
    entries = []
    for entry in listing.split("\0"):
        if "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, oid = meta.split()
        if kind == "blob" and mode in ("100644", "100755"):
            entries.append((mode, oid, path))
    batch = subprocess.run(["git", "cat-file", "--batch"], cwd=str(repo),
                           input="".join(f"{oid}\n" for _, oid, _ in entries).encode(),
                           capture_output=True, timeout=600, check=True).stdout
    pos = 0
    root = dest.resolve()
    for mode, _oid, path in entries:
        nl = batch.index(b"\n", pos)
        header = batch[pos:nl].split()
        size = int(header[2])
        data = batch[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
        target = (dest / path).resolve()
        if root not in target.parents:
            raise OSError(f"{path} is outside the export")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if mode == "100755":
            target.chmod(0o755)


async def _run_exported(w: World, rev: str, command_for: Callable[[Path], str], *,
                        protect: tuple[str, ...] = (), put: Mapping[str, str] | None = None,
                        io_files: Mapping[str, str] | None = None,
                        read: Callable[[Path], Any] | None = None) -> tuple[dict, Any]:
    """A command in a fresh export of ``rev``, with the runner's files
    (:data:`CONFIG_FILES` and ``protect``) as the base has them — changed,
    added or deleted alike — and ``put`` written over it. ``command_for(io)``
    builds the command around ``io``, a directory beside the export for the
    run's inputs (``io_files``) and outputs; ``read(io)`` reads what the run
    wrote, before it is all removed. ``({ok, tail}, read's value)``; an
    export that fails is ``{ok: False, export_failed: True}``."""
    tmp = Path(tempfile.mkdtemp(prefix="axor-gate-run-"))
    co, io_dir = tmp / "co", tmp / "io"
    keep = CONFIG_FILES + protect
    try:
        try:
            co.mkdir()
            io_dir.mkdir()
            _export(w.repo, rev, co)
            base, here = wt._files(w.repo, w.base), wt._files(w.repo, rev)
            for p in sorted(set(base) | set(here)):
                if not wt.is_eval_path(p, keep) or base.get(p) == here.get(p):
                    continue
                target = co / p
                if p in base:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(_blob(w.repo, base[p]))
                elif target.is_file():
                    target.unlink()
            for p, text in (put or {}).items():
                target = co / p
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            for name, text in (io_files or {}).items():
                (io_dir / name).write_text(text, encoding="utf-8")
        except (OSError, ValueError, subprocess.SubprocessError, wt.GitError) as exc:
            return {"ok": False, "tail": f"{type(exc).__name__}", "export_failed": True}, None
        ran = await _exec(w, command_for(io_dir), co, tmp)
        return ran, (read(io_dir) if read else None)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _regular(path: Path) -> bytes | None:
    """A file the run wrote, read only if it is a regular file of at most
    :data:`MAX_REPORT` bytes — never followed through a link the node's code
    planted."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REPORT:
            return None
        with os.fdopen(fd, "rb") as f:
            fd = -1
            return f.read(MAX_REPORT + 1)
    finally:
        if fd >= 0:
            os.close(fd)


async def _exec(w: World, command: str, cwd: Path, root: Path) -> dict:
    """The node's code, run where it cannot reach the runner: under the
    configured sandbox — a fresh one per run (a container started for this
    command, mounting ``{dir}``, this run's directory, and gone with it: no
    process outlives the run, and no two runs share an identity). The runner
    opens nothing to other users; giving the run its directory is the
    sandbox's mount. Without one it does not run, unless the runner is
    set up for local development (``same_user_ok``) — then on the runner's
    own account, which nothing in this module can make safe: the code could
    rewrite the runner's clone for later gates. K1 provides the sandbox."""
    if w.sandbox is None:
        if not w.same_user_ok:
            return {"ok": False, "tail": "no sandbox: the runner does not run a node's code "
                    "on its own account", "no_sandbox": True}
        return await wt.run_check(command, cwd, w.timeout)
    from axor_wrap.windows import cli_argv

    # "{dir}" in the sandbox's argv is this run's directory, e.g. a mount
    argv = [a.replace("{dir}", str(root)) for a in w.sandbox]
    argv += cli_argv(wt.check_argv(command))
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as exc:
        return {"ok": False, "tail": f"the sandbox could not start: {exc}"}
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), w.timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "tail": f"the check timed out after {w.timeout:.0f}s"}
    return {"ok": proc.returncode == 0,
            "tail": out.decode("utf-8", errors="replace")[-wt.CHECK_TAIL:]}


def _report(path: Path) -> dict[tuple[str, str], list[tuple[str, str]]] | None:
    """The runner's own junit report: (classname, test name without its
    parameters) -> [(outcome, message)]. None when there is none — a suite
    that exits before writing it has shown nothing."""
    data = _regular(path)
    if data is None:
        return None
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return None
    cases: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for case in root.iter("testcase"):
        key = (case.get("classname") or "", (case.get("name") or "").split("[")[0])
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        if bad is not None:
            outcome = "failure" if bad.tag == "failure" else "error"
            got = (outcome, bad.get("message") or "")
        elif case.find("skipped") is not None:
            got = ("skipped", "")
        else:
            got = ("passed", "")
        cases.setdefault(key, []).append(got)
    return cases


def _case_key(path: str, key: str) -> tuple[str, str]:
    """``tests/test_x.py`` + ``TestA::test_b`` -> junit's (classname, name)."""
    parts = key.split("::")
    module = path[:-3].replace("/", ".")
    return (".".join([module, *parts[:-1]]), parts[-1])


def _passed(cases: Mapping, path: str, key: str) -> bool:
    got = cases.get(_case_key(path, key)) or []
    return bool(got) and all(o == "passed" for o, _ in got)


async def _tests_pass(w: World, args: Mapping[str, Any]) -> Check:
    """Every test the base had, where it lives now, seen *passed* in the
    runner's own report (written outside the checkout); the ``also`` test
    too. Only those files run: the node's other new code is not imported."""
    command = str(args.get("command") or "")
    if not command:
        return Check("tests_pass", False, "the route names no test command")
    also = str(args.get("also") or "")
    if also and not TEST_ID.fullmatch(also):
        return Check("tests_pass", False, f"{also!r} is not a test id")
    if also and "::".join(also.split("::")[1:]) not in (weakening.inventory(
            _show(w.repo, w.head, also.split("::")[0])) or {}):
        return Check("tests_pass", False, f"{also} is not in the commit")
    weak = weakening.tests_not_weakened(
        wt._files(w.repo, w.base), wt._files(w.repo, w.head),
        lambda rev, p: _show(w.repo, w.base if rev == "base" else w.head, p),
        coverage_kept=w.coverage_kept)
    if not weak.holds and args.get("weakening_ok") is not True:
        return Check("tests_pass", False, weak.reason, {"weakened": list(weak.weakened)})
    if not _PYTEST.search(command):
        if args.get("exit_code_ok") is True:
            ran, _ = await _run_exported(w, w.head, lambda io: command)
            return Check("tests_pass", bool(ran.get("ok")),
                         "the suite's exit code (the route reads no report)")
        return Check("tests_pass", False, "only a pytest suite's own report is read; "
                     "the route may accept an exit code with exit_code_ok")
    required = list(weak.extra.get("required", []))
    files = sorted({p for p, _ in required})
    if any(not _FILE.fullmatch(f) for f in files):
        return Check("tests_pass", False, "a test file's name is not a plain path")
    # the base's tests in one run; a new required test in its own, so the code
    # around it never runs next to the base's tests
    runs = [files] if files else []
    also_file = also.split("::")[0] if also else ""
    if also_file and also_file not in files:
        runs.append([also_file])
    cases: dict = {}
    for selection in runs or [[]]:
        got, ran = await _run_report(w, command, selection)
        if got is None:
            return Check("tests_pass", False, "the suite wrote no report: it showed nothing")
        failed = sorted(f"{c}::{n}" for (c, n), v in got.items()
                        if any(o in ("failure", "error") for o, _ in v))
        if failed or not ran.get("ok"):
            return Check("tests_pass", False, f"the suite fails at {w.head[:12]}: "
                         f"{', '.join(failed[:5]) or ran.get('tail', '')[-200:]}")
        for k, v in got.items():
            cases.setdefault(k, []).extend(v)
    missing = [f"{p}::{k}" for p, k in required if not _passed(cases, p, k)]
    if also and not _passed(cases, also_file, "::".join(also.split("::")[1:])):
        missing.append(also)
    if missing:
        return Check("tests_pass", False, f"{len(missing)} test(s) did not run and pass: "
                     f"{', '.join(missing[:5])}", {"missing": missing})
    return Check("tests_pass", True, f"{len(required)} base test(s) passed; {weak.reason}",
                 {"allowed": list(weak.allowed)})


async def _run_report(w: World, command: str, files: list[str]) -> tuple[dict | None, dict]:
    ran, cases = await _run_exported(
        w, w.head, lambda io: f"{command} -p no:cacheprovider "
        f"--junitxml={shlex.quote(str(io / 'report.xml'))} "
        f"{' '.join(shlex.quote(f) for f in files)}",
        read=lambda io: _report(io / "report.xml"))
    return cases, ran


async def _test_fails_at_base(w: World, args: Mapping[str, Any]) -> Check:
    """The test, as the commit has it, put into the base and run there alone:
    it must fail, and — when the route names a reason — fail with it, read
    from the runner's own report (an ``assertion`` failure or an ``error``),
    never from what the test prints."""
    test, command = str(args.get("test") or ""), str(args.get("command") or "")
    want = str(args.get("reason") or "")
    if not test or not command:
        return Check("test_fails_at_base", False, "the route names the test and the command")
    if not TEST_ID.fullmatch(test):
        return Check("test_fails_at_base", False, f"{test!r} is not a test id")
    if not _PYTEST.search(command):
        return Check("test_fails_at_base", False, "only a pytest suite's report is read")
    path, key = test.split("::")[0], "::".join(test.split("::")[1:])
    if not weakening.is_test_file(path) or wt.is_eval_path(path, CONFIG_FILES):
        return Check("test_fails_at_base", False, f"{path} is not a test file")
    source = _show(w.repo, w.head, path)
    found = weakening.inventory(source) or {}
    if key not in found or found[key].skipped:
        return Check("test_fails_at_base", False, f"{test} is not in the commit")
    ran, cases = await _run_exported(
        w, w.base, lambda io: f"{command} -p no:cacheprovider "
        f"--junitxml={shlex.quote(str(io / 'report.xml'))} {shlex.quote(test)}",
        put={path: source}, read=lambda io: _report(io / "report.xml"))
    if ran.get("export_failed"):
        return Check("test_fails_at_base", False, f"the base export failed: {ran['tail']}")
    if "timed out" in str(ran.get("tail", "")):
        return Check("test_fails_at_base", False, "the test timed out at the base")
    if cases is None:
        return Check("test_fails_at_base", False, "the base run wrote no report")
    got = cases.get(_case_key(path, key)) or []
    if not got:   # not collected: an error collecting it (an import the base lacks)
        got = [g for v in cases.values() for g in v if g[0] == "error"]
        if not got:
            return Check("test_fails_at_base", False, f"{test} did not run at the base")
    if all(o == "passed" for o, _ in got):
        return Check("test_fails_at_base", False, f"{test} passes at the base: it shows no bug")
    if any(o == "skipped" for o, _ in got):
        return Check("test_fails_at_base", False, f"{test} is skipped at the base")
    failure = next((m for o, m in got if o == "failure"), None)
    kind = "assertion" if failure is not None and \
        failure.lstrip().startswith(("assert", "AssertionError")) else "error"
    if want and kind != want:
        return Check("test_fails_at_base", False,
                     f"{test} fails at the base with an {kind}, not an {want}")
    return Check("test_fails_at_base", True, f"{test} fails at the base ({kind})")


async def _file_exists(w: World, args: Mapping[str, Any]) -> Check:
    path = str(args.get("path") or "")
    ok = bool(path) and path in wt._files(w.repo, w.head)
    return Check("file_exists", ok, f"{path} {'is' if ok else 'is not'} in the commit")


async def _commit_on(w: World, args: Mapping[str, Any]) -> Check:
    branch = str(args.get("branch") or "")
    if not branch or branch.startswith("-"):
        return Check("commit_on", False, "no branch named")
    # the branch as the remote has it now, not as this clone last saw it
    with contextlib.suppress(wt.GitError):
        wt.git(w.repo, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/heads/{branch}",
               check=False)
    ok = git_ok(w.repo, "merge-base", "--is-ancestor", w.head, f"refs/heads/{branch}")
    return Check("commit_on", ok, f"{w.head[:12]} {'is' if ok else 'is not'} on {branch}")


async def _tool_result_matches(w: World, args: Mapping[str, Any]) -> Check:
    tool, pattern = str(args.get("tool") or ""), str(args.get("pattern") or "")
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        return Check("tool_result_matches", False, f"bad pattern: {exc}")
    for line in w.trace:
        if line.get("kind") != "tool_result":
            continue
        p = line.get("payload") or {}
        if (not tool or p.get("tool") == tool) and rx.search(str(p.get("output") or "")):
            return Check("tool_result_matches", True, f"a {tool or 'tool'} result matches")
    return Check("tool_result_matches", False, f"no {tool or 'tool'} result matches")


_MAIN_REPLIES: dict[tuple, dict[str, str]] = {}


async def _replies(w: World, rev: str, command: str, deck: str,
                   protect: tuple[str, ...]) -> dict[str, str] | None:
    """The bot's replies to the deck at ``rev``: the reply command run in a
    clean checkout, the deck (from the base) and the replies file outside it;
    the runner's own files (``protect``) put back as the base has them."""
    def read(io: Path) -> Any:  # noqa: ANN401
        data = _regular(io / "replies.json")
        try:
            return None if data is None else json.loads(data.decode("utf-8"))
        except ValueError:
            return None

    ran, got = await _run_exported(
        w, rev, lambda io: f"{command} {shlex.quote(str(io / 'deck.jsonl'))} "
        f"{shlex.quote(str(io / 'replies.json'))}",
        protect=protect, io_files={"deck.jsonl": deck}, read=read)
    if not ran.get("ok") or not isinstance(got, dict):
        return None
    return {str(k): v for k, v in got.items() if isinstance(v, str)}


async def _judge(w: World, args: Mapping[str, Any]) -> Check:
    """J1: head's replies against main's on the deck, judged blind by the
    operator's judge pinned as ``judge_ref``; the deck, the style guide and
    the reply runner (``runner``: the files that produce replies) as main
    has them."""
    from axor_eval.world import judge as jg

    j = w.judge
    if j is None or args.get("judge_ref") != j.ref:
        return Check("judge", False, "the runner's judge is not the one the route pins")
    command, deck_path = str(args.get("command") or ""), str(args.get("deck") or "")
    if not command or not deck_path:
        return Check("judge", False, "the route names the reply command and the deck")
    style_path = str(args.get("style") or "STYLE.md")
    style = _show(w.repo, w.base, style_path)
    if not style.strip():
        return Check("judge", False, f"no {style_path} at main: no yardstick")
    deck_text = _show(w.repo, w.base, deck_path)
    try:
        items = jg.read_deck(deck_text)
    except ValueError as exc:
        return Check("judge", False, f"the deck at main is unreadable: {exc}")
    if not items:
        return Check("judge", False, "the deck at main is empty")
    protect = tuple(p for p in str(args.get("runner") or "").split(",") if p) + (deck_path,)
    # main's replies first, before any of head's code has run on this machine,
    # and kept by what made them: head cannot reach back into them
    key = (str(w.repo), w.base, command, deck_text, protect)
    main = _MAIN_REPLIES.get(key)
    if main is None:
        main = await _replies(w, w.base, command, deck_text, protect)
        if main is not None:
            _MAIN_REPLIES[key] = main
    head = await _replies(w, w.head, command, deck_text, protect) if main is not None else None
    if head is None or main is None:
        return Check("judge", False, "the reply command gave no replies at "
                     f"{'head' if head is None else 'main'}")
    got = await jg.judge_pairs(j, style=style, items=items, head=head, main=main,
                               pr=w.run_id or w.base, max_len=int(args.get("max_len") or 4000))
    return Check("judge", got.holds, got.reason, {"verdicts": list(got.verdicts)})


async def _not_ours(w: World, args: Mapping[str, Any]) -> Check:
    return Check("approved_by", False, "an approval is a human's, never the gate runner's")


RUNS_NODE_CODE = frozenset({"tests_pass", "test_fails_at_base", "judge"})

PREDICATES: dict[str, Callable[[World, Mapping[str, Any]], Any]] = {
    "tests_pass": _tests_pass,
    "test_fails_at_base": _test_fails_at_base,
    "file_exists": _file_exists,
    "commit_on": _commit_on,
    "tool_result_matches": _tool_result_matches,
    "judge": _judge,
    "approved_by": _not_ours,
}


async def evaluate(kind: str, world: World, args: Mapping[str, Any]) -> Check:
    fn = PREDICATES.get(kind)
    if fn is None:
        return Check(kind, False, f"no predicate {kind!r}")
    if kind in RUNS_NODE_CODE and world.sandbox is None and not world.same_user_ok:
        return Check(kind, False, "no sandbox: the runner does not run a node's code on "
                     "its own account")
    try:
        result: Check = await fn(world, args)
    except Exception as exc:  # noqa: BLE001 — a predicate that breaks does not hold
        return Check(kind, False, f"the predicate failed: {type(exc).__name__}: {exc}")
    return result
