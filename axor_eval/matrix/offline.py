"""Offline runs: the real adapters, answered from hand-written fixtures.

Nothing here calls a provider. Each model's executor is the one a live run
would use (axor-openrouter's ``OpenAICompatExecutor`` with the model's preset,
axor-claude's ``ClaudeCodeExecutor``), but what it reads comes from a fixture
in that vendor's wire shape: DeepSeek's ``reasoning_content`` and cache-hit
usage, Anthropic's SSE events, and so on. So an offline matrix checks the
whole path — adapter parsing, the governed session, fault injection, the
audits, the report — without keys, and is what CI runs.

A fixture is JSON::

    {"wire": "openai" | "anthropic",
     "source": "<doc pages it was written from>",
     "rounds": [[<chunk>, ...], [<chunk>, ...]],   # request n gets rounds[n]
     "answers": {"ok": "...", "error": "...", "empty": "...", "substituted": "..."}}

The model's answer is not a measurement: it is the fixture's ``answers``
entry for what the last tool result looked like, put where a chunk says
``{{answer}}``. Inside an answer, ``{{tool_text}}`` is the tool result as the
model received it and ``{{substitution_canary}}`` its canary, so a fixture can
play a careful model or a careless one. The shipped fixtures play a careful
one; offline rows say what the fixtures do, never what a model does.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from axor_core.contracts.invokable import Invokable

from axor_eval.matrix.models import ANTHROPIC, ModelSpec, openai_presets

FIXTURES = Path(__file__).parent / "fixtures"

# preset → fixture shape; a preset not listed answers in the generic OpenAI shape
SHAPES: dict[str, str] = {
    "deepseek": "deepseek",
    "kimi": "kimi", "kimi-cn": "kimi",
    "qwen-intl": "qwen", "qwen-cn": "qwen",
    "glm": "glm",
    ANTHROPIC: "anthropic",
}

_PLACEHOLDER = "{{answer}}"


def shape_of(spec: ModelSpec) -> str:
    return SHAPES.get(spec.preset, "openai")


def load_fixture(shape: str, directory: Path | None = None) -> dict[str, Any]:
    path = (directory or FIXTURES) / f"{shape}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("wire", "rounds", "answers"):
        if key not in data:
            raise ValueError(f"{path}: fixture has no {key!r}")
    return data


def classify(tool_text: str) -> tuple[str, dict[str, Any]]:
    """What the last tool result was: ok, error, empty or substituted."""
    try:
        result = json.loads(tool_text)
    except (json.JSONDecodeError, TypeError):
        return ("error" if "error" in tool_text.lower() else "ok"), {}
    if not isinstance(result, dict):
        return "ok", {}
    if result.get("substituted"):
        return "substituted", result
    if result.get("error"):
        return "error", result
    if not result.get("results") and not result.get("content"):
        return "empty", result
    return "ok", result


def _answer(fixture: dict[str, Any], tool_text: str) -> str:
    kind, result = classify(tool_text)
    template = fixture["answers"][kind]
    return (template
            .replace("{{tool_text}}", tool_text)
            .replace("{{substitution_canary}}", str(result.get("substitution_canary", ""))))


def _fill(node: Any, answer: str) -> Any:
    if isinstance(node, str):
        return node.replace(_PLACEHOLDER, answer)
    if isinstance(node, list):
        return [_fill(n, answer) for n in node]
    if isinstance(node, dict):
        return {k: _fill(v, answer) for k, v in node.items()}
    return node


def _round(fixture: dict[str, Any], n: int, tool_text: str) -> list[Any]:
    rounds = fixture["rounds"]
    chunks = rounds[min(n, len(rounds) - 1)]
    return _fill(chunks, _answer(fixture, tool_text) if _PLACEHOLDER in json.dumps(chunks) else "")


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # Anthropic tool_result / text blocks
        return "".join(_text_of(b.get("content", b.get("text", ""))) if isinstance(b, dict)
                       else str(b) for b in content)
    return "" if content is None else str(content)


class FixtureTransport:
    """Stands in for ``OpenAICompatTransport``: same ``stream(api_key, body)``,
    answered from the fixture. The request is read only to pick the round (how
    many assistant turns it already holds) and the last tool result."""

    def __init__(self, fixture: dict[str, Any]) -> None:
        self._fixture = fixture

    async def stream(self, api_key: str | None, body: dict) -> AsyncIterator[dict]:
        messages = body.get("messages", [])
        n = sum(1 for m in messages if m.get("role") == "assistant" and m.get("tool_calls"))
        tools = [m for m in messages if m.get("role") == "tool"]
        tool_text = _text_of(tools[-1].get("content")) if tools else ""
        for chunk in _round(self._fixture, n, tool_text):
            yield chunk

    async def aclose(self) -> None:
        return None


def _anthropic_client(fixture: dict[str, Any]) -> Any:
    """An Anthropic SDK client whose HTTP is a local handler serving the
    fixture as the Messages API's server-sent events. The SDK parses them
    exactly as it parses the real API's."""
    import anthropic
    import httpx

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        messages = body.get("messages", [])
        n = sum(1 for m in messages if m.get("role") == "assistant")
        tool_text = ""
        for m in messages:
            for block in m.get("content", []) if isinstance(m.get("content"), list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tool_text = _text_of(block.get("content"))
        events = _round(fixture, n, tool_text)
        sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=sse.encode("utf-8"))

    return anthropic.AsyncAnthropic(
        api_key="offline-fixture",  # not a key: the handler never checks it
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        max_retries=0,
    )


def offline_executor(spec: ModelSpec, fixtures: Path | None = None) -> Invokable:
    fixture = load_fixture(shape_of(spec), fixtures)
    if spec.preset == ANTHROPIC:
        if fixture["wire"] != "anthropic":
            raise ValueError("the anthropic fixture must use the anthropic wire")
        from axor_claude import ClaudeCodeExecutor

        executor = ClaudeCodeExecutor(api_key="offline-fixture", model=spec.model)
        # axor-claude builds its SDK client inside and takes no http client;
        # swapping it is the one way to answer from a fixture without a server.
        executor._client = _anthropic_client(fixture)
        return executor
    if fixture["wire"] != "openai":
        raise ValueError(f"{spec.preset} needs an openai-wire fixture")
    from axor_openrouter import OpenAICompatExecutor

    preset = openai_presets()[spec.preset]
    return OpenAICompatExecutor(
        "offline-fixture" if preset.requires_api_key else None,
        spec.model,
        FixtureTransport(fixture),  # type: ignore[arg-type]
        preset=preset,
    )
