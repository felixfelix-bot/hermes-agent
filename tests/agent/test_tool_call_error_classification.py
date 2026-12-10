"""Stream argument corruption must not be classified as output-token exhaustion."""

import json
import logging
from types import SimpleNamespace

import pytest

from agent.chat_completion_helpers import _StreamingCall, _ToolCallAccumulator
from agent.message_sanitization import tool_args_defect
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.turn_recovery import describe_invalid_response, validate_response_shape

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
