"""Durable state in SQLite (WAL): the playout control plane, the monitor's checkpoint, incidents and
actions. Every action carries an idempotency key, so a monitor that crashes after acting and
restarts cannot act twice."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
create table if not exists control (channel text primary key, on_backup int not null default 0,
                                    encoder_restarted_at real);
create table if not exists checkpoint (channel text primary key, last_seq int not null, sim_time real not null,
                                       state json not null, updated real not null);
create table if not exists incident (id text primary key, channel text, kind text, opened_at real, closed_at real,
                                     status text, evidence json, report json, resolved_by text);
create table if not exists action (key text primary key, incident_id text, tool text, args json, at real,
                                   result json, actor text);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)

    # -- control plane (read by playout, written by the ops tools)
    def control(self, channel: str) -> dict:
        self.db.execute("insert or ignore into control(channel) values (?)", (channel,))
        on, rst = self.db.execute("select on_backup, encoder_restarted_at from control where channel=?", (channel,)).fetchone()
        return {"on_backup": bool(on), "encoder_restarted_at": rst}

    def set_control(self, channel: str, **kw) -> None:
        self.control(channel)
        for k, v in kw.items():
            self.db.execute(f"update control set {k}=? where channel=?", (v, channel))

    # -- checkpoint
    def save_checkpoint(self, channel: str, last_seq: int, sim_time: float, state: dict) -> None:
        self.db.execute("insert into checkpoint values (?,?,?,?,?) on conflict(channel) do update set "
                        "last_seq=excluded.last_seq, sim_time=excluded.sim_time, state=excluded.state, updated=excluded.updated",
                        (channel, last_seq, sim_time, json.dumps(state), time.time()))

    def load_checkpoint(self, channel: str) -> tuple[int, float, dict] | None:
        r = self.db.execute("select last_seq, sim_time, state from checkpoint where channel=?", (channel,)).fetchone()
        return (r[0], r[1], json.loads(r[2])) if r else None

    # -- incidents
    def open_incident(self, iid: str, channel: str, kind: str, t: float, evidence: dict) -> bool:
        cur = self.db.execute("insert or ignore into incident(id, channel, kind, opened_at, status, evidence) "
                              "values (?,?,?,?, 'open', ?)", (iid, channel, kind, t, json.dumps(evidence)))
        return cur.rowcount == 1

    def update_incident(self, iid: str, **kw) -> None:
        for k, v in kw.items():
            self.db.execute(f"update incident set {k}=? where id=?", (json.dumps(v) if isinstance(v, (dict, list)) else v, iid))

    def incident(self, iid: str) -> dict | None:
        r = self.db.execute("select * from incident where id=?", (iid,)).fetchone()
        if not r:
            return None
        cols = [c[0] for c in self.db.execute("select * from incident limit 0").description]
        d = dict(zip(cols, r))
        for k in ("evidence", "report"):
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def incidents(self, channel: str | None = None) -> list[dict]:
        ids = [r[0] for r in self.db.execute("select id from incident" + (" where channel=?" if channel else "") +
                                             " order by opened_at", (channel,) if channel else ()).fetchall()]
        return [self.incident(i) for i in ids]

    # -- actions (idempotent)
    def record_action(self, key: str, incident_id: str, tool: str, args: dict, at: float, result: dict, actor: str) -> bool:
        cur = self.db.execute("insert or ignore into action values (?,?,?,?,?,?,?)",
                              (key, incident_id, tool, json.dumps(args), at, json.dumps(result), actor))
        return cur.rowcount == 1

    def actions(self, incident_id: str | None = None) -> list[dict]:
        q = "select key, incident_id, tool, args, at, result, actor from action"
        rows = self.db.execute(q + (" where incident_id=? order by at" if incident_id else " order by at"),
                               (incident_id,) if incident_id else ()).fetchall()
        return [dict(key=k, incident_id=i, tool=t, args=json.loads(a), at=at, result=json.loads(r), actor=ac)
                for k, i, t, a, at, r, ac in rows]
