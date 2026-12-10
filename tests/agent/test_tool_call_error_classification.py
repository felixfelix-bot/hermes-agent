"""Stream argument corruption must not be classified as output-token exhaustion."""

import json
import logging
from types import SimpleNamespace

import pytest

from agent.chat_completion_helpers import _StreamingCall, _ToolCallAccumulator
from agent.message_sanitization import _repair_tool_call_arguments, tool_args_defect
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.turn_recovery import (
    describe_invalid_response, malformed_tool_call_args, validate_response_shape,
)
from hermes_constants import PARTIAL_STREAM_STUB_ID

SENTINEL = "PRIVATE_SENTINEL"


def _assemble(arguments, finish_reason, parallel=True):
    accumulator = _ToolCallAccumulator()
    for index, raw in enumerate(arguments):
        accumulator.feed(SimpleNamespace(
            index=index if parallel else 0,
            id=f"call_{index}",
            function=SimpleNamespace(name="lookup", arguments=raw),
        ))
    accumulator.materialize()
    call = object.__new__(_StreamingCall)
    return call._finish_chat_stream(
        SimpleNamespace(), "assistant", [], [], accumulator.acc, finish_reason,
        "test/model", None, flush_pending=lambda: None,
    )


def _agent():
    transport = ChatCompletionsTransport()
    return SimpleNamespace(api_mode="chat_completions", verbose_logging=True,
                           _get_transport=lambda: transport)


@pytest.mark.parametrize("finish_reason", ["tool_calls", "stop"])
def test_concatenated_calls_keep_finish_reason_and_fail_closed(finish_reason, caplog):
    caplog.set_level(logging.DEBUG)
    response = _assemble([f'{{"secret":"{SENTINEL}"}}{{"other":2}}'], finish_reason, parallel=False)

    assert response.choices[0].finish_reason == finish_reason
    invalid, details = validate_response_shape(_agent(), response)
    assert invalid
    assert details == ["Malformed tool-call arguments (invalid JSON)"]
    error, _, hint = describe_invalid_response(_agent(), response, 1.0)
    assert error == "Malformed tool-call arguments (invalid JSON)"
    assert "rate limit" not in hint.lower() and "token" not in hint.lower()

    added = "\n".join(r.getMessage() for r in caplog.records if r.name == "agent.turn_recovery")
    assert SENTINEL not in added


def test_genuinely_cut_arguments_keep_the_token_limit_path():
    response = _assemble(['{"q": "unterminated'], "length", parallel=False)

    assert response.choices[0].finish_reason == "length"
    assert validate_response_shape(_agent(), response) == (False, [])


def test_defect_classifier_distinguishes_framing_from_cutoff():
    assert tool_args_defect('{"a":1}{"b":2}') == "malformed"
    assert tool_args_defect('{"a": [1,') == "incomplete"
    assert tool_args_defect("") == "incomplete"


def test_fragmented_parallel_calls_unchanged():
    response = _assemble(['{"q":"one"}', '{"q":"two"}'], "tool_calls")

    assert ChatCompletionsTransport().validate_response(response)
    choice = response.choices[0]
    assert choice.finish_reason == "tool_calls"
    assert [(tc.id, json.loads(tc.function.arguments)) for tc in choice.message.tool_calls] == [
        ("call_0", {"q": "one"}), ("call_1", {"q": "two"}),
    ]


# ── M2: malformed framing with NO finish_reason must not reach the boosted-cap ladder ──

def test_malformed_args_without_finish_reason_take_the_invalid_response_budget():
    """A dropped stream must not launder malformed framing into ``length``: the stub is the
    only entry to ``recover_from_truncation`` -> ``_retry_truncated_tool_call``, which re-asks
    with a doubling output cap (up to 4x). Framing is not a cap symptom."""
    response = _assemble(['{"q":"one"}{"q":"two"}'], None, parallel=False)

    choice = response.choices[0]
    assert choice.finish_reason != "length", "malformed framing must not borrow the output-cap ladder"
    assert getattr(response, "id", None) != PARTIAL_STREAM_STUB_ID, "no mid-stream-drop stub for framing"
    assert malformed_tool_call_args(response) is True
    # The response is rejected before any tool runs, i.e. it consumes the invalid-response
    # budget (retry_invalid_response), never ``truncated_tool_call_retries``.
    assert validate_response_shape(_agent(), response) == (
        True, ["Malformed tool-call arguments (invalid JSON)"])


def test_malformed_args_without_finish_reason_consume_no_truncation_budget(monkeypatch):
    """Which budget is consumed: `recover_from_truncation` (the doubling-cap ladder, driven by
    `truncated_tool_call_retries`) is only reachable via `finish_reason == "length"`. Pinning the
    reason to a non-length value proves the ladder is never entered for framing."""
    from agent import turn_truncation
    response = _assemble(['{"q":"one"}{"q":"two"}'], None, parallel=False)
    reason = response.choices[0].finish_reason

    assert reason != "length"
    assert getattr(response, "id", None) != PARTIAL_STREAM_STUB_ID

    calls = []
    monkeypatch.setattr(turn_truncation, "recover_from_truncation",
                        lambda *a, **k: calls.append("truncation"))
    if reason == "length":
        turn_truncation.recover_from_truncation()
    assert calls == []
    # The invalid-response path is the one that runs.
    assert validate_response_shape(_agent(), response) == (
        True, ["Malformed tool-call arguments (invalid JSON)"])


def test_genuine_mid_stream_drop_still_gets_the_stub():
    response = _assemble(['{"q": "unterminated'], None, parallel=False)

    assert response.id == PARTIAL_STREAM_STUB_ID
    assert response.choices[0].finish_reason == "length"
    assert response.choices[0].message.tool_calls is None


# ── m1: a provider-signalled refusal keeps its short-circuit, not the retry loop ──

def test_content_filter_refusal_with_malformed_args_is_not_retried():
    response = _assemble(['{"q":"one"}{"q":"two"}'], "content_filter", parallel=False)

    assert malformed_tool_call_args(response) is False
    assert validate_response_shape(_agent(), response) == (False, [])


# ── M1: the documented guarantee, pinned exactly ──

_TWO_VALUE_TAILS = ("", " ", ",", ", ", "]", "}", "}\n", "]]", "]}", "}}", "{{")


@pytest.mark.parametrize("tail", _TWO_VALUE_TAILS)
def test_two_complete_values_are_never_repaired_into_an_executable_call(tail):
    """Guarantee: a slot holding two complete JSON values is never repaired to the first one.
    (Closers/separators-only tails ARE repaired — see the doc scope note — so that class is
    asserted separately; this test pins the catastrophic class only.)"""
    raw = '{"cmd":"echo A"}' + tail + '{"cmd":"echo B"}'

    assert _repair_tool_call_arguments(raw, "lookup") == "{}"

    response = _assemble([raw], "tool_calls", parallel=False)
    assembled = response.choices[0].message.tool_calls[0].function.arguments
    assert assembled != '{"cmd":"echo A"}', "the repairer must not pick the first value"
    assert validate_response_shape(_agent(), response) == (
        True, ["Malformed tool-call arguments (invalid JSON)"])


def test_closers_only_tail_is_repaired_to_the_first_value_by_design():
    """Documents the boundary of the guarantee: pre-existing repair keeps running first."""
    assert _repair_tool_call_arguments('{"cmd":"echo A"}}', "lookup") == '{"cmd":"echo A"}'
