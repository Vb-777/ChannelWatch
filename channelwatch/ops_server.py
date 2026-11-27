"""MCP server exposing the channel-operations tools the resolution agent may use.

    CW_DB=state.db CW_DIR=live/ch1 python -m channelwatch.ops_server      (stdio transport)

Read tools: get_incident, get_channel_status. Action tools: switch_to_backup, restart_encoder,
escalate_to_human. Every action is idempotent per (incident, tool): a retried or replayed call
returns the first result instead of acting twice. submit_report records the agent's structured
incident report, validated against a schema.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

from .state import Store

mcp = MCPServer("channelwatch-ops", log_level="WARNING")
_local = threading.local()          # sync tools run on worker threads; SQLite connections are per thread


def store() -> Store:
    if getattr(_local, "store", None) is None:
        _local.store = Store(os.environ["CW_DB"])
    return _local.store


def _now(channel: str) -> float:
    ck = store().load_checkpoint(channel)
    return ck[1] if ck else 0.0


def _act(incident_id: str, tool: str, args: dict, apply) -> dict:
    s = store()
    key = f"{incident_id}:{tool}"
    prior = [a for a in s.actions(incident_id) if a["key"] == key]
    if prior:
        return {"status": "already_done", "first_result": prior[0]["result"]}
    inc = s.incident(incident_id)
    if inc is None:
        return {"status": "error", "error": f"unknown incident {incident_id}"}
    result = apply(inc)
    s.record_action(key, incident_id, tool, args, _now(inc["channel"]), result, os.environ.get("CW_ACTOR", "agent"))
    return {"status": "done", **result}


@mcp.tool()
def get_incident(incident_id: str) -> dict:
    """Evidence for one incident: detector readings for the segments around it, the thumbnail path,
    the ad schedule and cues if relevant, actions already taken on it, and recent incidents of the
    same kind on this channel (to spot flapping)."""
    s = store()
    inc = s.incident(incident_id)
    if inc is None:
        return {"error": f"unknown incident {incident_id}"}
    recent = [{"id": i["id"], "opened_at": i["opened_at"], "closed_at": i["closed_at"], "resolved_by": i["resolved_by"]}
              for i in s.incidents(inc["channel"]) if i["kind"] == inc["kind"] and i["id"] != incident_id
              and inc["opened_at"] - i["opened_at"] <= 600]
    return {"incident": {k: inc[k] for k in ("id", "channel", "kind", "opened_at", "status")},
            "evidence": inc["evidence"], "actions_taken": s.actions(incident_id),
            "control": s.control(inc["channel"]), "recent_same_kind": recent}


@mcp.tool()
def get_channel_status(channel: str) -> dict:
    """Current control state (primary or backup, last encoder restart) and the open incidents."""
    s = store()
    return {"channel": channel, "control": s.control(channel), "now": _now(channel),
            "open_incidents": [{"id": i["id"], "kind": i["kind"], "opened_at": i["opened_at"]}
                               for i in s.incidents(channel) if i["status"] == "open"]}


@mcp.tool()
def switch_to_backup(incident_id: str, reason: str) -> dict:
    """Switch the channel's output to its backup feed. Use when the primary source is lost
    (black picture or no segments at all). Does nothing useful if the backup is already on air."""
    def apply(inc):
        ctl = store().control(inc["channel"])
        if ctl["on_backup"]:
            return {"note": "backup already on air; switching again cannot help"}
        store().set_control(inc["channel"], on_backup=1)
        return {"note": "now on backup feed"}
    return _act(incident_id, "switch_to_backup", {"reason": reason}, apply)


@mcp.tool()
def restart_encoder(incident_id: str, reason: str) -> dict:
    """Restart the channel's encoder. Use for a hung encoder: frozen picture or lost audio while the
    source is otherwise fine."""
    def apply(inc):
        store().set_control(inc["channel"], encoder_restarted_at=_now(inc["channel"]))
        return {"note": "encoder restarted"}
    return _act(incident_id, "restart_encoder", {"reason": reason}, apply)


@mcp.tool()
def escalate_to_human(incident_id: str, team: Literal["master_control", "ad_ops"], summary: str,
                      evidence: list[str]) -> dict:
    """Page a human team with a summary and the evidence. Use when no automatic fix applies (for
    example a missing ad cue, which is revenue-affecting), when a fix did not work, or when the
    problem keeps coming back."""
    def apply(inc):
        page = {"incident": incident_id, "team": team, "summary": summary, "evidence": evidence, "at": time.time()}
        with open(Path(os.environ.get("CW_DIR", ".")) / "pages.jsonl", "a") as f:
            f.write(json.dumps(page) + "\n")
        return {"note": f"paged {team}"}
    return _act(incident_id, "escalate_to_human", {"team": team, "summary": summary, "evidence": evidence}, apply)


class Report(BaseModel):
    incident_id: str
    root_cause: str = Field(description="one sentence: what failed and why you think so")
    evidence: list[str] = Field(min_length=1, description="the specific readings or facts you relied on")
    action: Literal["switch_to_backup", "restart_encoder", "escalate_to_human", "none"]
    expected_outcome: str
    confidence: float = Field(ge=0, le=1)


@mcp.tool()
def submit_report(report: Report) -> dict:
    """Record the final incident report. Call exactly once, after acting."""
    store().update_incident(report.incident_id, report=report.model_dump())
    return {"status": "recorded"}


if __name__ == "__main__":
    mcp.run()
