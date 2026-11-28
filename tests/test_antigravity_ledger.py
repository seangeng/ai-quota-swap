"""Tests for Antigravity transcript ledger scanning, Gemini 4 / xAI pricing, and live fleet stats."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from ai_quota_swap.fleet import collect_fleet_snapshot, read_antigravity_stats
from ai_quota_swap.ledger.pricing import PriceTable
from ai_quota_swap.ledger.readers import ANTIGRAVITY_ACCOUNT, parse_antigravity_line
from ai_quota_swap.ledger.scanner import ScanConfig, Scanner
from ai_quota_swap.ledger.store import LedgerStore


def test_parse_antigravity_line_and_pricing() -> None:
    raw = json.dumps({
        "step_index": 42,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-11-28T14:11:10Z",
        "model": "gemini-4-neon-high",
        "input_tokens": 4000,
        "cache_read_tokens": 400000,
        "output_tokens": 1200,
    }).encode("utf-8")
    ev = parse_antigravity_line(raw, "conv-abc")
    assert ev is not None
    assert ev.account == ANTIGRAVITY_ACCOUNT
    assert ev.session == "conv-abc"
    assert ev.model == "gemini-4-neon-high"
    assert ev.input == 4000
    assert ev.cache_read == 400000
    assert ev.output == 1200

    prices = PriceTable()
    assert prices.lookup("gemini-4-neon-high") is not None
    assert prices.lookup("gemini-4-hydrogen-tiered-high") is not None
    assert prices.lookup("grok-4") is not None
    astra = prices.lookup("gpt-6.2-astra")
    assert astra is not None and astra[1].input == 8.0 and astra[1].output == 40.0
    sol = prices.lookup("gpt-6.2-sol")
    assert sol is not None and sol[1].input == 2.0 and sol[1].output == 10.0


def test_scanner_reads_antigravity_transcripts(tmp_path: Path) -> None:
    brain = tmp_path / "antigravity" / "brain" / "sess-1" / ".system_generated" / "logs"
    brain.mkdir(parents=True)
    transcript = brain / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "hi"}) + "\n"
        + json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-28T15:00:00Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 1000,
            "cache_read_tokens": 20000,
            "output_tokens": 500,
        }) + "\n",
        encoding="utf-8",
    )
    store = LedgerStore(tmp_path / "ledger.db")
    try:
        cfg = ScanConfig(data_root=tmp_path, antigravity_roots=[tmp_path / "antigravity" / "brain"])
        stats = Scanner(store, cfg).run(("antigravity",))
        assert stats.events == 1
        rows = store.query_buckets(since_hour=0, until_hour=10**9, provider="antigravity")
        assert len(rows) == 1
        assert rows[0][0] == "antigravity"
        assert rows[0][2] == ANTIGRAVITY_ACCOUNT
        assert rows[0][3] == "gemini-4-neon-high"
    finally:
        store.close()


def test_fleet_reads_live_antigravity_and_grok_activity(tmp_path: Path) -> None:
    home = tmp_path / "home"
    agy_dir = home / ".gemini" / "antigravity"
    agy_dir.mkdir(parents=True)
    db = agy_dir / "conversation_summaries.db"
    now = time.time()
    now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE conversation_summaries "
        "(conversation_id text, status text, not_fully_idle integer, nesting_depth integer, "
        "last_modified_time text, killed integer)"
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES ('c1', 'CASCADE_RUN_STATUS_RUNNING', 1, 0, ?, 0)",
        (now_iso,),
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES ('c2', 'CASCADE_RUN_STATUS_RUNNING', 1, 1, ?, 0)",
        (now_iso,),
    )
    conn.commit()
    conn.close()

    stats = read_antigravity_stats(agy_dir, now=now)
    assert stats["available"] is True
    assert stats["activeSessions"] == 1

    grok_dir = home / ".grokbot"
    grok_dir.mkdir(parents=True)
    (grok_dir / "local-exec-daemon.json").write_text(
        json.dumps({"pid": os.getpid(), "servingAt": int(now * 1000), "inflightCount": 2}),
        encoding="utf-8",
    )

    snap = collect_fleet_snapshot(tmp_path / "data", home=home, now=now, apps_dir=None)
    assert snap["providers"]["antigravity"]["activeSessions"] == 1
    assert snap["providers"]["grok"]["activeSessions"] == 2
