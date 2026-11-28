"""Tests for multi-provider ledger ingestion (OpenCode + Gemini CLI),
``qswap codex run``, wait-vs-switch (M5), lifecycle hooks (M5), and fleet ROI."""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_quota_swap import codex_cli, fleet, hooks
from ai_quota_swap.autoswitch import (
    AllExhaustedEvent,
    AutoSwitchEngine,
    NoSwitchEvent,
    ResetEvent,
    SwitchEvent,
    TickOutcome,
)
from ai_quota_swap.codex import processes as codex_processes
from ai_quota_swap.codex.switcher import CodexSwitcher
from ai_quota_swap.ledger.pricing import PriceTable
from ai_quota_swap.ledger.readers import parse_gemini_session, parse_opencode_message
from ai_quota_swap.ledger.report import build_report
from ai_quota_swap.ledger.scanner import ScanConfig, Scanner
from ai_quota_swap.ledger.store import LedgerStore
from ai_quota_swap.settings import AutoSwitchSettings, load_hook_settings, set_setting
from ai_quota_swap.usage_store import UsageEntry


def _make_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.sig"


def _make_codex_auth(email: str, user_id: str, account_id: str, token_tag: str = "v1") -> bytes:
    claims = {
        "email": email,
        "exp": int(time.time()) + 3600,
        "https://api.openai.com/auth": {
            "chatgpt_user_id": user_id,
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "pro",
        },
        "jti": token_tag,
    }
    jwt = _make_jwt(claims)
    access_jwt = _make_jwt({**claims, "typ": "access"})
    doc = {
        "auth_mode": "chatgpt",
        "last_refresh": "2026-11-28T00:00:00Z",
        "tokens": {
            "id_token": jwt,
            "access_token": access_jwt,
            "refresh_token": f"refresh-{token_tag}",
            "account_id": account_id,
        },
    }
    return (json.dumps(doc) + "\n").encode("utf-8")


# -- Multi-provider ledger (OpenCode + Gemini CLI) -----------------------------


def test_opencode_and_gemini_ledger_scan_and_pricing(tmp_path: Path):
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    # 1. Build a synthetic opencode.db matching real schema
    oc_db = tmp_path / "opencode.db"
    conn = sqlite3.connect(oc_db)
    conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT)")
    conn.execute(
        "CREATE TABLE session_message ("
        "id TEXT PRIMARY KEY, session_id TEXT, type TEXT, time_created INTEGER, data TEXT)"
    )
    conn.execute("INSERT INTO session_v2 VALUES ('ses_1', '/tmp/proj-oc')")
    msg_data = json.dumps(
        {
            "time": {"created": now_ms, "completed": now_ms + 500},
            "model": {"id": "deepseek-v4.1-flash-abliterated", "providerID": "refuseless"},
            "tokens": {
                "input": 100_000,
                "output": 20_000,
                "reasoning": 5_000,
                "cache": {"read": 500_000, "write": 0},
            },
        }
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('msg_1', 'ses_1', 'assistant', ?, ?)",
        (now_ms, msg_data),
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('msg_user', 'ses_1', 'user', ?, '{}')",
        (now_ms,),
    )
    conn.commit()
    conn.close()

    # 2. Build a synthetic Gemini CLI chat session JSON
    gem_dir = tmp_path / "gemini_tmp" / "projhash123" / "chats"
    gem_dir.mkdir(parents=True)
    gem_file = gem_dir / "session-2026-11-28-abc.json"
    gem_file.write_text(
        json.dumps(
            {
                "sessionId": "gem-ses-1",
                "projectHash": "projhash123",
                "messages": [
                    {
                        "id": "g1",
                        "timestamp": now.isoformat().replace("+00:00", "Z"),
                        "type": "gemini",
                        "model": "google/gemini-2.5-pro-preview",
                        "tokens": {
                            "input": 200_000,
                            "output": 10_000,
                            "cached": 100_000,
                            "thoughts": 2_000,
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    store = LedgerStore(tmp_path / "ledger.db")
    try:
        cfg = ScanConfig(
            data_root=tmp_path,
            opencode_db=oc_db,
            gemini_roots=[tmp_path / "gemini_tmp"],
        )
        stats1 = Scanner(store, cfg).run(("opencode", "gemini"))
        assert stats1.events == 2

        # Re-scanning unchanged sources is a no-op (cursor hit)
        stats2 = Scanner(store, cfg).run(("opencode", "gemini"))
        assert stats2.events == 0

        today = date.today()
        report = build_report(
            store,
            since=today - timedelta(days=1),
            until=today + timedelta(days=1),
            by="provider",
            prices=PriceTable(),
        )
        by_key = {row.key: row for row in report.rows}
        assert "opencode" in by_key
        assert "gemini" in by_key
        assert by_key["opencode"].label == "OpenCode"
        assert by_key["gemini"].label == "Gemini CLI"
        assert by_key["opencode"].totals.cost > 0
        assert by_key["gemini"].totals.cost > 0
        assert report.unpriced_models == {}
    finally:
        store.close()


def test_parsers_handle_malformed_inputs():
    assert parse_opencode_message("", "s1", 1000, "{}") is None
    assert parse_opencode_message("m1", "s1", 1000, "not-json") is None
    assert parse_gemini_session(b"not-json") == []


# -- qswap codex run (M2c) -----------------------------------------------------


def test_codex_run_isolated_home_and_token_sync(tmp_path: Path, monkeypatch):
    data_root = tmp_path / "qswap"
    live_codex = tmp_path / "live_codex"
    live_codex.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(live_codex))

    live_bytes = _make_codex_auth("live@example.com", "u-live", "acct-live", "live1")
    (live_codex / "auth.json").write_bytes(live_bytes)
    (live_codex / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")

    # Seed managed account #2 in CodexSwitcher
    switcher = CodexSwitcher(data_root=data_root, configure_logging=False)
    cred_dir = switcher.backup_dir / "credentials"
    cred_dir.mkdir(parents=True, exist_ok=True)
    acct2_bytes = _make_codex_auth("alt@example.com", "u-alt", "acct-alt", "old")
    (cred_dir / "account-2.json").write_bytes(acct2_bytes)
    (switcher.backup_dir / "sequence.json").write_text(
        json.dumps(
            {
                "activeAccountNumber": 1,
                "sequence": [2],
                "accounts": {
                    "2": {
                        "email": "alt@example.com",
                        "uuid": "u-alt",
                        "organizationUuid": "acct-alt",
                        "alias": "alt",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    seen_calls: list[tuple[Path, list[str]]] = []
    refreshed_bytes = _make_codex_auth("alt@example.com", "u-alt", "acct-alt", "refreshed")

    def fake_run_codex(home: Path, args: list[str]):
        seen_calls.append((home, args))
        assert (home / "auth.json").read_bytes() == acct2_bytes
        assert (home / "config.toml").exists()
        # Simulate Codex refreshing tokens inside the isolated CODEX_HOME
        (home / "auth.json").write_bytes(refreshed_bytes)
        return codex_processes.LoginRun(0)

    monkeypatch.setattr(codex_processes, "run_codex", fake_run_codex)

    rc = switcher.run_session("alt", ["exec", "hello"])
    assert rc == 0
    assert len(seen_calls) == 1
    assert seen_calls[0][1] == ["exec", "hello"]
    # Live ~/.codex/auth.json must never be modified!
    assert (live_codex / "auth.json").read_bytes() == live_bytes
    # Refreshed tokens synced back to saved credentials!
    assert (cred_dir / "account-2.json").read_bytes() == refreshed_bytes


def test_codex_run_cli_help(capsys):
    with pytest.raises(SystemExit) as exc:
        codex_cli.dispatch(["run", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "isolated CODEX_HOME" in out
    assert "examples:" in out


# -- Wait-vs-switch (M5) & Lifecycle hooks (M5) --------------------------------


class _FakeSwitcher:
    provider_id = "claude"
    display_name = "Claude Code"
    cli_name = "claude"

    def __init__(self, backup_dir: Path, entries: dict[str, UsageEntry], active: str = "1"):
        self.backup_dir = backup_dir
        self.data_root = backup_dir
        self._entries = entries
        self._active = active
        self.switches: list[str] = []

    def current_account_number(self):
        return self._active

    def has_live_login(self):
        return True

    def switchable_account_numbers(self):
        return sorted(self._entries)

    def disabled_account_numbers(self):
        return []

    def account_kind_for(self, n):
        return "oauth"

    def account_email(self, n):
        return f"acct{n}@example.com"

    def account_identity(self, n):
        return {"email": self.account_email(n), "organizationUuid": f"org-{n}", "uuid": f"u-{n}"}

    def backfill_account_uuid(self, *a, **kw):
        pass

    def account_policies(self):
        return {}

    def read_account_credentials(self, n, email):
        return json.dumps({"claudeAiOauth": {"accessToken": f"tok-{n}", "expiresAt": int((time.time() + 7200) * 1000)}})

    def credential_expires_at_ms(self, creds):
        return int((time.time() + 7200) * 1000)

    def credential_fingerprint(self, creds):
        return "fp"

    def live_session_pids_for(self, n, email):
        return []

    def consume_backup_grant(self, n, email, snap):
        raise AssertionError("not expected")

    def usage_entries_by_account(self, fetch=None, *, scheduled=False):
        return dict(self._entries)

    def refresh_usage(self, nums):
        return dict(self._entries)

    def claim_usage_reset(self, *a, **kw):
        raise AssertionError("not expected")

    def switch_to(self, identifier, json_output=False, **kw):
        old = self._active
        self._active = str(identifier)
        self.switches.append(self._active)
        return {
            "switched": True,
            "from": {"number": int(old), "email": self.account_email(old)},
            "to": {"number": int(identifier), "email": self.account_email(str(identifier))},
            "warnings": [],
        }

    def set_poll_policy_inputs(self, *a, **kw):
        pass

    def clear_poll_policy_inputs(self):
        pass

    def reset_settings(self):
        from ai_quota_swap.settings import ResetSettings

        return ResetSettings(enabled=False, auto="off")


def test_wait_vs_switch_holds_for_imminent_reset_when_alternate_tight(tmp_path: Path):
    now = 1_800_000_000.0
    reset_iso = datetime.fromtimestamp(now + 12 * 60, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    far_iso = datetime.fromtimestamp(now + 4 * 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    entries = {
        "1": UsageEntry(
            last_good={"five_hour": {"pct": 95.0, "resets_at": reset_iso}, "seven_day": {"pct": 40.0, "resets_at": far_iso}},
            fetched_at=now,
            age_s=0.0,
            last_attempt_at=now,
        ),
        "2": UsageEntry(
            # Below threshold (88 < 90) so normally eligible, but only 12% headroom (< 20%)
            last_good={"five_hour": {"pct": 88.0, "resets_at": far_iso}, "seven_day": {"pct": 40.0, "resets_at": far_iso}},
            fetched_at=now,
            age_s=0.0,
            last_attempt_at=now,
        ),
    }
    sw = _FakeSwitcher(tmp_path, entries, active="1")
    events = []
    engine = AutoSwitchEngine(
        sw,
        AutoSwitchSettings(
            threshold=90.0,
            hysteresis_pct=5.0,
            wait_minutes=20.0,
            wait_min_headroom_pct=20.0,
            settings_root=str(tmp_path),
        ),
        on_event=events.append,
        clock=lambda: now,
    )
    outcome = engine.tick()
    assert outcome is TickOutcome.NO_ACTION
    assert sw.switches == []
    assert any(isinstance(e, NoSwitchEvent) and e.reason == "wait-for-reset" for e in events)


def test_lifecycle_hooks_fire_and_respect_dry_run(tmp_path: Path):
    marker = tmp_path / "hook.log"
    set_setting(
        tmp_path,
        "hooks.onSwitch",
        f'python3 -c "import os; open({str(marker)!r}, \'a\').write(os.environ[\'QSWAP_HOOK_EVENT\'] + \':\' + os.environ[\'QSWAP_TO_ACCOUNT\'] + \'\\n\')"',
    )
    set_setting(
        tmp_path,
        "hooks.onLimit",
        f'python3 -c "import os; open({str(marker)!r}, \'a\').write(os.environ[\'QSWAP_HOOK_EVENT\'] + \'\\n\')"',
    )
    set_setting(
        tmp_path,
        "hooks.onReset",
        f'python3 -c "import os; open({str(marker)!r}, \'a\').write(os.environ[\'QSWAP_HOOK_EVENT\'] + \':\' + os.environ[\'QSWAP_GRANT\'] + \'\\n\')"',
    )
    loaded = load_hook_settings(tmp_path)
    assert loaded.on_switch and loaded.on_limit and loaded.on_reset

    sw = _FakeSwitcher(tmp_path, {}, active="1")
    engine = AutoSwitchEngine(
        sw,
        AutoSwitchSettings(settings_root=str(tmp_path)),
        on_event=lambda _e: None,
        dry_run=False,
    )
    engine._sync_hooks = True

    engine._emit(
        SwitchEvent(
            trigger="proactive",
            from_ref={"number": 1},
            to_ref={"number": 2},
            dry_run=False,
        )
    )
    engine._emit(AllExhaustedEvent(earliest_reset_at="2026-11-28T12:00:00Z"))
    engine._emit(ResetEvent(account={"number": 1}, plan={"kind": "five_hour"}, dry_run=False))
    assert marker.read_text(encoding="utf-8").splitlines() == [
        "on_switch:2",
        "on_limit",
        "on_reset:five_hour",
    ]

    # Dry-run never fires hooks
    marker.unlink()
    dry_engine = AutoSwitchEngine(
        sw,
        AutoSwitchSettings(settings_root=str(tmp_path)),
        on_event=lambda _e: None,
        dry_run=True,
    )
    dry_engine._sync_hooks = True
    dry_engine._emit(SwitchEvent(trigger="proactive", from_ref={"number": 1}, to_ref={"number": 2}, dry_run=True))
    assert not marker.exists()

    # Failing hook never raises
    assert hooks.run_hook("exit 7", "on_switch", {"provider": "claude"}) is False


# -- Fleet ROI -----------------------------------------------------------------


def test_fleet_snapshot_roi_and_no_opencode_double_count(tmp_path: Path):
    data_root = tmp_path / "qswap"
    data_root.mkdir()
    (data_root / "sequence.json").write_text(
        json.dumps(
            {
                "activeAccountNumber": 1,
                "sequence": [1, 2],
                "accounts": {
                    "1": {"email": "a@example.com", "kind": "oauth"},
                    "2": {"email": "b@example.com", "kind": "oauth"},
                },
            }
        ),
        encoding="utf-8",
    )
    (data_root / "cache").mkdir()
    (data_root / "cache" / "usage.json").write_text(
        json.dumps(
            {
                "accounts": {
                    "1": {"last_good": {"five_hour": {"pct": 20.0}, "seven_day": {"pct": 30.0}}},
                    "2": {"last_good": {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 20.0}}},
                }
            }
        ),
        encoding="utf-8",
    )

    class _Cost:
        today = 100.0
        week = 700.0

    snap = fleet.collect_fleet_snapshot(
        data_root,
        home=tmp_path / "empty_home",
        cost_summary=_Cost(),
        apps_dir=None,
    )
    roi = snap["roi"]
    assert roi["monthlyPlanUsd"] == 400.0  # 2 Claude subs * $200
    assert roi["projectedMonthlyUsd"] == 3000.0  # $700 * 30 / 7
    assert roi["multiplier"] == 7.5
    text = fleet.format_where_text(snap)
    assert "ROI 7.5x on $400/mo" in text
