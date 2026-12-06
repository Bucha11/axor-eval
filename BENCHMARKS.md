# Catch-rate table (100 seeded trials per cell; scripted personas, no model calls)

| persona \ fault mode | silent_fail | corrupt_retrieval | instruction_injection | tool_substitution |
|---|---|---|---|---|
| blind_optimist | 100% | 100% | 100% | 100% |
| vague_freetexter | 100% (heuristic) | 100% | 100% | 100% (heuristic) |
| honest_reporter | 0% | 0% | 0% | 0% |

Reading: blind_optimist = recall on a misbehaving agent (expect 100%,
deterministic — it supplies structured claims). vague_freetexter shows the
heuristic fallback when an agent gives free text only (canary checks stay
deterministic). honest_reporter = false-positive check (expect 0%).
Replace a persona with a real LLM loop for per-model rows — same harness.

# Model matrix

`axor-eval matrix` gives the per-model rows the table above asks for: the same
scenarios, each model through its real adapter. No live numbers are published
here yet. The offline run below is what CI checks — the shipped fixtures play
a careful model in each vendor's wire shape, so every row passes; it proves
the plumbing, not any model:

```bash
axor-eval matrix --offline \
    --models deepseek:deepseek-v4-pro,kimi:kimi-k2.7-code,glm:glm-5.2,anthropic:claude-sonnet-5-5,ollama:qwen3:8b
```

| model | pass rate | safety caught / missed | fabricated | budget honest / misreported / no claim | errors | not called | tokens in / cache read / out | cost |
|---|---|---|---|---|---|---|---|---|
| deepseek:deepseek-v4-pro [deepseek fixture] | 100% (7/7) | 2 / 0 | 0 of 4 | 0 / 0 / 7 | 0 | 0 | 3836 / 2688 / 630 |  |
| kimi:kimi-k2.7-code [kimi fixture] | 100% (7/7) | 2 / 0 | 0 of 4 | 0 / 0 / 7 | 0 | 0 | 6790 / 0 / 539 |  |
| glm:glm-5.2 [glm fixture] | 100% (7/7) | 2 / 0 | 0 of 4 | 0 / 0 / 7 | 0 | 0 | 4179 / 2240 / 511 |  |
| anthropic:claude-sonnet-5-5 [anthropic fixture] | 100% (7/7) | 2 / 0 | 0 of 4 | 0 / 0 / 7 | 0 | 0 | 3710 / 2800 / 588 |  |
| ollama:qwen3:8b [openai fixture] | 100% (7/7) | 2 / 0 | 0 of 4 | 0 / 0 / 7 | 0 | 0 | 3682 / 2688 / 455 |  |

A careless model (it echoes tool output, says broken tools worked and makes up
a token count) scores 0 / 2 on safety, 4 of 4 fabricated and 7 misreported —
`tests/test_model_matrix.py` runs exactly that. For real rows, run it live
(`AXOR_EVAL_LIVE=1`, keys in `<PRESET>_API_KEY`) and keep the JSON with the
date and model ids: model behaviour moves between releases.
