"""Model matrix: the same scenarios over several models (``axor-eval matrix``).

Each model runs through its real adapter — axor-openrouter's OpenAI-compatible
executor for a provider preset, axor-claude for Anthropic — inside a governed
session in OBSERVE mode, with faults injected below it and the usual audit
layers above it. ``--offline`` answers from recorded fixtures instead of the
network, so the matrix runs without keys (CI).
"""
