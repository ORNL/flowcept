"""``openai_chat`` helpers keep ``reasoning_content`` from OpenAI-compatible servers.

OpenAI's own Chat Completions API never returns reasoning text, but DeepSeek,
vLLM, Ollama and similar servers add ``reasoning_content`` to the message. The
response here is a real ``openai`` ``ChatCompletion`` object carrying that
extra field; only the network call is replaced.
"""

from __future__ import annotations

import importlib

import pytest

openai = pytest.importorskip("openai")

import flowcept.flowceptor.adapters.base_interceptor as base_interceptor_module  # noqa: E402

PLUGINS = [
    ("flowcept.agents.langgraph.langgraph_plugin", "FlowceptLangGraphPlugin", "langgraph"),
    ("flowcept.agents.crewai.crewai_plugin", "FlowceptCrewAIPlugin", "crewai"),
    ("flowcept.agents.autogen.autogen_plugin", "FlowceptAutoGenPlugin", "autogen_agentchat"),
    ("flowcept.agents.academy.academy_plugin", "FlowceptAcademyPlugin", "academy"),
]


class _CapturingInterceptor:
    """In-memory stand-in for BaseInterceptor."""

    instances: list = []

    def __init__(self, plugin_key=None, kind=None):
        """Start with empty capture buffers."""
        self.kind = kind
        self.telemetry_capture = None
        self.task_messages: list = []
        type(self).instances.append(self)

    def start(self, bundle_exec_id, check_safe_stops=True):
        """Pretend to start."""
        return self

    def stop(self, check_safe_stops=True):
        """Pretend to stop."""

    def send_workflow_message(self, workflow_obj):
        """Ignore workflow records."""

    def intercept(self, task_dict):
        """Capture a task message."""
        self.task_messages.append(task_dict)

    intercept_task = intercept


def _completion(reasoning: str | None):
    message = {"role": "assistant", "content": "No, 391 = 17 x 23."}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return openai.types.chat.ChatCompletion.model_validate(
        {
            "id": "cmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": "deepseek-reasoner",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 14},
        }
    )


def _run(monkeypatch, module_name, plugin_cls, reasoning):
    _CapturingInterceptor.instances = []
    monkeypatch.setattr(base_interceptor_module, "BaseInterceptor", _CapturingInterceptor)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    response = _completion(reasoning)

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = type(
                "Chat", (), {"completions": type("C", (), {"create": staticmethod(lambda **kw: response)})()}
            )()

    monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)
    module = importlib.import_module(module_name)
    plugin = getattr(module, plugin_cls)(config={"enabled": True, "workflow_name": "t", "performance_tracking": False})
    plugin.start()
    try:
        module.openai_chat("Is 391 prime?", model="deepseek-reasoner")
    finally:
        plugin.stop()
    return [m for inst in _CapturingInterceptor.instances for m in inst.task_messages]


def _generated(messages):
    for message in messages:
        generated = message.get("generated") if isinstance(message, dict) else getattr(message, "generated", None)
        if isinstance(generated, dict) and ("text" in generated or "response_text" in generated):
            return generated
    raise AssertionError(f"no llm_call record among {len(messages)} messages")


@pytest.mark.parametrize("module_name, plugin_cls, dependency", PLUGINS)
def test_reasoning_content_is_recorded(monkeypatch, module_name, plugin_cls, dependency):
    """``reasoning_content`` lands in ``generated.thinking_text``."""
    pytest.importorskip(dependency)
    messages = _run(monkeypatch, module_name, plugin_cls, "391 is odd; try 17: 17 x 23 = 391.")
    assert _generated(messages)["thinking_text"] == "391 is odd; try 17: 17 x 23 = 391."


@pytest.mark.parametrize("module_name, plugin_cls, dependency", PLUGINS)
def test_no_reasoning_adds_no_field(monkeypatch, module_name, plugin_cls, dependency):
    """A plain OpenAI response adds no empty ``thinking_text``."""
    pytest.importorskip(dependency)
    messages = _run(monkeypatch, module_name, plugin_cls, None)
    assert "thinking_text" not in _generated(messages)
