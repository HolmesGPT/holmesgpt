"""Tests that health check executions are traced under a root span."""

import json
from unittest.mock import MagicMock

import pytest
from litellm.types.utils import Choices, Message, ModelResponse, Usage
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from holmes.checks.checks import execute_check
from holmes.checks.models import Check, CheckStatus
from holmes.core.otel_tracing import OTelSpan
from holmes.core.tool_calling_llm import LLMResult
from holmes.core.tracing import DummySpan, DummyTracer, TracingFactory

PASSING_RESULT = json.dumps({"passed": True, "rationale": "All pods are healthy."})


@pytest.fixture()
def in_memory_exporter():
    """In-memory OTel provider; resets the global provider guard per test."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    trace._TRACER_PROVIDER_SET_ONCE._done = False  # type: ignore[attr-defined]
    trace.set_tracer_provider(provider)

    yield exporter
    provider.shutdown()


class FakeOTelTracer:
    """Mimics OpenTelemetryTracer.start_trace against the global test provider."""

    def start_trace(self, name, span_type=None):
        tracer = trace.get_tracer("test")
        span = tracer.start_span(name)
        token = otel_context.attach(trace.set_span_in_context(span))
        return OTelSpan(span, tracer, token)


def _use_tracer(monkeypatch, tracer) -> None:
    monkeypatch.setattr(
        TracingFactory, "get_active_tracer", staticmethod(lambda: tracer)
    )


def _make_ai(model: str = "gpt-4"):
    """Stub AI whose call() records the trace_span and opens a gen_ai.chat child."""
    ai = MagicMock()
    ai.llm.model = model
    ai.received_spans = []

    def call(messages, response_format=None, trace_span=None, **kwargs):
        ai.received_spans.append(trace_span)
        with trace_span.start_span("gen_ai.chat"):
            pass
        return LLMResult(result=PASSING_RESULT, tool_calls=[])

    ai.call.side_effect = call
    return ai


def _check() -> Check:
    return Check(name="pod-check", query="Are all pods running?")


def test_execute_check_creates_root_span_and_llm_child_span(
    in_memory_exporter, monkeypatch
):
    _use_tracer(monkeypatch, FakeOTelTracer())
    ai = _make_ai()

    result = execute_check(_check(), ai)

    assert result.status == CheckStatus.PASS
    spans = in_memory_exporter.get_finished_spans()
    assert {s.name for s in spans} == {"holmesgpt.health_check", "gen_ai.chat"}
    by_name = {s.name: s for s in spans}
    root = by_name["holmesgpt.health_check"]
    chat = by_name["gen_ai.chat"]

    assert root.parent is None
    assert chat.parent.span_id == root.context.span_id
    assert root.attributes["holmesgpt.health_check.name"] == "pod-check"
    assert root.attributes["holmesgpt.health_check.mode"] == "monitor"
    assert root.attributes["holmesgpt.health_check.status"] == "pass"

    assert len(ai.received_spans) == 1
    assert isinstance(ai.received_spans[0], OTelSpan)
    assert ai.received_spans[0]._span.get_span_context().span_id == root.context.span_id


def test_execute_check_without_tracer_uses_dummy_span(monkeypatch):
    _use_tracer(monkeypatch, DummyTracer())
    ai = _make_ai()

    result = execute_check(_check(), ai)

    assert result.status == CheckStatus.PASS
    assert len(ai.received_spans) == 1
    assert isinstance(ai.received_spans[0], DummySpan)


def test_two_phase_check_traces_both_phases_under_root(in_memory_exporter, monkeypatch):
    _use_tracer(monkeypatch, FakeOTelTracer())
    ai = MagicMock()
    ai.llm.model = "vertex_ai/gemini-2.5-pro"
    received_spans = []

    def investigate(messages, trace_span=None, **kwargs):
        received_spans.append(trace_span)
        return LLMResult(result="All pods are Running.", tool_calls=[])

    completion_span_ids = []

    def coerce(**kwargs):
        completion_span_ids.append(trace.get_current_span().get_span_context().span_id)
        return ModelResponse(
            choices=[
                Choices(
                    message=Message(role="assistant", content=PASSING_RESULT),
                    finish_reason="stop",
                )
            ],
            usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    ai.call.side_effect = investigate
    ai.llm.completion.side_effect = coerce

    result = execute_check(_check(), ai)

    assert result.status == CheckStatus.PASS
    by_name = {s.name: s for s in in_memory_exporter.get_finished_spans()}
    root = by_name["holmesgpt.health_check"]
    chat = by_name["gen_ai.chat"]

    assert len(received_spans) == 1
    assert received_spans[0]._span.get_span_context().span_id == root.context.span_id
    assert chat.parent.span_id == root.context.span_id
    assert completion_span_ids == [chat.context.span_id]


def test_execute_check_ends_span_on_keyboard_interrupt(in_memory_exporter, monkeypatch):
    _use_tracer(monkeypatch, FakeOTelTracer())
    ai = _make_ai()
    ai.call.side_effect = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        execute_check(_check(), ai)

    spans = in_memory_exporter.get_finished_spans()
    assert [s.name for s in spans] == ["holmesgpt.health_check"]
    assert spans[0].attributes["holmesgpt.health_check.status"] == "error"


def test_execute_check_ends_span_when_status_log_interrupted(monkeypatch):
    ended = []

    class InterruptingSpan(DummySpan):
        def log(self, *args, **kwargs):
            metadata = kwargs.get("metadata") or {}
            if "holmesgpt.health_check.status" in metadata:
                raise KeyboardInterrupt()

        def end(self):
            ended.append(True)

    class Tracer:
        def start_trace(self, name, span_type=None):
            return InterruptingSpan()

    _use_tracer(monkeypatch, Tracer())
    ai = _make_ai()

    with pytest.raises(KeyboardInterrupt):
        execute_check(_check(), ai)

    assert ended == [True]
