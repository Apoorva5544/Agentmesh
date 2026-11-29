"""OpenTelemetry propagation and instrumentation tests."""

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import app.telemetry as telemetry


def _fresh_provider(exporter: InMemorySpanExporter) -> TracerProvider:
    # OTel allows one global provider per process; tests need to reset it.
    trace._TRACER_PROVIDER = None
    trace._TRACER_PROVIDER_SET_ONCE = type(trace._TRACER_PROVIDER_SET_ONCE)()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider


def test_span_wrapper_produces_parent_child_propagation(monkeypatch) -> None:
    exporter = InMemorySpanExporter()
    _fresh_provider(exporter)
    monkeypatch.setattr(telemetry, "_OTEL_AVAILABLE", True)

    with telemetry.span("parent", {"tenant": "tenant-a"}):
        with telemetry.span("child"):
            pass

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert set(spans) == {"parent", "child"}
    assert spans["parent"].attributes["tenant"] == "tenant-a"
    assert spans["child"].parent.span_id == spans["parent"].context.span_id


def test_setup_telemetry_instruments_fastapi_and_asyncpg(monkeypatch) -> None:
    exporter = InMemorySpanExporter()
    _fresh_provider(exporter)
    monkeypatch.setattr(telemetry, "_OTEL_AVAILABLE", True)
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda endpoint: exporter)
    monkeypatch.setattr(telemetry, "BatchSpanProcessor", SimpleSpanProcessor)

    class FakeInstrumentor:
        called = False

        def instrument(self):
            type(self).called = True

    monkeypatch.setattr(telemetry, "AsyncPGInstrumentor", FakeInstrumentor)

    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict:
        with telemetry.span("custom"):
            return {"ok": True}

    settings = SimpleNamespace(otel_enabled=True, otel_endpoint="http://collector:4318")
    telemetry.setup_telemetry(app, settings)  # type: ignore[arg-type]
    assert TestClient(app).get("/ping").json() == {"ok": True}

    names = [span.name for span in exporter.get_finished_spans()]
    assert "custom" in names
    assert any("ping" in name for name in names if name != "custom")
    assert FakeInstrumentor.called is True


def test_setup_telemetry_is_noop_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(telemetry, "_OTEL_AVAILABLE", True)

    class Unexpected:
        def __init__(self, *args, **kwargs):
            raise AssertionError("telemetry must be disabled")

    monkeypatch.setattr(telemetry, "OTLPSpanExporter", Unexpected)
    monkeypatch.setattr(telemetry, "FastAPIInstrumentor", Unexpected)

    telemetry.setup_telemetry(
        FastAPI(), SimpleNamespace(otel_enabled=False, otel_endpoint="http://collector")
    )  # type: ignore[arg-type]
