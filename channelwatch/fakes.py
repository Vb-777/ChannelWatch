"""Test doubles for the provider-neutral tool client, so the full agent loop runs offline and deterministically.

ScriptedModel behaves like a well-behaved model: get_incident, then the runbook's action, then
submit_report, then stop. Token usage is estimated as characters / 4 so token/cost/latency plumbing is exercised deterministically.
BadModel variants exercise the guardrails."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

from .agent import _cite, runbook


def _usage(kw, out_blocks):
    sent = len(json.dumps(kw.get("messages", []))) + len(kw.get("system", "")) + len(json.dumps(kw.get("tools", [])))
    return NS(input_tokens=sent // 4, output_tokens=len(json.dumps(out_blocks)) // 4)


def _resp(blocks, kw, stop="tool_use"):
    return NS(content=blocks, stop_reason=stop, usage=_usage(kw, blocks))


def _tool_results(msgs):
    out = []
    for m in msgs:
        if m["role"] == "user" and isinstance(m["content"], list):
            out += [json.loads(c["content"]) for c in m["content"] if c.get("type") == "tool_result"]
    return out


class _Messages:
    def __init__(self, policy):
        self.policy, self.calls = policy, 0

    async def create(self, **kw):
        self.calls += 1
        return self.policy(kw)


class ScriptedModel:
    def __init__(self):
        self.messages = _Messages(self._policy)

    def _policy(self, kw):
        msgs = kw["messages"]
        iid = msgs[0]["content"].split()[1]
        res = _tool_results(msgs)
        n = len(res)
        if n == 0:
            return _resp([{"type": "tool_use", "id": "t1", "name": "get_incident", "input": {"incident_id": iid}}], kw)
        ev = res[0]
        tool, args, cause = runbook(ev)
        if n == 1:
            return _resp([{"type": "text", "text": f"Diagnosis: {cause}."},
                          {"type": "tool_use", "id": "t2", "name": tool, "input": {**args, "incident_id": iid}}], kw)
        if n == 2:
            return _resp([{"type": "tool_use", "id": "t3", "name": "submit_report", "input": {"report": {
                "incident_id": iid, "root_cause": cause, "evidence": _cite(ev), "action": tool,
                "expected_outcome": "service restored" if tool != "escalate_to_human" else "human takes over",
                "confidence": 0.85}}}], kw)
        return _resp([{"type": "text", "text": "Done."}], kw, stop="end_turn")


class IdleModel:
    """Only ever reads; never acts. The guardrail must escalate."""
    def __init__(self):
        self.messages = _Messages(lambda kw: _resp([{"type": "tool_use", "id": "x", "name": "get_channel_status",
                                                     "input": {"channel": "ch1"}}], kw))


class WrongTargetModel(ScriptedModel):
    """Tries to act on a different incident id; the resolver must pin actions to the incident at hand."""
    def _policy(self, kw):
        r = super()._policy(kw)
        for b in r.content:
            if b.get("name") in ("switch_to_backup", "restart_encoder", "escalate_to_human"):
                b["input"]["incident_id"] = "ch1-black-999999"
        return r
