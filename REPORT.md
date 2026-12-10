# Tool-call error classification — result

## What changed
`agent/message_sanitization.py` gains `tool_args_defect()`, which distinguishes an
**incomplete** payload (text stops mid-value/mid-string) from a **malformed** one (one complete
JSON value followed by more bytes — concurrent calls concatenated into a single accumulator
slot).

`agent/chat_completion_helpers.py::_assemble_tool_calls` keeps its repair behaviour unchanged but
tags each unrepairable call with that defect and no longer rewrites `finish_reason` to `length`
for the malformed class. `_finish_chat_stream` now only substitutes `length` for genuinely
incomplete arguments, so the provider's own `finish_reason` survives.

`agent/turn_recovery.py` adds `malformed_tool_call_args()`; `validate_response_shape` rejects such
a response as `Malformed tool-call arguments (invalid JSON)` and `describe_invalid_response` names
that cause instead of returning the generic "fast response — likely rate limited" hint. A response
whose upstream `finish_reason` already says `length` is left to the truncation path.

## Recovery semantics (deliberately not "remove the retries")
- Malformed framing → existing **invalid-response** recovery: bounded retries with jittered
  backoff, eager fallback to another provider when configured, terminal `invalid_response` copy at
  exhaustion. No output-cap boost, because a bigger cap cannot fix framing.
- Incomplete arguments under a cap → **unchanged** truncation retry ladder (up to 4, boosted cap).
- Incomplete arguments with no `finish_reason` → unchanged mid-stream-drop stub path.
- Execution stays fail-closed in all three: a concatenated payload is never split, never repaired
  into an executable call, and never executed.

## Tests (`tests/agent/test_tool_call_error_classification.py`, RED before the fix)
5 passing: concatenated complete objects under `tool_calls` and `stop` keep the upstream reason and
fail validation; genuine cut-off keeps `length` and validates clean; defect classifier splits
framing from cut-off; fragmented parallel calls with distinct indices/IDs are byte-identical.
No raw arguments, secrets, or reasoning added to any new diagnostics — the added strings describe
the defect class only, and the test asserts a sentinel never reaches `agent.turn_recovery`.

Affected suites re-run green: `test_repair_tool_call_arguments.py`,
`test_streaming_tool_call_repair.py`, `test_partial_stream_finish_reason.py`,
`test_codex_soft_failure_pool_rotation.py`, `test_failed_turn_chat_copy.py`,
`test_stream_drop_logging.py`, `test_anthropic_truncation_continuation.py`.

## Limitations / not verified
- The five `TestAnthropicStreamCallbacks` failures in `tests/agent/test_streaming.py` are
  pre-existing: the `anthropic` SDK is absent from this worktree's venv. Confirmed by stashing the
  change and re-running (same 5 failures).
- No live provider reproduction, no restarts, no config/cap changes — the original wire stream was
  never captured, so the fix is a classification correction, not a claim about where the
  concatenation originated.
- Full ~39k suite and cross-family cold review are left to the parent.
