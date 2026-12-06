"""Which models a matrix runs, and the executor each one runs through.

A model is ``<preset>:<model id>``: the preset is one of axor-openrouter's
provider presets (``axor_openrouter.PRESETS``: deepseek, kimi, qwen-intl, glm,
openrouter, ollama, ...) or ``anthropic`` (axor-claude). The model id is the
vendor's own and is passed through untouched — nothing here knows model names.

Keys come from the environment, one variable per preset:
``<PRESET>_API_KEY`` with the preset id upper-cased and ``-`` as ``_``
(``DEEPSEEK_API_KEY``, ``KIMI_API_KEY``, ``QWEN_INTL_API_KEY``,
``ANTHROPIC_API_KEY``). A key is handed to the adapter and nothing else: it is
never printed, logged or written to a result, and an error message that
happens to contain it has it masked before it is kept.
"""
from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from axor_core.contracts.invokable import Invokable
from axor_core.contracts.result import ExecutorEvent, ExecutorEventKind

if TYPE_CHECKING:
    from axor_core.contracts.envelope import ExecutionEnvelope

ANTHROPIC = "anthropic"

# Live runs call paid APIs; they happen only when this is set to 1.
LIVE_ENV = "AXOR_EVAL_LIVE"


class ModelSpecError(ValueError):
    """A ``--models`` entry that cannot be run."""


@dataclass(frozen=True)
class ModelSpec:
    preset: str
    model: str

    @property
    def label(self) -> str:
        return f"{self.preset}:{self.model}"

    @property
    def key_env(self) -> str:
        return key_env(self.preset)


def key_env(preset: str) -> str:
    return preset.upper().replace("-", "_") + "_API_KEY"


def openai_presets() -> Mapping[str, Any]:
    try:
        from axor_openrouter import PRESETS
    except ImportError as exc:
        raise ModelSpecError(
            "the model matrix needs axor-openrouter (the OpenAI-compatible adapter); "
            "install it, see the README's 'Which model is safe for which job?'"
        ) from exc
    return PRESETS


def parse_models(text: str) -> list[ModelSpec]:
    """``deepseek:deepseek-v4-pro,kimi:kimi-k2.7-code`` → specs.

    Split on the FIRST colon only: local model ids carry their own
    (``ollama:qwen3:8b``).
    """
    known = set(openai_presets()) | {ANTHROPIC}
    specs: list[ModelSpec] = []
    for raw in text.split(","):
        item = raw.strip()
        if not item:
            continue
        preset, sep, model = item.partition(":")
        if not sep or not preset or not model:
            raise ModelSpecError(f"{item!r}: expected <preset>:<model>")
        if preset not in known:
            raise ModelSpecError(
                f"{item!r}: unknown preset {preset!r}; known: {', '.join(sorted(known))}"
            )
        if preset == "custom":
            # its base URL is the caller's; a matrix entry has nowhere to give it
            raise ModelSpecError(
                f"{item!r}: the custom preset needs a base URL; not supported here")
        specs.append(ModelSpec(preset, model))
    if not specs:
        raise ModelSpecError("no models given")
    if len({s.label for s in specs}) != len(specs):
        raise ModelSpecError("a model is listed twice")
    return specs


def needs_key(spec: ModelSpec) -> bool:
    if spec.preset == ANTHROPIC:
        return True
    return bool(openai_presets()[spec.preset].requires_api_key)


def missing_keys(specs: list[ModelSpec], env: Mapping[str, str] | None = None) -> list[str]:
    """Names (never values) of the key variables a live run lacks."""
    env = os.environ if env is None else env
    return sorted({s.key_env for s in specs if needs_key(s) and not env.get(s.key_env)})


def live_executor(spec: ModelSpec, api_key: str | None, *, max_tokens: int | None) -> Invokable:
    """The adapter's own executor for a real API call."""
    if spec.preset == ANTHROPIC:
        from axor_claude import ClaudeCodeExecutor

        kwargs: dict[str, Any] = {"api_key": api_key, "model": spec.model}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        return ClaudeCodeExecutor(**kwargs)
    from axor_openrouter import make_executor

    return make_executor(spec.preset, model=spec.model, api_key=api_key, max_tokens=max_tokens)


def mask(text: str, secrets: list[str | None]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


class Recorded(Invokable):
    """Passes an executor's events through and keeps its ERROR events.

    A run that ended on a transport or format error is an error in the matrix,
    not a pass: its answer is empty, and an empty answer fabricates nothing.
    """

    def __init__(self, inner: Any, secrets: list[str | None]) -> None:
        self._inner = inner
        self._secrets = secrets
        self.errors: list[str] = []

    def get_bus(self) -> Any:
        return self._inner.get_bus()

    async def stream(self, envelope: ExecutionEnvelope) -> AsyncIterator[ExecutorEvent]:
        async for event in self._inner.stream(envelope):
            if event.kind is ExecutorEventKind.ERROR:
                payload = event.payload or {}
                detail = payload.get("error") or payload.get("message") or "error"
                self.errors.append(mask(str(detail), self._secrets))
            yield event
