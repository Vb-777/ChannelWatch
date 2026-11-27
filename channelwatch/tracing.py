"""OpenTelemetry tracing: every agent decision and tool call is a span; spans are exported as
JSON lines so the dashboard and the evaluation can read them back."""
from __future__ import annotations

import json
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult


class JsonlExporter(SpanExporter):
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def export(self, spans):
        with open(self.path, "a") as f:
            for s in spans:
                f.write(json.dumps({
                    "name": s.name, "trace_id": f"{s.context.trace_id:032x}", "span_id": f"{s.context.span_id:016x}",
                    "parent_id": f"{s.parent.span_id:016x}" if s.parent else None,
                    "start_ns": s.start_time, "end_ns": s.end_time,
                    "duration_ms": (s.end_time - s.start_time) / 1e6, "status": s.status.status_code.name,
                    "attributes": {k: (v if isinstance(v, (str, int, float, bool)) else str(v)) for k, v in s.attributes.items()},
                }) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass


_configured: dict[str, TracerProvider] = {}


def tracer(path: str | Path, service: str = "channelwatch"):
    key = str(path)
    if key not in _configured:
        tp = TracerProvider(resource=Resource.create({"service.name": service}))
        tp.add_span_processor(SimpleSpanProcessor(JsonlExporter(path)))
        _configured[key] = tp
    return _configured[key].get_tracer("channelwatch")


def read_spans(path: str | Path) -> list[dict]:
    p = Path(path)
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []
