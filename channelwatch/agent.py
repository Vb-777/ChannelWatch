"""Resolvers: given an incident id, diagnose it and act through the MCP ops tools.

RuleResolver  - the runbook as code; the baseline and the safe fallback.
LLMResolver   - a provider-neutral tool-use loop over the same MCP tools, with a step cap, a token
                budget per incident, and a guardrail that escalates to a human if the model runs out
                of steps, errors, or ends without acting.

Both talk to the ops server over MCP, so the exact same tool surface, validation and idempotency
apply to the baseline and to the model.
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import AsyncExitStack

from mcp import Client, StdioServerParameters

from .scenario import EXPECTED_ACTION

PRICES = {"scripted-tool-model": (3.0, 15.0)}

SYSTEM = """You are the on-call engineer for a 24x7 linear TV channel. You get one incident at a time.
1. Call get_incident first and read the evidence: per-segment detector readings (seconds of black,
   frozen picture and silence in each 2-second segment), actions already taken on this incident, the
   control state, and recent incidents of the same kind.
2. Decide the root cause and apply exactly one fix:
   - black picture with audio present, or no new segments at all: the primary source is lost -> switch_to_backup
   - frozen picture, or silent audio, while the rest is fine: the encoder is hung -> restart_encoder
   - a scheduled ad break with no cue: revenue-affecting, no safe automatic fix -> escalate_to_human (team ad_ops)
   - a fix was already applied and the problem persists, the backup is already on air, or the same
     problem keeps returning: do not repeat the fix -> escalate_to_human (team master_control) with the evidence
3. Call submit_report once, citing the exact readings you relied on. Never invent readings."""


def _text(result) -> dict:
    try:
        return json.loads(result.content[0].text)
    except Exception:
        return {"raw": [getattr(c, "text", "") for c in result.content], "is_error": result.is_error}


class OpsClient:
    """One MCP stdio session to the ops server, shared by a run."""

    def __init__(self, db: str, live_dir: str, actor: str):
        self.params = StdioServerParameters(command=sys.executable, args=["-m", "channelwatch.ops_server"],
                                            env={**os.environ, "CW_DB": db, "CW_DIR": live_dir, "CW_ACTOR": actor,
                                                 "PYTHONPATH": os.pathsep.join(sys.path)})
        self._stack = AsyncExitStack()
        self.client: Client | None = None

    async def __aenter__(self):
        self.client = await self._stack.enter_async_context(Client(self.params))
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def tools(self) -> list[dict]:
        return [{"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in (await self.client.list_tools()).tools]

    async def call(self, name: str, args: dict, tracer=None) -> dict:
        if tracer is None:
            return _text(await self.client.call_tool(name, args))
        with tracer.start_as_current_span(f"tool.{name}") as sp:
            t0 = time.perf_counter()
            res = await self.client.call_tool(name, args)
            out = _text(res)
            sp.set_attributes({"tool": name, "args": json.dumps(args)[:500], "is_error": bool(res.is_error),
                               "latency_ms": (time.perf_counter() - t0) * 1e3, "result": json.dumps(out)[:500]})
            return out


def runbook(ev: dict) -> tuple[str, dict, str]:
    """The decision table both resolvers are held to. Returns (tool, args, root cause)."""
    inc, kind = ev["incident"], ev["incident"]["kind"]
    done = [a["tool"] for a in ev["actions_taken"]]
    if kind == "missing_ad":
        return ("escalate_to_human", {"team": "ad_ops", "summary": f"Ad break scheduled at t={ev['evidence']['scheduled_break_at']}s was never cued",
                                      "evidence": [json.dumps(ev["evidence"])]}, "ad trigger failed: no splice cue for a scheduled break")
    # escalate when a fix already ran and the problem is still there, or when the backup was already on
    # air before this incident (switching again cannot help). An action already taken with no sign
    # of failure yet (for example a pass cut short by a crash) is simply re-issued: the tool is idempotent.
    if ev["evidence"].get("still_failing_after_actions") or (
            kind in ("black", "stall") and ev["control"]["on_backup"] and "switch_to_backup" not in done):
        return ("escalate_to_human", {"team": "master_control", "summary": f"{kind} persists after {done or 'no'} automatic fix",
                                      "evidence": [json.dumps(ev["evidence"]["recent_segments"][-3:])]},
                f"{kind} persists after {', '.join(done) or 'backup already on air'}")
    tool = EXPECTED_ACTION[kind]
    cause = {"black": "primary source lost (black picture)", "stall": "primary path down (no new segments)",
             "freeze": "encoder hung (frozen picture)", "silence": "audio encoder hung (silence)"}[kind]
    return tool, {"incident_id": inc["id"], "reason": cause}, cause


def _cite(ev: dict) -> list[str]:
    segs = ev["evidence"].get("recent_segments", [])
    out = [f"seq {s['seq']}: black {s['black_s']}s, freeze {s['freeze_s']}s, silence {s['silence_s']}s" for s in segs[-3:]]
    for k in ("seconds_without_segments", "scheduled_break_at", "cues_seen_near"):
        if k in ev["evidence"]:
            out.append(f"{k} = {ev['evidence'][k]}")
    return out or ["no readings"]


class RuleResolver:
    def __init__(self, ops: OpsClient, tracer=None):
        self.ops, self.tr = ops, tracer

    async def resolve(self, incident_id: str) -> dict:
        ev = await self.ops.call("get_incident", {"incident_id": incident_id}, self.tr)
        tool, args, cause = runbook(ev)
        args = {"incident_id": incident_id, **{k: v for k, v in args.items() if k != "incident_id"}}
        await self.ops.call(tool, args, self.tr)
        await self.ops.call("submit_report", {"report": {
            "incident_id": incident_id, "root_cause": cause, "evidence": _cite(ev), "action": tool,
            "expected_outcome": "picture/audio/cues back to normal" if tool != "escalate_to_human" else "a human takes over",
            "confidence": 0.9}}, self.tr)
        return {"actions": [tool], "llm_calls": 0, "cost_usd": 0.0}


class LLMResolver:
    """Provider-neutral Messages-style tool-use loop. `client` supplies an async `messages.create` method."""

    def __init__(self, ops: OpsClient, client, model: str = "scripted-tool-model", tracer=None,
                 max_steps: int = 6, max_cost_usd: float = 0.05):
        self.ops, self.client, self.model, self.tr = ops, client, model, tracer
        self.max_steps, self.max_cost = max_steps, max_cost_usd
        self._tools = None

    async def resolve(self, incident_id: str) -> dict:
        if self._tools is None:
            self._tools = await self.ops.tools()
        msgs = [{"role": "user", "content": f"Incident {incident_id} has been opened. Investigate and resolve it."}]
        acted, reported, tin, tout, calls = [], False, 0, 0, 0
        pin, pout = PRICES.get(self.model, (3.0, 15.0))
        stop = "step_cap"
        for _ in range(self.max_steps):
            with self.tr.start_as_current_span("llm.call") as sp:
                t0 = time.perf_counter()
                resp = await self.client.messages.create(model=self.model, max_tokens=1024, system=SYSTEM,
                                                         tools=self._tools, messages=msgs)
                calls += 1
                tin += resp.usage.input_tokens
                tout += resp.usage.output_tokens
                sp.set_attributes({"model": self.model, "input_tokens": resp.usage.input_tokens,
                                   "output_tokens": resp.usage.output_tokens, "stop_reason": resp.stop_reason,
                                   "latency_ms": (time.perf_counter() - t0) * 1e3})
            msgs.append({"role": "assistant", "content": [b.model_dump() if hasattr(b, "model_dump") else b for b in resp.content]})
            uses = [b for b in resp.content if _get(b, "type") == "tool_use"]
            if not uses:
                stop = "end_turn"
                break
            results = []
            for u in uses:
                name, args = _get(u, "name"), dict(_get(u, "input"))
                if name in ("switch_to_backup", "restart_encoder", "escalate_to_human"):
                    args["incident_id"] = incident_id            # the model cannot act on another incident
                out = await self.ops.call(name, args, self.tr)
                if name in ("switch_to_backup", "restart_encoder", "escalate_to_human") and out.get("status") in ("done", "already_done"):
                    acted.append(name)
                reported |= name == "submit_report" and out.get("status") == "recorded"
                results.append({"type": "tool_result", "tool_use_id": _get(u, "id"), "content": json.dumps(out)})
            msgs.append({"role": "user", "content": results})
            if (tin * pin + tout * pout) / 1e6 > self.max_cost:
                stop = "budget"
                break
            if reported and acted:
                stop = "done"
                break
        if not acted:                                            # guardrail: never leave an incident unhandled
            await self.ops.call("escalate_to_human", {"incident_id": incident_id, "team": "master_control",
                                                      "summary": f"agent stopped ({stop}) without acting",
                                                      "evidence": ["see incident evidence"]}, self.tr)
            acted.append("escalate_to_human")
        return {"actions": acted, "llm_calls": calls, "input_tokens": tin, "output_tokens": tout,
                "cost_usd": (tin * pin + tout * pout) / 1e6, "stop": stop}


def _get(b, k):
    return b.get(k) if isinstance(b, dict) else getattr(b, k)
