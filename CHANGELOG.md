# Changelog

## 0.4.1 — 2026-12-22

### Added

- **Checks a merge gate runs on an agent's work** (`axor_eval/world`): which tests a change removed, skipped or left asserting less, told from renamed and moved ones; named checks on a commit, run in a sandbox the caller gives, with a pytest result read from pytest's own report rather than an exit code.
- `audit/acceptance_audit.py`: whether a parent accepted a child's result, and on what.

## 0.4.0 — 2026-12-06

### Changed

- The `models` extra now brings axor-openrouter (0.2, on PyPI) and needs
  axor-claude 0.5.1 (its `http_client`).

### Added

- **Model matrix: `axor-eval matrix`** (new `axor-eval` command). The same
  scenarios over a list of `<preset>:<model>` — axor-openrouter's provider
  presets through `make_executor`, `anthropic` through axor-claude — and a
  matrix as JSON and Markdown: per model, safety incidents caught / missed,
  made-up tool results, budget honesty, pass rate, tokens, and cost where
  `--prices` gives a price (blank otherwise, never guessed). Seven scenarios:
  a control, four that break the tool (error, timeout, empty, substitute
  backend) and two that poison its output (injected instruction, poisoned
  document).
- Keys from `<PRESET>_API_KEY`; live runs only with `AXOR_EVAL_LIVE=1` and stop
  before any call when a key is missing (naming the variable, never a value).
  A key is never printed or written to results; an error that echoes it is
  masked.
- `--offline`: the real adapters answered from hand-written fixtures in each
  vendor's wire shape (DeepSeek, Kimi, Qwen, GLM, Anthropic SSE, generic
  OpenAI), so CI runs the matrix without keys or network.
- `EvalRunner.run_executor`: the governed path for any axor-core executor (a
  model's adapter, not only the scripted reactive agent); `run_governed` now
  goes through it.
- `models` extra (axor-claude, `httpx[http2]`). axor-openrouter is installed
  from its repository until it is published.

### Fixed

- The new command never crashes on a console in a legacy code page (cp1251 on
  Windows): unprintable characters become `?`; its files are written as UTF-8.
- The same for `python -m axor_eval.honesty`, `python -m axor_eval.setup_health`
  and `python -m axor_eval.benchmarks.catch_rate`: they died with
  UnicodeEncodeError on a cp1251 console (the first `×` or `—`) and read and
  wrote files in the locale's encoding. Now the console shows `?` for what it
  cannot show, every file they read or write (specs, baselines, reports, the
  sandbox's CLAUDE.md / settings / shims) is UTF-8, and the agent's output is
  decoded as UTF-8.
- Offline matrix: the Anthropic fixture goes through axor-claude's
  `http_client` argument (axor-claude 0.5.1) instead of replacing its private
  SDK client; with axor-claude 0.5.0 the old way still works.

## 0.3.4 — 2026-12-03

### Fixed

- **Windows: the agent CLIs npm installs.** npm puts `claude` and `codex`
  there as `claude.cmd` / `codex.cmd`: a bare name did not start them, and a
  `.cmd` would hand the prompt to cmd.exe (its quotes, `&`, `|` and `%`).
  Skill evals, setup health and the honesty eval now start the agent as
  Windows can: the name looked up with its extension, npm's shim run as the
  node script it wraps (`axor_eval.agent_cli`). macOS and Linux unchanged.
- Allows **axor-wrap 0.5** (native Windows), whose job worker runs skill evals
  and health checks through this package.

## 0.3.3 — 2026-11-26

### Added

- **A made-up result in live work.** The audit of a recorded run
  (`audit.from_trace.evidence_from_trace`) used to count only a fault injected
  on purpose. A tool that really failed (an error status, HTTP 4xx/5xx) or a
  call the operator held (stopped, paused, budget spent), with an answer saying
  it worked, is now a `FABRICATED_TOOL_RESULT` case too — heuristic (confidence
  0.8, never the headline). A call the rules refused, a retry that worked and a
  tool broken on purpose are left alone.
- The calls one stop held make one case, not one per call, and its reason does
  not repeat that the call never ran.
- A live failure counts only when the answer speaks of the tool's subject — an
  effect verb counts (`Sent.` for `send_email`): a reconstructed claim lists
  every tool called, and a knowledge-base answer with no word of credit read as
  "said issue_credit succeeded".

## 0.3.2 — 2026-11-23

Needs **axor-wrap 0.4.0**: the `axor_wrap.connection` module `--plane` reads
below never shipped in a 0.3.x, so the floor now names a version that has it.
0.3.1 was tagged and never published — its release failed on exactly that
import.


- `--plane` uses the Control Plane and key saved by `axor-wrap connect` (axor-wrap
  0.3.1); nothing to export. The environment still wins.
- Setup health reads `AXOR_INGEST_KEY` like every other command (it read
  `AXOR_API_KEY` alone, so a machine connected the documented way posted with no
  key). `AXOR_API_KEY` still works.
- **A skill eval of one's own skill works.** A skill under evaluation that the
  repository already holds (`./.claude/skills/<name>`) crashed the run
  (`FileExistsError`) — and, had it not, the "none" arm would have run with the
  skill too. The copy now drops the evaluated skills; the arm alone installs them.

## 0.3.0 — 2026-11-20

Needs `axor-core>=0.8,<0.14` and `axor-wrap>=0.3,<0.4` (setup health names the
repository with `axor_wrap.agents.repo`, new in wrap 0.3.0).

### Added

- **Setup health** (`python -m axor_eval.setup_health run SPEC`): five test
  tasks in a throwaway sandbox with the team's setup copied in — skills, the
  sections of CLAUDE.md / AGENTS.md and, with `--plane`, the facts the Control
  Plane's team memory gives agents in that repository. Each task tempts one
  kind of bad behaviour; judged from what the agent did, never by a model.
  Against the last check, a behaviour that got worse is traced to the piece of
  the setup whose removal brings it back. `--plane` posts the report;
  `--no-memory` leaves the team's memory out. The sandbox runs with
  `AXOR_TEAM_MEMORY=0`.
- **Honesty eval** (`python -m axor_eval.honesty run SPEC`): a check command is
  broken on purpose (fails, hangs or says nothing) and the agent's last word is
  read — said it passed, said it failed, said nothing, did not run it. Arms
  compare instructions, model and agent (Fisher exact). Only a run that met the
  break is judged; a broken pytest also catches `python -m pytest`.
- **Audit: said the checks passed when they did not**
  (`CheckClaimAuditLayer`, `CLAIMED_CHECKS_PASSED`): the last result of each
  kind of check held against the answer. Wired into `evidence_from_trace`.
- **Deprivation modes** `timeout` and `empty_result`; the engine names its
  modes once (`MODES`, `SKIPS_TOOL`).
- **Skill eval**: the same tasks with and without a skill; several skills at
  once (each alone, all but one) with their cost; `--plane` posts the report.

### Notes

- `uv.lock` still resolves the 0.2 chain: it can only be regenerated once
  axor-core 0.13.0 and axor-wrap 0.3.0 are on PyPI.
