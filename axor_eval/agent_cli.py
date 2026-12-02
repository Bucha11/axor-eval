"""The command line for an agent CLI named by its bare name (``claude``,
``codex``).

On Windows npm installs them as ``claude.cmd`` / ``codex.cmd``. CreateProcess
finds only an ``.exe`` by a bare name, and a ``.cmd`` runs through cmd.exe,
which reads a prompt's quotes, ``&``, ``|`` and ``%`` as its own. There the
name is looked up with the extensions PATH lookup tries, and npm's shim is run
as the node script it wraps. Elsewhere the command line is as given.

The rule axor-wrap 0.5 follows for the agents its jobs start
(``axor_wrap.windows.cli_argv``), here too so it holds with axor-wrap 0.4.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

IS_WINDOWS = os.name == "nt"

# npm's .cmd shim ends in: "%_prog%"  "%dp0%\node_modules\…\cli.js" %*
_NPM_TARGET = re.compile(r'"%dp0%\\([^"%]+)"\s*%\*', re.IGNORECASE)


def resolve(argv: list[str]) -> list[str]:
    """``argv`` with its program as Windows can start it without cmd.exe."""
    if not IS_WINDOWS or not argv:
        return argv
    found = shutil.which(argv[0])
    if found is None:
        return argv          # not installed: said as such by the caller
    if found.lower().endswith((".cmd", ".bat")):
        try:
            match = _NPM_TARGET.search(Path(found).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            match = None
        target = Path(found).parent / match.group(1).replace("\\", "/") if match else None
        if target is not None and target.is_file():
            if target.suffix.lower() == ".exe":
                return [str(target), *argv[1:]]
            local = Path(found).with_name("node.exe")
            node = str(local) if local.is_file() else shutil.which("node")
            if node:
                return [node, str(target), *argv[1:]]
    return [found, *argv[1:]]
