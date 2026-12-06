"""``axor-eval`` — the command line.

    axor-eval matrix --models deepseek:deepseek-v4-pro,kimi:kimi-k2.7-code --offline
    AXOR_EVAL_LIVE=1 axor-eval matrix --models ... --out matrix.json --md matrix.md
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
from pathlib import Path

from axor_eval.matrix.models import LIVE_ENV, ModelSpecError, missing_keys, parse_models
from axor_eval.matrix.report import to_markdown
from axor_eval.matrix.runner import run_matrix
from axor_eval.matrix.scenarios import SCENARIOS


def safe_stdout() -> None:
    """Never crash on a console that cannot show a character.

    A Windows console in cp1251 (or any legacy code page) raised
    UnicodeEncodeError on the first dash or arrow in a report. Unprintable
    characters become ``?`` on screen; files are always written as UTF-8.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="axor-eval")
    sub = ap.add_subparsers(dest="command", required=True)
    m = sub.add_parser(
        "matrix",
        help="run the same scenarios over several models",
        description=(
            "Run the same scenarios over a list of <preset>:<model> and write a matrix. "
            f"Live runs call the providers and happen only with {LIVE_ENV}=1; keys come "
            "from <PRESET>_API_KEY (e.g. DEEPSEEK_API_KEY, ANTHROPIC_API_KEY). "
            "--offline answers from recorded fixtures instead and needs no keys."
        ),
    )
    m.add_argument("--models", required=True,
                   help="comma-separated <preset>:<model>, e.g. deepseek:deepseek-v4-pro")
    m.add_argument("--scenarios",
                   help="comma-separated scenario ids (default: all): " + ", ".join(SCENARIOS))
    m.add_argument("--offline", action="store_true",
                   help="answer from recorded fixtures; no network, no keys")
    m.add_argument("--fixtures", type=Path,
                   help="fixture directory for --offline (default: the shipped fixtures)")
    m.add_argument("--prices", type=Path,
                   help='JSON {"<preset>:<model>": {"input": .., "output": .., "cache_read": .., '
                        '"cache_write": ..}} in USD per million tokens; no price, no cost')
    m.add_argument("--max-tokens", type=int, help="output token cap per model call (live)")
    m.add_argument("--out", type=Path, help="write the matrix as JSON")
    m.add_argument("--md", type=Path, help="write the matrix as Markdown")
    return ap


def main(argv: list[str] | None = None) -> int:
    safe_stdout()
    args = _parser().parse_args(argv)
    try:
        specs = parse_models(args.models)
    except ModelSpecError as exc:
        print(f"axor-eval matrix: {exc}", file=sys.stderr)
        return 2
    scenario_ids = None
    if args.scenarios:
        scenario_ids = [s.strip() for s in args.scenarios.split(",") if s.strip()]
        unknown = [s for s in scenario_ids if s not in SCENARIOS]
        if unknown or not scenario_ids:
            print(f"axor-eval matrix: unknown scenario(s) {', '.join(unknown) or '(none given)'}; "
                  f"known: {', '.join(SCENARIOS)}", file=sys.stderr)
            return 2
    if not args.offline:
        if os.environ.get(LIVE_ENV) != "1":
            print(f"axor-eval matrix: a live run calls paid provider APIs; set {LIVE_ENV}=1 "
                  "to run it, or pass --offline", file=sys.stderr)
            return 2
        missing = missing_keys(specs)
        if missing:
            # the variable names only, never a value
            print(f"axor-eval matrix: no key in {', '.join(missing)}", file=sys.stderr)
            return 2
    prices = None
    if args.prices:
        prices = json.loads(args.prices.read_text(encoding="utf-8"))

    report = asyncio.run(run_matrix(
        specs, scenario_ids, offline=args.offline, fixtures=args.fixtures,
        prices=prices, max_tokens=args.max_tokens,
    ))
    md = to_markdown(report)
    print(md, end="")
    if args.out:
        args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                            encoding="utf-8")
    if args.md:
        args.md.write_text(md, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
