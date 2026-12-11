"""Reasoning capture driven by the *real* SDK types, not look-alike stubs.

Each test skips when its SDK is not installed. No network or API key is
needed: the SDKs' own message/span classes are constructed directly, or a
local model class is run through the framework's real callback machinery.
"""

from __future__ import annotations

import json

import pytest

from flowcept.agents.harness.vocab import AI_MODEL_INVOCATION


def invocations(records, activity_id=None):
    """Model-invocation tasks, optionally filtered by activity id."""
    return [
        r
        for r in records
        if r.get("subtype") == AI_MODEL_INVOCATION and (activity_id is None or r.get("activity_id") == activity_id)
    ]


def test_claude_agent_sdk_real_message_types(config, buffer_records):
    """Real ``AssistantMessage``/``ThinkingBlock``/``ResultMessage`` objects."""
    sdk = pytest.importorskip("claude_agent_sdk")
    from flowcept.agents.claude_agent_sdk.claude_agent_sdk_plugin import ClaudeAgentTracer

    with ClaudeAgentTracer(config=config, prompt="add a test") as tracer:
        tracer.handle(
            sdk.AssistantMessage(
                content=[
                    sdk.ThinkingBlock(thinking="utils.py has no tests.", signature="sig"),
                    sdk.TextBlock(text="Writing one."),
                    sdk.ToolUseBlock(id="tu_1", name="Write", input={"file_path": "test_utils.py"}),
                ],
                model="claude-opus-5",
            )
        )
        tracer.handle(sdk.UserMessage(content=[sdk.ToolResultBlock(tool_use_id="tu_1", content="ok", is_error=False)]))
        tracer.handle(
            sdk.AssistantMessage(
                content=[sdk.ThinkingBlock(thinking="Now run it.", signature="s2"), sdk.TextBlock(text="Done.")],
                model="claude-opus-5",
            )
        )
        tracer.handle(
            sdk.ResultMessage(
                subtype="success",
                duration_ms=10,
                duration_api_ms=8,
                is_error=False,
                num_turns=2,
                session_id="real-sdk-1",
                result="Done.",
                usage={"output_tokens": 12},
            )
        )

    records = buffer_records()
    turn = invocations(records, "agent_turn")[0]
    assert turn["generated"]["reasoning"] == "utils.py has no tests.\n\nNow run it."
    assert turn["custom_metadata"]["reasoning_chars"] == len("utils.py has no tests.\n\nNow run it.")
    tools = [r for r in records if r.get("subtype") == "agent_tool"]
    assert [t["activity_id"] for t in tools] == ["Write"]


def test_langchain_real_chat_model_with_thinking_blocks(config, buffer_records):
    """A real ``BaseChatModel`` run through LangChain's callback manager."""
    pytest.importorskip("langchain_core")
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from flowcept.agents.langchain.langchain_plugin import FlowceptCallbackHandler

    class ThinkingModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "thinking-test"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            message = AIMessage(
                content=[
                    {"type": "thinking", "thinking": "17 is prime, so no factors.", "signature": "s"},
                    {"type": "text", "text": "17 is prime."},
                ]
            )
            return ChatResult(generations=[ChatGeneration(message=message)])

    class ReasoningContentModel(ThinkingModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            message = AIMessage(content="yes", additional_kwargs={"reasoning_content": "checked divisors up to 4"})
            return ChatResult(generations=[ChatGeneration(message=message)])

    handler = FlowceptCallbackHandler("lc-real", config=config)
    ThinkingModel().invoke("is 17 prime?", config={"callbacks": [handler]})
    ReasoningContentModel().invoke("is 17 prime?", config={"callbacks": [handler]})
    handler.close()

    calls = invocations(buffer_records(), "llm_interaction")
    assert [c["generated"]["reasoning"] for c in calls] == [
        "17 is prime, so no factors.",
        "checked divisors up to 4",
    ]
    turns = invocations(buffer_records(), "agent_turn")
    assert all(t["generated"].get("reasoning") for t in turns)


def test_openai_agents_real_tracing_with_reasoning_items(config, buffer_records):
    """Real ``agents`` tracing API, real ``Response`` with a reasoning item."""
    pytest.importorskip("agents")
    from agents.tracing import response_span, set_trace_processors, trace
    from openai.types.responses import Response, ResponseReasoningItem
    from openai.types.responses.response_reasoning_item import Summary

    from flowcept.agents.openai_agents.openai_agents_plugin import FlowceptTraceProcessor

    response = Response.model_construct(
        id="resp_1",
        model="o5-mini",
        output=[
            ResponseReasoningItem(
                id="rs_1", type="reasoning", summary=[Summary(type="summary_text", text="Paris is the capital.")]
            ),
            ResponseReasoningItem(id="rs_2", type="reasoning", summary=[], encrypted_content="gAAAA"),
        ],
    )

    processor = FlowceptTraceProcessor(config)
    set_trace_processors([processor])
    try:
        with trace("run", group_id="oa-real"):
            with response_span(response=response):
                pass
    finally:
        set_trace_processors([])

    call = invocations(buffer_records(), "llm_interaction")[0]
    assert call["generated"]["reasoning"] == "Paris is the capital."
    assert call["custom_metadata"]["reasoning_redacted_blocks"] == 1


def test_otel_real_provider_with_semconv_reasoning(config, buffer_records):
    """A live OTel ``TracerProvider`` exporting a GenAI span with a reasoning part."""
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    from flowcept.agents.otel import otel_plugin as otel

    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.FlowceptSpanExporter(config)))
    with provider.get_tracer("test").start_as_current_span("chat") as span:
        span.set_attribute("gen_ai.conversation.id", "otel-real")
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute(
            "gen_ai.output.messages",
            json.dumps(
                [
                    {
                        "role": "assistant",
                        "parts": [
                            {"type": "reasoning", "content": "Convert feet to metres first."},
                            {"type": "text", "content": "3.05 m"},
                        ],
                    }
                ]
            ),
        )
    provider.shutdown()

    assert invocations(buffer_records())[0]["generated"]["reasoning"] == "Convert feet to metres first."
