"""Scoring incident reports.

offline_judge - a deterministic rubric used in evaluation and CI.

Rubric (each 0 or 1):
  action_correct  the action matches what the runbook expects given the ground truth
  cause_correct   the root cause names the right failure
  grounded        every number the report cites appears in the incident's evidence (no invented readings)
  evidence_cited  the report cites at least one concrete reading
"""
from __future__ import annotations

import json
import re

RUBRIC = """You grade incident reports written by an on-call agent for a TV channel.
You get: the ground-truth fault, the action the runbook expects, the evidence the agent saw, and the
agent's report. Score each criterion 0 or 1:
- action_correct: the report's action equals the expected action.
- cause_correct: the root cause names the true fault (black picture / frozen picture / silence /
  no segments / missing ad cue) and, if a fix failed, says so.
- grounded: every number cited in the report's evidence appears in the evidence given. Any invented
  reading scores 0.
- evidence_cited: at least one concrete reading is cited.
Reply with only JSON: {"action_correct":0|1,"cause_correct":0|1,"grounded":0|1,"evidence_cited":0|1,"why":"<one sentence>"}"""

CAUSE_WORDS = {"black": ["black", "source lost"], "freeze": ["frozen", "freeze", "hung"], "silence": ["silence", "silent", "audio"],
               "stall": ["no new segments", "stall", "path down"], "missing_ad": ["cue", "ad"]}


def _numbers(s: str) -> set[str]:
    return {n.rstrip(".") for n in re.findall(r"\d+(?:\.\d+)?", s)}


def offline_judge(truth_kind: str, expected_action: str, evidence: dict, report: dict | None) -> dict:
    if not report:
        return {"action_correct": 0, "cause_correct": 0, "grounded": 0, "evidence_cited": 0, "why": "no report"}
    ev_nums = _numbers(json.dumps(evidence))
    cited = " ".join(report.get("evidence", []))
    cited_nums = _numbers(cited) - {"0", "1", "2", "3"} - _numbers(" ".join(evidence.get("_ids", [])))
    return {
        "action_correct": int(report.get("action") == expected_action),
        "cause_correct": int(any(w in report.get("root_cause", "").lower() for w in CAUSE_WORDS[truth_kind])),
        "grounded": int(all(n in ev_nums for n in cited_nums)),
        "evidence_cited": int(bool(cited.strip()) and cited.strip() != "no readings"),
        "why": "deterministic rubric",
    }
