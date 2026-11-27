import asyncio
import json

from channelwatch.agent import LLMResolver, OpsClient, RuleResolver
from channelwatch.fakes import IdleModel, ScriptedModel, WrongTargetModel
from channelwatch.judge import offline_judge
from channelwatch.monitor import Monitor
from channelwatch.playout import Playout
from channelwatch.scenario import SEG, Scenario, Segment
from channelwatch.state import Store
from channelwatch.tracing import read_spans, tracer


def run(coro):
    return asyncio.run(coro)


def _scenario(kind="black", backup_ok=True, dur=40.0):
    return Scenario("t", dur, [Segment(10.0, 16.0, kind)], [], backup_ok)


async def _play(tmp_path, sc, make_resolver, stop_at=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = Store(tmp_path / "s.db")
    tr = tracer(tmp_path / "spans.jsonl")
    po = Playout(sc, tmp_path / "live", store)
    async with OpsClient(str(tmp_path / "s.db"), str(tmp_path / "live"), "test") as ops:
        mon = Monitor(store, "ch1", tmp_path / "live", make_resolver(ops, tr), tr, thumbs=False)
        t = 0.0
        while t < (stop_at or sc.duration):
            po.step(t)
            await mon.poll(t + SEG)
            t += SEG
    return store, po


def test_mcp_tools_idempotent_and_validated(tmp_path):
    async def go():
        s = Store(tmp_path / "s.db")
        s.open_incident("ch1-black-000010", "ch1", "black", 10.0, {"recent_segments": []})
        async with OpsClient(str(tmp_path / "s.db"), str(tmp_path), "test") as ops:
            names = {t["name"] for t in await ops.tools()}
            assert {"get_incident", "switch_to_backup", "restart_encoder", "escalate_to_human", "submit_report"} <= names
            a = await ops.call("switch_to_backup", {"incident_id": "ch1-black-000010", "reason": "x"})
            b = await ops.call("switch_to_backup", {"incident_id": "ch1-black-000010", "reason": "x"})
            bad = await ops.client.call_tool("submit_report", {"report": {"incident_id": "ch1-black-000010", "root_cause": "x",
                                             "evidence": ["e"], "action": "none", "expected_outcome": "o", "confidence": 2}})
            unknown = await ops.call("restart_encoder", {"incident_id": "nope", "reason": "x"})
        return a, b, bad, unknown, s
    a, b, bad, unknown, s = run(go())
    assert a["status"] == "done" and b["status"] == "already_done"
    assert len(s.actions("ch1-black-000010")) == 1 and s.control("ch1")["on_backup"]
    assert bad.is_error
    assert unknown["status"] == "error"


def test_rule_resolver_fixes_black_by_switching(tmp_path):
    store, po = run(_play(tmp_path, _scenario("black"), lambda ops, tr: RuleResolver(ops, tr)))
    [inc] = store.incidents()
    assert [a["tool"] for a in store.actions(inc["id"])] == ["switch_to_backup"]
    assert inc["status"] == "resolved" and inc["closed_at"] - 10.0 <= 8
    assert inc["report"]["action"] == "switch_to_backup"
    # after the switch the playout really put the backup on air
    assert any(r["on_backup"] and r["kind"] == "normal" for r in po.truth)


def test_llm_loop_with_scripted_model_matches_runbook(tmp_path):
    store, _ = run(_play(tmp_path, _scenario("freeze"), lambda ops, tr: LLMResolver(ops, ScriptedModel(), tracer=tr)))
    [inc] = store.incidents()
    assert [a["tool"] for a in store.actions(inc["id"])] == ["restart_encoder"]
    assert inc["report"]["evidence"]
    spans = read_spans(tmp_path / "spans.jsonl")
    llm = [s for s in spans if s["name"] == "llm.call"]
    assert len(llm) >= 3 and all(s["attributes"]["input_tokens"] > 0 for s in llm)
    resolve = [s for s in spans if s["name"] == "agent.resolve"][0]
    assert resolve["attributes"]["cost_usd"] > 0
    # every tool call is a child span of the resolve span's trace
    tools = [s for s in spans if s["name"].startswith("tool.")]
    assert tools and all(t["trace_id"] == resolve["trace_id"] for t in tools[:3])


def test_guardrail_escalates_when_model_never_acts(tmp_path):
    store, _ = run(_play(tmp_path, _scenario("silence"), lambda ops, tr: LLMResolver(ops, IdleModel(), tracer=tr, max_steps=3)))
    inc = store.incidents()[0]
    assert store.actions(inc["id"])[0]["tool"] == "escalate_to_human"


def test_model_cannot_act_on_another_incident(tmp_path):
    store, _ = run(_play(tmp_path, _scenario("black"), lambda ops, tr: LLMResolver(ops, WrongTargetModel(), tracer=tr)))
    inc = store.incidents()[0]
    acts = store.actions()
    assert acts and all(a["incident_id"] == inc["id"] for a in acts)


def test_failed_fix_escalates_instead_of_repeating(tmp_path):
    store, _ = run(_play(tmp_path, _scenario("black", backup_ok=False), lambda ops, tr: RuleResolver(ops, tr)))
    inc = store.incidents("ch1")[0]
    assert [a["tool"] for a in store.actions(inc["id"])] == ["switch_to_backup", "escalate_to_human"]
    assert inc["status"] == "escalated"


def test_missing_ad_cue_goes_to_ad_ops_and_late_cue_does_not_alarm(tmp_path):
    sc = Scenario("ads", 70.0, [Segment(30.0, 2.0, "missing_ad")], [30.0], True)
    store, _ = run(_play(tmp_path / "a", sc, lambda ops, tr: RuleResolver(ops, tr)))
    [inc] = store.incidents()
    [act] = store.actions(inc["id"])
    assert inc["kind"] == "missing_ad" and act["tool"] == "escalate_to_human" and act["args"]["team"] == "ad_ops"
    late = Scenario("late", 70.0, [Segment(30.0, 2.0, "late_cue")], [30.0], True)
    store2, _ = run(_play(tmp_path / "b", late, lambda ops, tr: RuleResolver(ops, tr)))
    assert store2.incidents() == []


def test_resume_after_crash_finishes_resolution_without_double_acting(tmp_path):
    sc = _scenario("freeze")

    class Crash(Exception):
        pass

    class DiesAfterActing:
        def __init__(self, ops, tr):
            self.inner = RuleResolver(ops, tr)

        async def resolve(self, iid):
            await self.inner.ops.call("restart_encoder", {"incident_id": iid, "reason": "x"})
            raise SystemExit  # process dies after acting, before reporting

    async def go():
        store = Store(tmp_path / "s.db")
        tr = tracer(tmp_path / "spans.jsonl")
        po = Playout(sc, tmp_path / "live", store)
        async with OpsClient(str(tmp_path / "s.db"), str(tmp_path / "live"), "t") as ops:
            mon = Monitor(store, "ch1", tmp_path / "live", DiesAfterActing(ops, tr), tr, thumbs=False)
            t = 0.0
            try:
                while t < sc.duration:
                    po.step(t)
                    await mon.poll(t + SEG)
                    t += SEG
            except SystemExit:
                pass
            # new monitor object = restarted process, same database
            mon2 = Monitor(Store(tmp_path / "s.db"), "ch1", tmp_path / "live", RuleResolver(ops, tr), tr, thumbs=False)
            assert mon2.last_seq >= 0
            t += SEG
            while t < sc.duration:
                po.step(t)
                await mon2.poll(t + SEG)
                t += SEG
        return Store(tmp_path / "s.db")
    store = run(go())
    [inc] = store.incidents()
    acts = store.actions(inc["id"])
    assert [a["tool"] for a in acts] == ["restart_encoder"]          # resumed, saw it already done, did not repeat
    assert inc["report"] is not None and inc["status"] == "resolved"


def test_offline_judge_catches_invented_readings():
    ev = {"recent_segments": [{"seq": 5, "t": 10.0, "black_s": 1.96, "freeze_s": 1.98, "silence_s": 0.0}]}
    good = {"incident_id": "i", "root_cause": "primary source lost (black picture)", "evidence": ["seq 5: black 1.96s"],
            "action": "switch_to_backup", "expected_outcome": "x", "confidence": 0.9}
    made_up = dict(good, evidence=["black for 7.25s across 4 segments"])
    assert offline_judge("black", "switch_to_backup", ev, good)["grounded"] == 1
    assert offline_judge("black", "switch_to_backup", ev, made_up)["grounded"] == 0
    assert offline_judge("black", "switch_to_backup", ev, good)["action_correct"] == 1


def test_stall_onto_black_backup_stays_one_incident_and_escalates(tmp_path):
    store, _ = run(_play(tmp_path, _scenario("stall", backup_ok=False), lambda ops, tr: RuleResolver(ops, tr)))
    incs = store.incidents()
    assert [i["kind"] for i in incs] == ["stall"]                    # no separate "black" incident
    assert [a["tool"] for a in store.actions(incs[0]["id"])] == ["switch_to_backup", "escalate_to_human"]
    assert incs[0]["status"] == "escalated"
