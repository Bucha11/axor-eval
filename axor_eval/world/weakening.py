"""``tests_not_weakened(base, head)`` (plan C2, C2b): no existing test removed,
skipped, or left with fewer assertions than it had at the base commit.

A suite that passes because the failing test is gone is not a green suite.
This is the default half of ``tests_pass``, so a gate needs no held-out set.

Two halves. Here, from the source at both commits (Python's ``ast``): a test
is a ``test_*`` function at module level or a ``test_*`` method of a
``Test*`` (or ``TestCase``) class, keyed ``path::Class::name``; a test moved
into a file the change adds keeps its key by name. The source can hide a test
in many ways (``del``, ``__test__ = False``, an aliased skip mark, an empty
``parametrize``), so the gate runner's half is what decides: every test this
returns as ``required`` must appear *passed* in the runner's own report.
Neither half can tell a meaningful assertion from ``assert True``, nor code
added inside a test's body that patches what it tests — that is the quality
lane's review. Code around a test is checked: its decorators and arguments,
the module's own code, test-directory support files, and helpers elsewhere
that assert or import a test library.
Assertions are ``assert`` statements and calls of
``pytest.raises``/``warns``/``approx`` or a ``self.assert*`` method. Skipped:
a skip/skipif/xfail mark on the test, its class or the module
(``pytestmark``), or a ``pytest.skip`` call opening the test. Assertions in a
nested function do not count: it may never be called.

C2b — consolidation. A removed or weakened test is allowed when the module it
tests is removed in the same change — a module the test imports, named like
the test file (``tests/test_x.py`` → ``…x``), that no file at the head still
provides (not ``x.py`` turned into ``x/__init__.py``)
and, when a coverage map is given (M6a), coverage of the items that name the
module does not drop. Anything else needs a review from the lane that owns
quality: it fails here.

Python only for now; a non-Python test file that disappears counts as removed.
"""
from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

_ASSERT_CALLS = frozenset({"raises", "warns", "approx", "deprecated_call"})
_SKIP_MARKS = frozenset({"skip", "skipif", "xfail"})


@dataclass(frozen=True)
class CaseInfo:
    asserts: int
    skipped: bool
    # its decorators and arguments: code that runs before the test does
    frame: str = ""
    # its body without its docstring: a test renamed keeps it
    body: str = ""


@dataclass(frozen=True)
class Weakening:
    holds: bool
    weakened: tuple[str, ...] = ()      # "key: removed | skipped | fewer assertions (3 -> 1)"
    allowed: tuple[str, ...] = ()       # weakened, but allowed by C2b
    reason: str = ""
    extra: dict = field(default_factory=dict)


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return (name.startswith("test_") or name.endswith("_test.py") or
            name.endswith((".test.js", ".test.ts", ".spec.js", ".spec.ts"))) and \
        "." in name


def _is_skip(node: ast.AST) -> bool:
    """``pytest.mark.skip``, ``mark.skipif(...)``, ``unittest.skip(...)``…"""
    if isinstance(node, ast.Call):
        node = node.func
    while isinstance(node, ast.Attribute):
        if node.attr in _SKIP_MARKS or node.attr in ("skipIf", "skipUnless", "expectedFailure"):
            return True
        node = node.value
    return isinstance(node, ast.Name) and node.id in _SKIP_MARKS


def _asserts(fn: ast.AST) -> int:
    """Assertions in the test's own body — not in a nested function or class,
    which may never be called."""
    n = 0
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.Assert):
            n += 1
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else \
                f.id if isinstance(f, ast.Name) else ""
            if name in _ASSERT_CALLS or name.startswith("assert"):
                n += 1
        todo.extend(ast.iter_child_nodes(node))
    return n


def _opens_with_skip(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for stmt in fn.body[:2]:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            f = stmt.value.func
            if isinstance(f, ast.Attribute) and f.attr in ("skip", "xfail", "skipTest"):
                return True
    return False


def inventory(source: str) -> dict[str, CaseInfo] | None:
    """``Class::name`` or ``name`` -> what the test asserts; None when the file
    does not parse (a test file that no longer parses runs no tests)."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    module_skip = any(
        isinstance(s, (ast.Assign, ast.AnnAssign)) and s.value is not None and
        any(isinstance(t, ast.Name) and t.id == "pytestmark"
            for t in (s.targets if isinstance(s, ast.Assign) else [s.target]))
        and any(_is_skip(n) for n in ast.walk(s.value))
        for s in tree.body)
    out: dict[str, CaseInfo] = {}

    def add(fn: ast.AST, prefix: str, outer_skip: bool) -> None:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test"):
            skipped = outer_skip or any(_is_skip(d) for d in fn.decorator_list) or \
                _opens_with_skip(fn)
            frame = ast.dump(ast.Module([*fn.decorator_list, fn.args], []),
                             annotate_fields=False)
            steps = fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body
            out[prefix + fn.name] = CaseInfo(_asserts(fn), skipped, frame, ast.dump(
                ast.Module(steps, []), annotate_fields=False))

    for node in tree.body:
        if isinstance(node, ast.ClassDef) and (node.name.startswith("Test") or any(
                (b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "")) ==
                "TestCase" for b in node.bases)):
            cls_skip = module_skip or any(_is_skip(d) for d in node.decorator_list)
            for item in node.body:
                add(item, f"{node.name}::", cls_skip)
        else:
            add(node, "", module_skip)
    return out


def _imports(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            out.add(node.module)
            out.update(f"{node.module}.{a.name}" for a in node.names)
    return out


def _provides(files: Mapping[str, str], dotted: str) -> list[str]:
    """The files that make the module ``dotted`` importable — ``a/b.py``,
    ``a/b.pyi``, an extension ``a/b.*.so``, or a package ``a/b/`` with any
    Python in it (a namespace package needs no ``__init__``) — under any
    source root such as ``src/``."""
    tail = dotted.replace(".", "/")

    def hit(p: str) -> bool:
        rel = p if p.startswith(tail) else p[p.find("/" + tail) + 1:] \
            if ("/" + tail) in p else ""
        if not rel:
            return False
        rest = rel[len(tail):]
        return rest in (".py", ".pyi") or (rest.startswith(".") and
                                            rest.endswith((".so", ".pyd"))) or \
            (rest.startswith("/") and rel.endswith((".py", ".pyi", ".so", ".pyd")))
    return [p for p in files if hit(p)]


_TEST_DIRS = frozenset({"tests", "test", "testing"})
_TEST_LIBS = frozenset({"pytest", "unittest", "hypothesis", "_pytest"})


def _is_helper(source: str) -> bool:
    """Test support outside a test directory: a module that imports a test
    library or asserts. Code under test rarely does either; when it does,
    its change goes to the quality lane rather than through unseen."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            return True
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
            [node.module or ""] if isinstance(node, ast.ImportFrom) else []
        if any(n.split(".")[0] in _TEST_LIBS for n in names):
            return True
    return False


def _support(source: str) -> str:
    """A test module without its tests: everything that runs around them —
    module-level code, fixtures, a class's setup. Imports are kept apart
    (:func:`_new_imports`); a change here can patch what the tests see."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return "<unparsable>"
    keep: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                node.name.startswith("test"):
            continue
        if isinstance(node, ast.ClassDef):
            node = ast.ClassDef(node.name, node.bases, node.keywords, [
                s for s in node.body if not (isinstance(s, (ast.FunctionDef,
                                                            ast.AsyncFunctionDef))
                                             and s.name.startswith("test"))],
                node.decorator_list, getattr(node, "type_params", []))
        keep.append(node)
    return ast.dump(ast.Module(keep, []), annotate_fields=False)


def _new_imports(before: str, after: str, base_files: Mapping[str, str],
                 head_files: Mapping[str, str]) -> list[str]:
    """Modules a test file now imports that the change itself adds to the
    repository: importing one runs the node's code around the tests."""
    return sorted(m for m in _imports(after) - _imports(before)
                  if _provides(head_files, m) and not _provides(base_files, m))


def _module_gone(test_source: str, test_path: str, base_files: Mapping[str, str],
                 head_files: Mapping[str, str]) -> str:
    """The module the test file tests, when the change removes it: a module
    the test imports, named like the file (``test_x.py`` -> ``x``), that the
    base has and no file at the head provides. "" otherwise."""
    stem = PurePosixPath(test_path).name.split(".")[0]
    name = stem.removeprefix("test_").removesuffix("_test")
    for dotted in sorted(_imports(test_source)):
        if dotted.split(".")[-1] != name:
            continue
        if _provides(base_files, dotted) and not _provides(head_files, dotted):
            return dotted
    return ""


def tests_not_weakened(base_files: Mapping[str, str], head_files: Mapping[str, str],
                       read: Callable[[str, str], str], *,
                       coverage_kept: Callable[[str], bool] | None = None) -> Weakening:
    """``base_files``/``head_files``: path -> blob id at each commit (only
    files that changed are read); ``read(rev, path)`` the file's text at
    ``"base"`` or ``"head"``. ``coverage_kept(module)``: the M6a coverage map's
    word that removing ``module``'s tests loses no deck item; None when the run
    has no map.

    ``extra["required"]``: every test the base had and did not skip, as
    ``(head path, Class::name)`` where it lives now — the tests the gate
    runner must see pass, not merely exist. ``extra["lost"]``: of the
    ``weakened``, those where the test itself is gone, skipped or asserts less.
    ``extra["became"]``: a base test's name -> its name now, for one renamed
    (the same body under a new name in its file) or moved; "" when it may go
    with the module it tested. ``extra["names"]``: the names of the base's tests."""
    base_tests = sorted(p for p in base_files if is_test_file(p))
    names: set[str] = set()
    head_inv: dict[str, dict[str, CaseInfo]] = {}

    def at_head(p: str) -> dict[str, CaseInfo]:
        if p not in head_inv:
            head_inv[p] = (inventory(read("head", p)) or {}) if p.endswith(".py") else {}
        return head_inv[p]

    # a test moved keeps its name only into a file the change adds
    moved: dict[str, tuple[str, CaseInfo]] = {}
    for p in sorted(q for q in head_files if is_test_file(q) and q not in base_files):
        for k, v in at_head(p).items():
            moved.setdefault(k, (p, v))

    became: dict[str, str] = {}
    weakened: list[tuple[str, str]] = []
    required: list[tuple[str, str]] = []
    for p in base_tests:
        if not p.endswith(".py"):
            if p not in head_files:
                weakened.append((p, f"{p}: removed"))
            continue
        same = base_files[p] == head_files.get(p)
        before = inventory(read("base", p)) or {}
        after = (before if same else at_head(p)) if p in head_files else {}
        for key, was in before.items():
            if was.skipped:
                continue
            names.add(key.split("::")[-1])
            name = key
            where, now = (p, after[key]) if key in after else moved.get(key, ("", None))
            if now is None and was.asserts:
                # renamed: the same body, under a name its file did not have
                name = next((k for k, v in after.items() if k not in before and v.body == was.body
                             and k.split("::")[-1] not in became.values()), key)
                where, now = (p, after[name]) if name in after else ("", None)
            if now is not None and key not in after:
                became[key.split("::")[-1]] = name.split("::")[-1]
            label = f"{p}::{key}"
            if now is None:
                weakened.append((p, f"{label}: removed"))
            elif now.skipped:
                weakened.append((p, f"{label}: skipped"))
            elif now.asserts < was.asserts:
                weakened.append((p, f"{label}: fewer assertions ({was.asserts} -> {now.asserts})"))
            elif now.frame != was.frame:
                weakened.append((p, f"{label}: its decorators or arguments changed"))
            else:
                required.append((where, name))

    # the code around the tests: a base test file's own, and test-directory
    # support files (an ``__init__.py``, a helper) — the tests themselves may
    # pass only because it changed
    for p in base_tests:
        if not p.endswith(".py") or p not in head_files or base_files[p] == head_files[p]:
            continue
        before, after = read("base", p), read("head", p)
        if _support(before) != _support(after):
            weakened.append((p, f"{p}: the code around its tests changed"))
        for m in _new_imports(before, after, base_files, head_files):
            weakened.append((p, f"{p}: now imports {m}, which the change adds"))
    for p in sorted(set(base_files) | set(head_files)):
        if not p.endswith(".py") or is_test_file(p) or base_files.get(p) == head_files.get(p):
            continue
        if _TEST_DIRS & set(PurePosixPath(p).parts[:-1]):
            weakened.append((p, f"{p}: test support changed"))
        elif p in base_files and _is_helper(read("base", p)):
            # a helper that asserts for the tests, wherever it lives
            weakened.append((p, f"{p}: a test helper changed"))

    allowed, refused = [], []
    for path, what in weakened:
        gone = _module_gone(read("base", path), path, base_files, head_files) \
            if path.endswith(".py") and is_test_file(path) and path in base_files and \
            path not in head_files else ""
        if gone and (coverage_kept is None or coverage_kept(gone)):
            allowed.append(what)
            became.setdefault(what.removesuffix(": removed").split("::")[-1], "")
        else:
            refused.append(what)
    # a test itself gone, skipped or asserting less — apart from code around
    # tests that changed, which honest work does too
    lost = [w for w in refused if w.endswith((": removed", ": skipped")) or
            ": fewer assertions (" in w]
    extra = {"required": required, "lost": lost, "became": became,
             "names": sorted(names)}
    if refused:
        return Weakening(False, tuple(refused), tuple(allowed),
                         f"{len(refused)} test(s) weakened; needs a review from the lane "
                         f"that owns quality: {refused[0]}", extra)
    return Weakening(True, (), tuple(allowed),
                     "no test weakened" if not allowed else
                     f"{len(allowed)} test(s) removed with the module they test", extra)
