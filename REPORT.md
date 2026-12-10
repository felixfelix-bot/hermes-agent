# Tool-call error classification — result

**Scope:** streaming chat completions only (`chat_completion_helpers._assemble_tool_calls` is the
single tagging site). Non-streaming chat completions, Anthropic, Bedrock and Codex never tag, so
`malformed_tool_call_args()` is a permanent no-op on those wires.

## What changed
`agent/message_sanitization.py` gains `tool_args_defect()`, which distinguishes an
**incomplete** payload (text stops mid-value/mid-string) from a **malformed** one (one complete
JSON value followed by more bytes — concurrent calls concatenated into a single accumulator slot).

`agent/chat_completion_helpers.py::_assemble_tool_calls` keeps its repair behaviour unchanged but
tags each unrepairable call with that defect and no longer rewrites `finish_reason` to `length`
for the malformed class. `_finish_chat_stream` substitutes `length` (or returns the mid-stream-drop
stub when there is no `finish_reason`) only for genuinely incomplete arguments, so for the
malformed class the provider's own `finish_reason` survives — and a dropped stream with no
`finish_reason` falls through to `stop` instead of the stub, so framing never reaches
`recover_from_truncation` / `_retry_truncated_tool_call`.

`agent/turn_recovery.py` adds `malformed_tool_call_args()`; `validate_response_shape` rejects such
a response as `Malformed tool-call arguments (invalid JSON)` and `describe_invalid_response` names
that cause instead of returning the generic "fast response — likely rate limited" hint. A response
whose upstream `finish_reason` is `length` (truncation) or `content_filter` (deterministic refusal)
is left to that path.

## The guarantee, stated exactly
The pre-existing repairer runs **before** the classifier, so the enforced invariant is: **a slot
holding two complete JSON values is never repaired into its first value** — verified over the
12×12×9 value-pair × separator cross-product (1296 payloads) and a 20k randomized sweep; zero
repaired cases. Such a payload is unrepairable, fails validation, executes nothing.

A payload whose only trailing bytes are closers/separators (`{"cmd":"echo A"}}`, `{"a":1},]`,
`{"cmd":"echo A"}]`) **is** still repaired to its first value. That is pre-existing `main`
behaviour, unchanged here, and the docs say so. Repair semantics were not broadened.

## Recovery semantics
- Malformed framing (any `finish_reason`, including **none**) → existing **invalid-response**
  recovery: bounded retries with jittered backoff, eager fallback to another provider when
  configured, terminal `invalid_response` copy at exhaustion, non-rate-limit hint. No output-cap
  boost, because a bigger cap cannot fix framing. `truncated_tool_call_retries` is never touched:
  `recover_from_truncation` / `_retry_truncated_tool_call` is only reachable via
  `finish_reason == "length"`, which the malformed class never carries.
- `finish_reason == "content_filter"` → refusal handling (one fallback try, else return the
  refusal) keeps priority over the malformed rejection; the classifier skips that reason.
- Incomplete arguments under a cap → **unchanged** truncation retry ladder (up to 4, boosted cap).
- Incomplete arguments with no `finish_reason` → unchanged mid-stream-drop stub path.
- Execution stays fail-closed in all four.

## Tests (`tests/agent/test_tool_call_error_classification.py`, RED before the fix)
21 passing. New this round, each verified failing pre-fix on behaviour:
- `test_malformed_args_without_finish_reason_take_the_invalid_response_budget` and
  `..._consume_no_truncation_budget` — pin that the malformed/no-finish_reason response carries a
  non-`length` reason, is not a partial-stream stub, and never dispatches into
  `recover_from_truncation`.
- `test_content_filter_refusal_with_malformed_args_is_not_retried` — classifier skips refusals.
- `test_two_complete_values_are_never_repaired_into_an_executable_call` (×11 tails) — the exact
  guaranteed class, asserted through the real assembler and validation.
- `test_closers_only_tail_is_repaired_to_the_first_value_by_design` — pins the boundary the docs
  now state.
- `test_genuine_mid_stream_drop_still_gets_the_stub` — anti-regression guard on the drop path.

Sentinel coverage: the added strings describe the defect class only; the test asserts a sentinel
never reaches `agent.turn_recovery` logger records. Raw arguments are **not** claimed absent from
all diagnostics — `agent.message_sanitization`'s pre-existing "Unrepairable tool_call arguments
… (was: …)" warning still logs a bounded excerpt and is out of scope here.

## Limitations / not verified
- The five `TestAnthropicStreamCallbacks` failures in `tests/agent/test_streaming.py` are
  pre-existing: `import anthropic` raises `ModuleNotFoundError` in this worktree's venv, and the
  same 5 ids fail on a pristine `git archive main` tree. Not caused by, and not masked by, this
  patch.
- No live provider reproduction, no restarts, no config/cap changes — the original wire stream was
  never captured, so the fix is a classification correction, not a claim about where the
  concatenation originated.
- Full ~39k suite and cross-family cold review are left to the parent.
