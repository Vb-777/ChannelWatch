"""Static HTML dashboard from an evaluation file: detection and resolution per fault type, cost and
latency per agent action, and the incident log.

  python -m channelwatch.dashboard results/eval_rule.json results/eval_scripted.json -o results/dashboard.html
"""
from __future__ import annotations

import argparse
import html
import json
import statistics
from collections import defaultdict
from pathlib import Path


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0


def section(name: str, d: dict) -> str:
    s, res = d["summary"], d["results"]
    kpis = [("Recall", f"{s['recall']:.0%}"), ("Precision", f"{s['precision']:.0%}"),
            ("False alarms / hour", f"{s['false_alarms_per_hour']:.2f}"),
            ("Hard negatives alarmed", f"{s['hard_negative_alarms']} / {s['hard_negatives']}"),
            ("Correct action sequence", f"{s['action_sequence_correct']:.0%}"),
            ("Median time to detect", f"{s['ttd_s_median']:.0f} s"),
            ("Viewer impact, auto-fixed faults", f"{s['impact_with_agent_s']:.0f} s vs {s['impact_without_agent_s']:.0f} s unfixed")]
    note = ("<p class=meta><b>Stand-in model:</b> the provider-neutral tool-use loop ran against an offline scripted double, "
            "so token counts are deterministic estimates (characters / 4).</p>" if "scripted" in name else "")
    out = [f"<h2>{html.escape(name)}</h2>{note}<p class=meta>{s['scenarios']} scenarios, {s['programme_hours']} programme hours, "
           f"{s['faults']} injected faults, {s['hard_negatives']} hard negatives</p><div class=kpis>"]
    out += [f"<div class=kpi><div class=v>{v}</div><div class=k>{k}</div></div>" for k, v in kpis]
    out.append("</div><h3>By fault type</h3><table><tr><th>fault</th><th>n</th><th>detected</th><th>correct action</th><th>median TTD</th></tr>")
    for k, b in s["by_kind"].items():
        out.append(f"<tr><td>{k}</td><td>{b['n']}</td><td>{b['detected']}</td><td>{b['action_correct']}</td><td>{b['ttd_s_median']} s</td></tr>")
    out.append("</table>")
    # cost and latency per agent action (tool spans) and per resolve pass
    tool = defaultdict(list)
    for r in res:
        for t in r["tool_ms"]:
            tool[t["tool"]].append(t["ms"])
    agent = [a for r in res for a in r["agent"]]
    by_action = defaultdict(list)
    for a in agent:
        by_action[a["actions"] or "(none)"].append(a)
    out.append("<h3>Cost and latency per agent action</h3><table><tr><th>resolve pass ending in</th><th>n</th>"
               "<th>p50 ms</th><th>p95 ms</th><th>model calls / pass</th><th>tokens in / out per pass</th><th>cost / pass (USD)</th></tr>")
    for k, xs in sorted(by_action.items()):
        ms = [x["ms"] for x in xs]
        out.append(f"<tr><td>{html.escape(k)}</td><td>{len(xs)}</td><td>{statistics.median(ms):.0f}</td><td>{pct(ms, .95):.0f}</td>"
                   f"<td>{statistics.mean(x['llm_calls'] or 0 for x in xs):.1f}</td>"
                   f"<td>{statistics.mean(x['input_tokens'] or 0 for x in xs):.0f} / {statistics.mean(x['output_tokens'] or 0 for x in xs):.0f}</td>"
                   f"<td>{statistics.mean(x['cost_usd'] or 0 for x in xs):.4f}</td></tr>")
    out.append("</table><h3>MCP tool latency</h3><table><tr><th>tool</th><th>calls</th><th>p50 ms</th><th>p95 ms</th></tr>")
    for k, ms in sorted(tool.items()):
        out.append(f"<tr><td>{k}</td><td>{len(ms)}</td><td>{statistics.median(ms):.1f}</td><td>{pct(ms, .95):.1f}</td></tr>")
    out.append("</table><h3>Incident log</h3><table><tr><th>scenario</th><th>fault</th><th>start</th><th>detected after</th>"
               "<th>actions</th><th>expected</th><th>status</th><th>impact s</th><th>report: root cause</th></tr>")
    for r in res:
        for f in r["faults"]:
            if not f["detected"]:
                out.append(f"<tr class=bad><td>{r['scenario']}</td><td>{f['kind']}</td><td>{f['start']:.0f}</td><td colspan=6>MISSED</td></tr>")
                continue
            cls = "" if f["action_correct"] else " class=bad"
            out.append(f"<tr{cls}><td>{r['scenario']}</td><td>{f['kind']}</td><td>{f['start']:.0f}</td><td>{f['ttd']:.0f} s</td>"
                       f"<td>{', '.join(f['actions'])}</td><td>{', '.join(f['expected'])}</td><td>{f['status']}</td>"
                       f"<td>{f['impact_s']:.0f}</td><td>{html.escape((f['report'] or {}).get('root_cause', ''))}</td></tr>")
    out.append("</table>")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("evals", nargs="+")
    ap.add_argument("-o", "--out", default="results/dashboard.html")
    a = ap.parse_args()
    body = "\n".join(section(Path(p).stem.replace("eval_", "resolver: "), json.loads(Path(p).read_text())) for p in a.evals)
    Path(a.out).write_text(f"""<!doctype html><html><head><meta charset=utf-8><title>ChannelWatch evaluation</title>
<style>body{{font:14px/1.45 system-ui,sans-serif;margin:24px auto;max-width:1150px;color:#1b1f24;padding:0 16px}}
h1{{font-size:22px}}h2{{margin-top:36px;border-bottom:1px solid #ddd;padding-bottom:4px}}.meta{{color:#555}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin:12px 0}}
.kpi{{border:1px solid #e3e3e3;border-radius:8px;padding:10px}}.v{{font-size:20px;font-weight:600}}.k{{color:#555;font-size:12px}}
table{{border-collapse:collapse;width:100%;margin:8px 0 18px;font-size:13px}}th,td{{text-align:left;padding:5px 8px;border-bottom:1px solid #eee}}
th{{background:#f6f7f8}}tr.bad td{{background:#fdecec}}</style></head><body>
<h1>ChannelWatch: injected-incident evaluation</h1>{body}</body></html>""")
    print("wrote", a.out)


if __name__ == "__main__":
    main()
