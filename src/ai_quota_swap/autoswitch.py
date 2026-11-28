"""Auto-switch engine: poll usage, switch accounts before they hit rate limits.

``AutoSwitchEngine`` is UI-agnostic — no printing, no argparse, no TUI
imports. It composes a :class:`ClaudeAccountSwitcher`, evaluates a threshold
policy each :meth:`~AutoSwitchEngine.tick`, and reports everything through
typed events handed to an ``on_event`` callback; the CLI renders them as
human lines or JSONL, and any future frontend (TUI dashboard, menubar) can
consume the same stream.

Policy in one paragraph: when any of the active account's usage windows (5h,
7d, and the per-model windows named by ``settings.model``) reaches its own
switch line — that account's **effective threshold** (its per-account
override where one is set, otherwise ``settings.threshold``), or
``settings.weekly_threshold`` for the windows that reset weekly once that is
set — switch to the candidate with the most headroom measured against its
own lines (see ``lines.py``; with one line it is plain ``100 - max pct``) —
proactively, so the old account is
still valid while a running Claude Code picks the new one up (this is what
makes the macOS ~30s Keychain cache latency harmless). Candidates must sit
below every one of their lines and beat the active account by
``hysteresis_pct`` points so two accounts hovering at a line never
ping-pong, and a ``cooldown_seconds`` floor bounds the switch rate (bypassed
only when the active account is hard at its limit). Physical questions —
exhausted, at its limit, when does quota return — read the raw percentages. Before
activation the target's token is *freshened* (refreshed if it expires within
10 minutes — twice Claude Code's refresh buffer, so a running Claude Code's
under-lock re-read sees a fresh token and aborts its own refresh); a target
whose refresh token is dead gets quarantined instead of activated. When the
active account's own usage becomes unreadable for ``unhealthy_ticks``
consecutive ticks, the engine fails over to any healthy candidate.

Cooldown and quarantine persist in ``<switcher.backup_dir>/autoswitch_state.json``
(so cron-driven ``qswap auto --once`` ticks behave across processes), mutated
read-modify-write under a dedicated file lock. Each provider's switcher has its
own ``backup_dir`` (Codex: ``<data root>/codex``), so cooldown, quarantine,
health counters and the daily reset brake are per provider.
"""

from __future__ import annotations

import contextlib
import enum
import json
import logging
import math
import random
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

from ai_quota_swap import oauth, poll_policy
from ai_quota_swap.exceptions import (
    CredentialFormatError,
    KeyHelperUnavailableError,
    ProviderError,
    RetryableSwitchError,
    SessionsRunningError,
    SwitchError,
)
from ai_quota_swap.json_output import (
    SCHEMA_VERSION,
    USAGE_API_KEY,
    USAGE_FOREIGN_CREDENTIAL,
    USAGE_KEYCHAIN_UNAVAILABLE,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
)
from ai_quota_swap.lines import BindingWindow, binding_window, window_line
from ai_quota_swap.locking import FileLock
from ai_quota_swap.models import AccountPolicy
from ai_quota_swap.poll_policy import (
    ESCALATION_MARGIN_PCT,
    RESET_SLACK_S,
    binding_pct,
)
from ai_quota_swap.settings import (
    AutoSwitchSettings,
    atomic_write_json,
    load_hook_settings,
    parse_model_names,
)
from ai_quota_swap.switcher import ClaudeAccountSwitcher
from ai_quota_swap.usage_store import STALE_OK_S, due_candidate, plan_oversleeps_interval

STATE_FILENAME = "autoswitch_state.json"
STATE_SCHEMA_VERSION = 1

_logger = logging.getLogger("ai-quota-swap")

# Systemic freshen refusals, MOST ACTIONABLE FIRST. Deterministic conditions
# that every candidate hits identically, so the tick reports one of them —
# and the order decides which, because reporting the wrong one is how a cause
# needing a human hides behind one that clears itself. store-unmirrored and
# invalid_client stay until somebody unsets an env var or fixes a client
# registration, and stash-unreadable until they unlock a keychain, fix a mode,
# or purge the row; consume-busy is gone by the next pass. stash-unreadable is
# the one that is per-SLOT rather than global, which costs nothing here: this
# message is only ever emitted when NO candidate freshened, so naming the real
# cause of the only slot that had one beats "(network?)".
_SYSTEMIC_MESSAGES = {
    "store-unmirrored": "CLAUDE_SECURESTORAGE_CONFIG_DIR is set — unset it or "
                        "run qswap from a normal shell",
    "invalid_client": "qswap's OAuth client was rejected — systemic, not this "
                      "account",
    "stash-unreadable": "a stashed successor is unreadable — unlock the "
                        "keychain or fix the file, then retry; "
                        "`qswap unclaimed` inspects it",
    "consume-busy": "another qswap surface holds the slot — retries next pass",
}
# Insertion order IS the precedence order, so the remedy and its rank cannot
# drift apart.
_SYSTEMIC_STATUSES = tuple(_SYSTEMIC_MESSAGES)

# Freshen targets whose access token expires within this window: twice Claude
# Code's own 5-minute refresh buffer, so its post-lock "abort refresh if not
# expired" re-read holds with margin after our swap.
FRESHEN_BUFFER_MS = 10 * 60 * 1000

# Sleep caps around a known quota reset (RESET_SLACK_S lives in poll_policy
# with the rest of the cadence numbers). Recheck at the exhausted-account poll
# cadence: providers can grant quota before the previously reported reset, and
# a long engine sleep must not suppress the fetch that discovers it.
MAX_SLEEP_S = poll_policy.EXHAUSTED_INTERVAL_S
NO_RESET_FALLBACK_S = 300.0

# Idle-hold cap (elapsed, not ticks — the hold itself slows the cadence to
# NO_RESET_FALLBACK_S): an owned-and-expired token normally means Claude Code
# is idle and will self-heal on next use, but a *dead* refresh token with an
# active user would look identical forever, so after this long the engine
# falls back to normal unhealthy counting. Time offline does not count
# toward it (see below).
IDLE_HOLD_MAX_S = 30 * 60.0

# Offline (docs/auto-switch.md, "When something fails"). A check is offline
# when no usage read succeeded and one failed without an answer from the
# server (``oauth.NETWORK_ERRORS``), or, when no read said either way, when
# the usage host does not take a TCP connection. While offline the engine
# counts nothing toward failover, lets no idle hold run into its cap, and
# says so in a no-switch event; the log gets one line when an episode starts
# and one when it ends, and each account's repeated failure lines are held
# back meanwhile (``RepeatFailureFilter``).
#
# The reachability check: a TCP connect with this timeout, its answer reused
# for REACHABILITY_TTL_S. That is a little under the default 60 s interval,
# so each check of an offline episode asks once, and a faster interval asks
# no more than about once a minute.
REACHABILITY_TIMEOUT_S = 3.0
REACHABILITY_TTL_S = 55.0
# The per-account failure backoff (usage_store: 30 s doubling to 600 s)
# already keeps an account from being read more than about once a minute
# while offline; once it reaches its cap it would also hold the first read
# after the network returns for up to ten minutes. So when the host answers
# again during an episode, a read still in that backoff is let through now,
# provided its last attempt is at least this old: recovery within about a
# minute, and no account tried more often than about once a minute however
# short the check interval. Under 60 s so that the interval's jitter (±10%)
# cannot make a read that failed one check ago wait for a second check.
OFFLINE_RETRY_S = 50.0
# A held-back failure line filter that its engine stopped touching (an
# engine dropped without stop()) lets every line through after this long.
QUIET_STALE_S = 30 * 60.0
# When no read was due, a read that worked this recently outranks a
# reachability check that says the host is down: the check is a TCP connect,
# a read is the real thing. As long as such a reading counts for decisions.
RECENT_READ_S = STALE_OK_S
# An open offline record (and a count of suspect checks) is stamped again at
# least this often; one not stamped for twice the idle-hold cap is dropped
# when an engine loads it, as the health counters are, so a restart days
# later never reads "back online after 7d".
RECORD_TOUCH_S = 10 * 60.0

# Saved logins end (``refreshTokenExpiresAt``; autoswitch.watchLoginExpiry).
# Whether the server holds to that date exactly is not known, so both rules
# are preferences, never exclusions.
#
# Choosing: a candidate whose login ends within this, or has passed its end
# date, ranks behind every candidate whose login does not, in every strategy
# (a layer above the strategy's own order). It is still chosen when nothing
# else qualifies. Two hours leaves the user a working session on the account
# and time to renew it.
LOGIN_ENDING_S = 2 * 3600.0
# Leaving: in this window before its login's end date the active account is
# left for a candidate with room whose login is not ending (trigger
# ``login-expiry``); when there is none, the check does what usage alone
# would. A date already passed is not in the window: saved dates go stale on
# logins that keep working, and a login that really stopped is failover's.
# A move by choice (at the line, to a sooner reset, to a higher tier) never
# lands on a login inside this window: the next check would leave it again,
# which is how two accounts would ping-pong. Fifteen minutes leaves the move
# time to wait out a default cooldown.
LOGIN_LEAVE_S = 15 * 60.0

# Margin on the reset axis for the no-return bar's release
# (`_left_account_recovered`): the account we left counts as recovered only
# once its binding reset has moved at least this much nearer. Five minutes is
# comfortably longer than one poll cycle, so measurement jitter on a reset
# timestamp cannot release the bar.
RECOVERY_HYSTERESIS_S = 300.0

# How near a peer's binding reset must be for the failover release in
# `_left_account_recovered` to trust it when the active's own reset reads
# unknown. A 5h window can be up to 5h from resetting, so 4h keeps most of a
# five-hour cycle inside it.
RECOVERY_HORIZON_S = 4 * 3600.0

# Anti-flap margin when every account is over its own switch lines, as a
# RATIO rather than percentage points: strictly-more is no margin at all — one
# point moves the engine, the target burns it back, and it ping-pongs. The cap
# below lets the reverse margin reopen after ordinary burn, so the no-return
# bar (`_no_return_account`), not this ratio, keeps the move one-way.
#
# CAPPED at SPENT_HEADROOM_PCT points (`_all_above_margin_met`). Uncapped, the
# ratio's margin grows with the active's headroom, so with the threshold at 80
# an active holding 10 points refused a peer holding 19: the engine stayed at
# 90% while an 81% account sat idle, and both lie above the line, where the
# only question left is which account has the most room. Below the cap the
# ratio is the smaller margin and still decides.
HORIZON_HEADROOM_RATIO = 2.0

# A headroom edge smaller than this is noise: a point is under ten minutes of
# work, less than two poll intervals. It caps the anti-flap margin above, and
# the no-return bar's release asks the account we left to have gained at least
# this much.
SPENT_HEADROOM_PCT = 3.0
# While an API key with a budget or credit is active, the engine scans the
# ledger this often, so its spend figure stays well inside
# api_spend.SPEND_FRESH_S (20 minutes) when nothing else scans.
SPEND_SCAN_INTERVAL_S = 5 * 60.0
# Before entering a key it scans again unless a scan ran this recently.
SPEND_SCAN_MIN_GAP_S = 60.0
# With each of those scans the engine reads a key's spend again, and for a key
# linked to an organization it accepts Anthropic's answer only this fresh
# (admin_api.CACHE_TTL_S applies to the other readers): so while such a key
# is active or about to be entered its figure is read at least every
# SPEND_SCAN_INTERVAL_S (decision EM2).
ADMIN_REFRESH_S = SPEND_SCAN_MIN_GAP_S
# The way back from a key the engine entered: a subscription is a target
# only with at least this many points of room in every window it is judged
# by (and under its own lines), and only once the engine's cooldown has run
# since the key was entered. Without the margin a subscription a sliver
# under its line takes every session back, crosses the line on its first
# requests and sends them onto the key again. Leaving at the budget, the
# credit or spend-unknown ignores both.
RETURN_ROOM_PCT = 5.0


def _all_above_margin_met(candidate_headroom: float, active_headroom: float) -> bool:
    """Does a candidate beat the active by enough to move, every account over
    its own switch lines?

    The margin is ``HORIZON_HEADROOM_RATIO`` times the active's headroom, capped
    at ``SPENT_HEADROOM_PCT`` points. Either alone fails a measured case:

        no margin       active 5 pts, peer 6: moves, burns the point back,
                        and moves again (four switches in 35 minutes)
        ratio alone     active 10 pts, peer 19: holds a 90% account while an
                        81% one sits idle

    Both sides are RAW headroom (``100 - max pct``), never line headroom: past
    its lines an account's line headroom is its room rescaled by how much room
    its line reserved, and a ratio against a line every account has already
    crossed measures the policy, not the quota (the reason the ratio and
    ``SPENT_HEADROOM_PCT`` stay raw everywhere else).

    The cap leaves the move one-way: the return leg is the no-return bar's call
    (`_no_return_account`), and burn on the new active opens that bar only once
    the active is down to a sliver (`_left_account_recovered`).

    The no-return bar's release (`_no_return_account`) reuses this margin in
    every regime, so a recovered account that clears it is never still barred.
    """
    required = min(
        active_headroom * HORIZON_HEADROOM_RATIO,
        active_headroom + SPENT_HEADROOM_PCT,
    )
    return candidate_headroom >= required


# Adaptive scheduling: the baseline request volume is O(1) per tick — the
# active account plus ONE due candidate (stalest data first) — instead of
# every account in parallel, and the per-account cadence itself (movement,
# threshold distance, urgent mode, 429 recovery) lives in poll_policy, is
# persisted in the usage store by whichever collector fetched, and is shared
# by every surface. The engine escalates to a full candidate refresh only
# when a switch could actually be near: one of the active account's windows
# within ESCALATION_MARGIN_PCT of its own switch line, or active usage unknown
# (failover needs fresh candidate data). The consume-first trigger can fire outside
# that escalation band; there it decides provisionally on the stored
# snapshot and escalates at commit time, when a switch would actually fire
# (the two-phase commit in _tick_inner).


def _number(value: object) -> float | None:
    """``value`` as a float when it is a real number (not a bool), else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _iso_at(epoch: float) -> str:
    """``2026-11-23T02:14:00Z`` for an epoch."""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# -- the network ------------------------------------------------------------


def _https_proxy_for(host: str) -> tuple[str, int] | None:
    """The proxy an HTTPS request to ``host`` would go through, as
    ``(host, port)``, or None: with a proxy configured, the proxy is what
    has to take the connection."""
    try:
        url = urllib.request.getproxies().get("https")
        if not url or urllib.request.proxy_bypass(host):
            return None
        parts = urllib.parse.urlsplit(url if "://" in url else f"http://{url}")
        if not parts.hostname:
            return None
        return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except Exception:  # an odd proxy setting: check the host itself
        return None


def host_unreachable(host: str, port: int = 443) -> str | None:
    """None when ``host`` takes a TCP connection within
    ``REACHABILITY_TIMEOUT_S``, else what failed, in the words the log uses
    for a failed read (``network (dns)``, ``timeout``).

    The seam the engine's reachability check goes through, looked up at
    call time: tests replace it (``tests/conftest.py`` answers "reachable"
    unless a test says otherwise), so no test opens a socket to anything but
    loopback. Through a configured HTTPS proxy, the proxy is what is checked.
    The whole check is bounded, the name lookup included, which a socket
    timeout does not cover: it runs on a daemon thread the caller waits for
    at most ``REACHABILITY_TIMEOUT_S``.
    """
    answer: list[str | None] = []

    def connect() -> None:
        try:
            target = _https_proxy_for(host) or (host, port)
            with socket.create_connection(target, timeout=REACHABILITY_TIMEOUT_S):
                answer.append(None)
        except OSError as e:
            # The same words as a read that failed this way (oauth wraps the
            # socket error the way urllib does).
            answer.append(oauth.usage_error_detail(urllib.error.URLError(e)))
        except Exception as e:  # noqa: BLE001 - an answer, never a raise
            answer.append(type(e).__name__)

    worker = threading.Thread(target=connect, name="qswap-reachability", daemon=True)
    worker.start()
    worker.join(REACHABILITY_TIMEOUT_S)
    return answer[0] if answer else "timeout"


class RepeatFailureFilter(logging.Filter):
    """While an offline episode is open: each account's first usage-fetch
    failure line for want of a network is written, and its repeats are
    counted, not written.

    Installed on the ``ai-quota-swap`` logger by the engine that opened the
    episode and removed when it ends (or the engine stops). It acts only on
    lines tagged ``oauth.FAILURE_LINE`` for its own provider whose kind is a
    network failure; every other line passes, so the first 429 after an
    outage is written. Accounts in ``logged`` already had their line. One
    its engine stopped touching for ``QUIET_STALE_S`` lets everything through,
    so a dropped engine never silences the log for good. Thread-safe: the
    collector logs from its worker threads.
    """

    def __init__(self, provider: str, logged: Collection[str] = ()) -> None:
        super().__init__()
        self.provider = provider
        self.logged = {str(n) for n in logged}
        self.held = 0
        self._lock = threading.Lock()
        self._touched = time.monotonic()

    def touch(self) -> None:
        self._touched = time.monotonic()

    def filter(self, record: logging.LogRecord) -> bool:
        tag = getattr(record, oauth.FAILURE_LINE, None)
        if (
            not isinstance(tag, tuple) or len(tag) != 3 or tag[0] != self.provider
            or tag[2] not in oauth.NETWORK_ERRORS
        ):
            return True
        with self._lock:
            if time.monotonic() - self._touched > QUIET_STALE_S:
                return True
            if tag[1] in self.logged:
                self.held += 1
                return False
            self.logged.add(tag[1])
            return True


# Failure kinds that carry the server's own answer, which a machine without a
# network cannot get: proof the network works, whatever the account's state.
# (A refused grant is not here: the collector turns it into the "re-login
# needed" state, which no read observation counts.)
_ANSWERED_ERRORS = frozenset({"bad-response", "invalid_client"})

# Answers that refuse the login itself, as opposed to a busy or broken server:
# what a login past its end date gets. HTTP 400 counts only as a refresh's
# answer (the token endpoint refusing the grant).
_AUTH_ERRORS = frozenset({"http-401", "http-403", "invalid_grant", "no_refresh_token"})


def _auth_refusal(kind: str | None, detail: str | None) -> bool:
    if kind in _AUTH_ERRORS:
        return True
    return kind == "refresh-failed" and detail in ("http-400", "http-401", "http-403")


def _fresh_record(record: Mapping, now: float) -> bool:
    """Whether a stored offline record was stamped within ``2 *
    IDLE_HOLD_MAX_S`` (``at``); one without a stamp is not."""
    at = _number(record.get("at"))
    return at is not None and 0 <= now - at <= 2 * IDLE_HOLD_MAX_S


def _server_answered(kind: str | None, detail: str | None) -> bool:
    return any(
        word.startswith("http-") or word in _ANSWERED_ERRORS
        for word in (kind, detail) if word
    )


def pct_label(value: float) -> str:
    """A percentage for display, as configured: 85.555555 stays itself
    (never a rounded "85.5556") and 99.9 never becomes a lying "100" the
    way ``.0f`` renders it. Ten significant digits still absorb IEEE float
    noise (~15th digit) in computed utilizations (100.0 - headroom).
    Displayed comparisons must format BOTH sides with this helper — mixing
    formatters can render an impossible "85.5556% < 85.555555%"."""
    return f"{value:.10g}"


def _below_line_detail(
    binding: BindingWindow | None, active_headroom: float, threshold: float
) -> str:
    """The below-threshold hold, quoting the comparison the engine made: the
    binding window's own pct against its own line ("7d 93% < 97%"), so the
    detail cannot read as a contradiction once the lines differ. The
    account-wide form is only for an account with no readable window, which
    a readable headroom rules out."""
    if binding is None:
        return f"{pct_label(100.0 - active_headroom)}% < {pct_label(threshold)}%"
    return f"{binding.label} {pct_label(binding.pct)}% < {pct_label(binding.line)}%"


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def _human_only(default=None, *, factory=None):
    """A field for human text only: never in ``to_json()``, never compared
    (an event built by hand still equals the engine's), never in ``repr``."""
    if factory is not None:
        return field(default_factory=factory, kw_only=True, compare=False, repr=False)
    return field(default=default, kw_only=True, compare=False, repr=False)


@dataclass(frozen=True)
class AccountView:
    """How the engine saw one account on one tick, for human text only
    (``autolog``); never part of any ``to_json()``.

    ``state`` is one of:

    - ``"ok"``: a reading the engine decides on (``windows``; ``age_s`` when
      it is older than ``STALE_OK_S`` but still trusted);
    - ``"stale"``: only a reading too old to decide on (``windows``,
      ``age_s``, ``error`` the fetch error since);
    - ``"unavailable"``: no reading; ``error`` is the last fetch error;
    - ``"not-read"``: never read;
    - ``"needs-relogin"``: set aside until its owner logs in again
      (``set_aside`` is the engine's reason) or its login was refused;
    - ``"sentinel"``: another provider state (``sentinel``);
    - ``"api-key"``: an API-key account (``used``: the engine may land on it
      as a last resort; ``key_hold``: why it would not this tick, as
      ``key_entry_hold`` names it or the limit that is reached, with
      ``latched-`` before a latched one);
    - ``"disabled"``: held out of rotation by its owner;
    - ``"no-login"``: no saved login to switch to;
    - ``"standing-by"``: a backup token whose login works, never read
      (docs/design/backup-token.md).

    ``line`` / ``weekly_line`` are its switch lines this tick.
    ``backup_for`` is a backup token's login (``#3 work``); ``covered_by``
    the backup token of a login, for the words of one that needs re-login.
    """

    number: str
    email: str = ""
    alias: str = ""
    state: str = "ok"
    windows: tuple[tuple[str, float], ...] = ()
    line: float | None = None
    weekly_line: float | None = None
    age_s: float | None = None
    error: str | None = None
    set_aside: str | None = None
    sentinel: str | None = None
    used: bool = False
    key_hold: str | None = None
    backup_for: str = ""
    covered_by: str = ""


@dataclass(frozen=True)
class EventContext:
    """What an event's human text needs beyond its JSON: the provider, the
    accounts' aliases, and how the engine saw every account on the tick that
    emitted it. Attached by the engine to every event (``context``); never
    part of ``to_json()``."""

    provider: str = "claude"
    names: Mapping[str, str] = field(default_factory=dict)  # account number -> alias
    accounts: tuple[AccountView, ...] = ()
    active: str | None = None  # the active account's number on that tick


@dataclass(frozen=True)
class AutoSwitchEvent:
    """Base event. ``to_json()`` payloads are additive: consumers must ignore
    unknown ``event`` kinds and unknown fields.

    ``human()`` is one self-contained sentence (the menu bar shows it as a
    notification, the dashboard as a log line); its words live in
    :mod:`ai_quota_swap.autolog`. ``context`` and every other field marked
    human-only feed that text and are never serialized."""

    kind: ClassVar[str] = "event"
    ts: str = field(default_factory=_now_iso, kw_only=True)
    context: EventContext | None = _human_only()

    def _fields(self) -> dict:
        return {}

    def to_json(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "event": self.kind,
            "ts": self.ts,
            **self._fields(),
        }

    def human(self) -> str:  # pragma: no cover - overridden
        return self.kind


@dataclass(frozen=True)
class PollEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "poll"
    active: dict | None  # account_ref shape, or None
    headroom: dict[str, float | None]  # account number → headroom pct (None=unknown)
    threshold: float
    # account number → last fetch-error cause ("http-429", "timeout", ...) for
    # accounts whose usage is unknown this tick. Additive field.
    fetch_errors: dict[str, str] = field(default_factory=dict)
    # account number → ordered window label → utilization pct ("5h", "7d",
    # then scoped model display names). Additive field: the binding pct alone
    # (e.g. "89%") hides which window binds — #115 was reported off that
    # ambiguity.
    windows: dict[str, dict[str, float]] = field(default_factory=dict)
    # The switch line of the weekly windows (7d and per-model) when one is
    # configured; ``threshold`` stays the 5h window's. Additive field, emitted
    # only when set. Every pct above stays RAW: the lines are applied where
    # the engine compares, never to the numbers it logs.
    weekly_threshold: float | None = None

    def _fields(self) -> dict:
        fields = {
            "active": self.active,
            "headroomPct": self.headroom,
            "threshold": self.threshold,
        }
        if self.fetch_errors:
            fields["fetchErrors"] = self.fetch_errors
        if self.windows:
            fields["windowsPct"] = self.windows
        if self.weekly_threshold is not None:
            fields["weeklyThreshold"] = self.weekly_threshold
        return fields

    def human(self) -> str:
        """``#1 personal at 5h 86% (switch at 90%); others: #2 work at 5h
        12% · 7d 21%; …``. The active account's binding window is named and
        quoted against ITS line (the engine's trigger rule): a bare pct hid
        which window bound (#115), and "93% (switch at 85%)" reads as a
        contradiction once the weekly window has a line of its own."""
        from ai_quota_swap import autolog

        return autolog.poll_sentence(self)


@dataclass(frozen=True)
class SwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "switch"
    # "proactive" | "at-limit" | "failover" | "consume-first" | "priority" |
    # "key-return" (a key the engine entered is left: a subscription has room)
    # | "login-expiry" (the active account's saved login is about to end)
    trigger: str
    from_ref: dict | None
    to_ref: dict | None
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False
    # Human-only: what the reason words quote. ``binding`` is the active
    # account's binding window when the engine decided ("5h reached 91%");
    # ``over_budget`` an API-key account at its budget; ``priority_up``
    # whether the target outranks the active (False: same tier, sooner
    # weekly reset).
    binding: BindingWindow | None = _human_only()
    over_budget: bool = _human_only(False)
    priority_up: bool | None = _human_only()
    # Leaving an API key: why it is at its limit (``budget``, ``credit-spent``,
    # ``credit-expired``), and whether no subscription had room so the switch
    # went back to the account underneath.
    limit_reason: str | None = _human_only()
    back_underneath: bool = _human_only(False)
    # Entering a key while subscriptions hold usable resets the planner kept
    # (decision EM4): one line per account, with the reason and the command
    # that spends it ("#1 personal holds 1 weekly reset auto mode keeps (its
    # 7d window refills in 9h); to spend it instead: qswap reset 1"). The
    # same in JSON: ``resets_kept`` (``resetsKept``), one entry per account.
    reset_notes: tuple[str, ...] = _human_only(default=())
    resets_kept: tuple[dict, ...] = ()
    # Where the figure behind ``limit_reason`` came from (``ledger``: an
    # estimate, said so).
    limit_source: str | None = _human_only()
    # At the limit, a subscription taken instead of an API key (decision
    # EM9), and its binding window, which may be over its own switch line.
    before_key: bool = _human_only(False)
    target_binding: BindingWindow | None = _human_only()
    # Leaving a key at spend-unknown because the ledger scan could not cover
    # the period (decision EM3): that scan's ``spendScan`` record.
    scan_failure: dict | None = _human_only()
    # A dry run moving to a key on this machine's figure, which a real run
    # measures first and may then not move (decision EM6).
    measures_first: bool = _human_only(False)
    # login-expiry: when the login of the account left ends (epoch seconds),
    # and how long that was from the decision, on the engine's clock.
    login_ends_at: float | None = _human_only()
    login_left_s: float | None = _human_only()

    def _fields(self) -> dict:
        fields = {
            "trigger": self.trigger,
            "from": self.from_ref,
            "to": self.to_ref,
            "warnings": self.warnings,
            "dryRun": self.dry_run,
        }
        if self.resets_kept:
            # Additive: usable resets auto mode keeps while it moves to a key.
            fields["resetsKept"] = [dict(entry) for entry in self.resets_kept]
        return fields

    def human(self) -> str:
        """``Switched #1 personal → #2 work · 5h reached 91%``."""
        from ai_quota_swap import autolog

        return autolog.switch_sentence(self)


@dataclass(frozen=True)
class NoSwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "no-switch"
    reason: str
    detail: str = ""
    # Human-only facts behind ``reason``: the active account's binding window
    # (below-threshold), the account that could not be re-read (stale-usage),
    # and the cooldown still to run (cooldown). The accounts behind a blocked
    # tick are in ``context.accounts``.
    binding: BindingWindow | None = _human_only()
    account: str | None = _human_only()
    wait_s: float | None = _human_only()
    # api-key-sessions: how many Claude Code sessions ran on the shared login,
    # and the session records that could not be read.
    sessions: int | None = _human_only()
    records: tuple[str, ...] = _human_only(default=())
    # stuck-on-key: why the key is at its limit, and a subscription the user
    # can leave it for by hand.
    limit_reason: str | None = _human_only()
    way_off: str | None = _human_only()
    # A dry run's hold, whose figure may be older than a real run's (EM6).
    dry_run: bool = _human_only(False)
    # spend-unknown because the ledger scan could not cover the period: that
    # scan's ``spendScan`` record (decision EM3).
    scan_failure: dict | None = _human_only()
    # reset-ahead (resets.beforeSwitch): the kind of the active account's own
    # reset ("weekly reset") and the resets.threshold it is spent at.
    reset_noun: str | None = _human_only()
    reset_line: float | None = _human_only()
    # offline: when the episode began (ISO), and what the reads said
    # (``network (dns)``).
    since: str | None = _human_only()
    cause: str | None = _human_only()
    # login-ending: when the active account's login ends (epoch seconds),
    # and how long that is from the decision, on the engine's clock.
    login_ends_at: float | None = _human_only()
    login_left_s: float | None = _human_only()

    def _fields(self) -> dict:
        return {"reason": self.reason, "detail": self.detail}

    def human(self) -> str:
        """Why the engine stayed, in words; a blocked tick names each other
        account's reason and the next step."""
        from ai_quota_swap import autolog

        return autolog.no_switch_sentence(self)


def _api_key_sessions_event(
    number: str, sessions: int, records: tuple[str, ...] | list[str] = (),
) -> NoSwitchEvent:
    """The engine stayed rather than land on the API-key account ``number``
    while ``sessions`` Claude Code sessions run on the shared login;
    ``records`` are the session records that could not be read."""
    if sessions > 0:
        detail = (
            f"account {number} is an API-key account and {sessions} running "
            "sessions could not follow"
        )
    else:
        detail = (
            f"account {number} is an API-key account and running sessions "
            "could not be counted"
        )
    return NoSwitchEvent(
        reason="api-key-sessions",
        detail=detail,
        account=str(number),
        sessions=sessions,
        records=tuple(str(r) for r in records),
    )


@dataclass(frozen=True)
class QuarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-quarantined"
    number: str
    email: str
    reason: str
    # The provider's own recovery step for the human line (not in JSON).
    # Empty: Claude Code's, logging in to it again and re-adding it.
    recover: str = ""

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        """``#4 side needs re-login: its saved login was refused. Log in to
        it in Claude Code (/login), then run: qswap add``."""
        from ai_quota_swap import autolog

        return autolog.quarantine_sentence(self)


@dataclass(frozen=True)
class UnquarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-unquarantined"
    number: str
    email: str
    reason: str = "credentials-replaced"

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        """``#4 side is back in rotation (login replaced)``."""
        from ai_quota_swap import autolog

        return autolog.unquarantine_sentence(self)


@dataclass(frozen=True)
class AllExhaustedEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "all-exhausted"
    earliest_reset_at: str | None

    def _fields(self) -> dict:
        return {"earliestResetAt": self.earliest_reset_at}

    def human(self) -> str:
        """``All accounts are at their limit; the first resets 15:32 · in 1h 12m``."""
        from ai_quota_swap import autolog

        return autolog.exhausted_sentence(self)


@dataclass(frozen=True)
class SleepEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "sleep"
    seconds: float
    until: str

    def _fields(self) -> dict:
        return {"seconds": round(self.seconds, 1), "until": self.until}

    def human(self) -> str:
        """``Sleeping 12m, until 14:32``."""
        from ai_quota_swap import autolog

        return autolog.sleep_sentence(self)


@dataclass(frozen=True)
class ErrorEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "error"
    message: str
    transient: bool = True

    def _fields(self) -> dict:
        return {"message": self.message, "transient": self.transient}

    def human(self) -> str:
        return f"Error: {self.message}" + (" (will retry)" if self.transient else "")


@dataclass(frozen=True)
class ConfigWarningEvent(AutoSwitchEvent):
    """A configuration value is syntactically fine but provably inert (e.g.
    an ``autoswitch.model`` name no account reports). Not an error: the
    engine keeps running on the axes that do exist."""

    kind: ClassVar[str] = "config-warning"
    message: str

    def _fields(self) -> dict:
        return {"message": self.message}

    def human(self) -> str:
        return f"Warning: {self.message}"


@dataclass(frozen=True)
class BudgetWarningEvent(AutoSwitchEvent):
    """An API-key account reached ``api_spend.BUDGET_WARN_FRACTION`` of its
    monthly budget. Emitted once per account per UTC month. Additive kind."""

    kind: ClassVar[str] = "budget-warning"
    account: dict  # account_ref shape
    used: float
    limit: float
    month: str  # "YYYY-MM", UTC
    source: str | None = None  # "admin-api" | "ledger"

    @property
    def pct(self) -> float:
        return self.used / self.limit * 100.0 if self.limit else 0.0

    def _fields(self) -> dict:
        return {
            "account": self.account,
            "usedUsd": round(self.used, 2),
            "budgetUsd": self.limit,
            "pct": round(self.pct, 1),
            "month": self.month,
            "source": self.source,
        }

    def human(self) -> str:
        """``#5 ci has spent $410.00 of its $500.00 monthly budget (82%)``."""
        from ai_quota_swap import autolog

        return autolog.budget_sentence(self)


@dataclass(frozen=True)
class ResetEvent(AutoSwitchEvent):
    """A usage reset the engine spent (or, dry-run, would spend).

    ``plan`` is :meth:`ai_quota_swap.resets.ResetPlan.to_json`; ``result`` the
    server's answer (:meth:`ai_quota_swap.resets.ClaimResult.to_json`), None in
    dry-run.
    """

    kind: ClassVar[str] = "limit-reset"
    account: dict
    plan: dict
    result: dict | None = None
    dry_run: bool = False

    def _fields(self) -> dict:
        return {
            "account": self.account,
            "plan": self.plan,
            "scope": self.plan.get("scope"),
            "result": self.result,
            "dryRun": self.dry_run,
        }

    @property
    def used(self) -> bool:
        return bool(self.result and self.result.get("result") == "reset")

    def human(self) -> str:
        """``Used a Fable reset on #1 personal · Fable reached 100%, 3d
        before it resets on its own · 1 left on this grant``."""
        from ai_quota_swap import autolog

        return autolog.reset_sentence(self)


# A claim's record keeps the account out of the planner until a reading taken
# after it arrives AND this long has passed: no second spend on the pre-claim
# numbers, and no tight retry loop when the server keeps refusing.
RESET_SUCCESS_GAP_S = 30 * 60.0
RESET_RETRY_GAP_S = 10 * 60.0
# The server said no (cooldown, already used, not at a limit, ineligible):
# its fresh reading usually explains why, but never ask again sooner.
RESET_REFUSED_GAP_S = 60 * 60.0
# A planned reset is re-read first; a reading older than this is no basis.
RESET_FRESH_READ_S = 120.0
# Results that may have spent a reset (or whose outcome is unknown): they
# count toward the daily brake. auth_error / rate_limited / the decided
# refusals cannot have spent one.
_BRAKE_RESULTS = frozenset({"reset", "already_used", "unavailable", "error", "pending"})
# Runaway brake across the fleet: banked resets cannot be bought back.
MAX_AUTO_RESETS_PER_DAY = 3


def _reading_holds(entry: object, now: float) -> bool:
    """Whether the active account's stored reading can hold the switch for
    its own reset (``resets.beforeSwitch``): one taken in the last
    ``STALE_OK_S``, with no failed read since. The reset is spent only on a
    reading from the last ``RESET_FRESH_READ_S``, which the engine takes
    first; an account that no longer answers cannot give one, though its last
    reading stays trusted for the switch (an hour after a failure, up to two
    after a 429). Held on that, the engine would stay on an account nothing
    can spend the reset on. Over its line, the active account is read again
    each check once its reading is older than ``SERVE_TTL_S``, so a healthy
    one stays inside this."""
    fetched = getattr(entry, "fetched_at", None)
    return (
        isinstance(fetched, (int, float))
        and now - fetched <= STALE_OK_S
        and not getattr(entry, "consecutive_failures", 0)
    )


def _state_lock_for(state_path: Path) -> FileLock:
    return FileLock(state_path.parent / ".autoswitch_state.lock")


def _read_state_file(state_path: Path) -> dict:
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _mutate_state_file(state_path: Path, mutator: Callable[[dict], None]) -> dict:
    with _state_lock_for(state_path):
        state = _read_state_file(state_path)
        state["schemaVersion"] = STATE_SCHEMA_VERSION
        mutator(state)
        atomic_write_json(state_path, state)
        return state


# -- API keys: limits reached stay reached ----------------------------------------

#: The limits the engine latches once reached (``limitLatch``); an expired
#: credit is decided by its date and needs no latch.
LATCHED_REASONS = frozenset({"budget", "credit-spent"})
#: Why the engine leaves a key it entered once ``autoswitch.includeApiKeyAccounts``
#: is turned off: it would not enter the key now (decision EM11).
KEYS_OFF = "keys-off"
#: The state file's record of an API key the engine left at its limit:
#: ``{"account", "reason", "at"}``. Until a check reads a subscription with
#: room, the engine enters no other key (``key-left``), so one key's brake is
#: never the way to another key through a full subscription (A10); the key it
#: left may come back once its own figure allows it.
KEY_LEFT = "keyLeft"
#: The state file's record of a key an engine left because API keys are off
#: for it (issue #15): ``{"account", "at", "seenAt", "engine", "interval",
#: "loop", "pinned"}``. ``engine`` is that engine's heartbeat identity
#: (``pid``, ``startedAt``, ``host``); an engine still running with keys off
#: marks it seen every KEYS_OFF_SEEN_S. While it does, another engine that
#: may use keys enters none: two engines whose flags disagree would otherwise
#: take a key in and out, and the side that spends no money wins.
KEYS_OFF_LEFT = "keysOffLeft"
#: The record holds keys back for at most this long after the leave.
KEYS_OFF_HOLD_S = 24 * 3600.0
#: How often an engine still running with keys off marks the record seen.
KEYS_OFF_SEEN_S = 5 * 60.0
#: A record dated more than this ahead of the clock counts as old.
KEYS_OFF_SKEW_S = 5 * 60.0
#: A subscription's usage that could not be read this check (no reading, a
#: token mid-renewal, a locked Keychain): it may have room, so it holds key
#: entry for a while (decision EM9). Needing re-login is no such state.
_UNREADABLE_NOW = (None, USAGE_TOKEN_EXPIRED, USAGE_KEYCHAIN_UNAVAILABLE)


def clear_limit_latch(
    backup_dir: Path, number: str, *, kind: str | None = None,
    state_path: Path | None = None,
) -> bool:
    """Forget that the API-key account ``number`` reached its budget
    (``kind`` ``budget``), its credit (``credit``), or either (None):
    ``qswap budget`` clears the budget latch and ``qswap credit`` the credit
    latch, each only its own (decision EM8). Returns whether there was one.
    Never called with another lock held."""
    from ai_quota_swap.api_spend import latch_entries

    path = state_path or (Path(backup_dir) / STATE_FILENAME)
    latches = _read_state_file(path).get("limitLatch")
    if not isinstance(latches, dict) or str(number) not in latches:
        return False
    if kind is not None and kind not in latch_entries(latches.get(str(number))):
        return False

    def drop(state: dict) -> None:
        stored = state.get("limitLatch")
        if not isinstance(stored, dict):
            return
        left = latch_entries(stored.get(str(number)))
        if kind is None:
            left = {}
        left.pop(kind, None)
        if left:
            stored[str(number)] = left
        else:
            stored.pop(str(number), None)

    _mutate_state_file(path, drop)
    return True


# -- heartbeat ------------------------------------------------------------------
#
# Where a running engine says it is alive, for `qswap status` and `qswap
# doctor`. A file of its own, never the state file: it is presence, not a
# decision input, so even a dry-run engine writes it, and nothing reads it to
# decide anything. Written after every tick (best-effort; a failed write never
# touches the tick).

HEARTBEAT_FILENAME = "autoswitch_heartbeat.json"
# How late a loop engine may be past its announced next tick and still count
# as running (a slow tick, a laptop waking up).
HEARTBEAT_GRACE_S = 120.0


def write_heartbeat(
    backup_dir: Path,
    *,
    mode: str,
    dry_run: bool,
    last_tick_at: float,
    next_tick_at: float | None,
    started_at: float | None = None,
    host: str = "qswap auto",
    pid: int | None = None,
) -> None:
    """Record that an engine just ticked. ``mode`` is ``"loop"`` or
    ``"once"``; ``next_tick_at`` is when a loop expects to tick again. A dry
    run keeps the last beat of an engine that is not one beside its own
    (``real``), so a dry run never hides a real engine that watches a key
    (decision DS3); a real engine's beat replaces both."""
    import os

    beat = {
        "schemaVersion": STATE_SCHEMA_VERSION,
        "pid": os.getpid() if pid is None else pid,
        "host": host,
        "mode": mode,
        "dryRun": bool(dry_run),
        "startedAt": started_at,
        "lastTickAt": last_tick_at,
        "nextTickAt": next_tick_at,
    }
    path = Path(backup_dir) / HEARTBEAT_FILENAME
    try:
        if dry_run:
            previous = _read_state_file(path)
            real = previous.get("real") if previous.get("dryRun") else previous
            if _real_beat(real):
                beat["real"] = {k: v for k, v in real.items() if k != "real"}
        atomic_write_json(path, beat)
    except Exception as e:  # presence only; never break a tick over it
        _logger.debug("heartbeat write failed: %r", e)


def _real_beat(beat: object) -> bool:
    """Whether ``beat`` is a heartbeat of an engine that is not a dry run."""
    return (
        isinstance(beat, dict) and not beat.get("dryRun")
        and isinstance(beat.get("lastTickAt"), (int, float))
        and not isinstance(beat.get("lastTickAt"), bool)
    )


def read_heartbeat(backup_dir: Path, *, now: float | None = None) -> dict | None:
    """The last heartbeat any engine wrote under ``backup_dir``, or None. A
    dry run's beat that keeps a real loop's beside it (:func:`write_heartbeat`)
    reads as that loop's while the loop still ticks (``now``: the clock, read
    here when None), so status and doctor name the engine that switches."""
    beat = _read_state_file(Path(backup_dir) / HEARTBEAT_FILENAME)
    if not isinstance(beat.get("lastTickAt"), (int, float)):
        return None
    real = beat.get("real") if beat.get("dryRun") else None
    if _real_beat(real) and engine_running(real, time.time() if now is None else now):
        return {k: v for k, v in real.items() if k != "real"}
    return beat


def engine_running(beat: dict | None, now: float, *, grace_s: float = HEARTBEAT_GRACE_S) -> bool:
    """Whether a heartbeat comes from a loop engine that is still ticking:
    its announced next tick is not more than ``grace_s`` overdue. A dry-run
    loop counts here (``qswap status`` says it switches nothing); whether an
    engine watches a key's limit is :func:`key_watch`."""
    if not beat or beat.get("mode") != "loop":
        return False
    next_at = beat.get("nextTickAt")
    if not isinstance(next_at, (int, float)):
        return False
    return now <= next_at + grace_s


#: How long a ``qswap auto --once`` tick counts as watching a key auto-switch
#: entered: the documented cron runs one every few minutes (decision DS4).
ONCE_WATCH_S = 15 * 60.0
#: A record of checks that wanted an API key (``keyWanted``) whose last check
#: is older than this is another episode, whatever its shape (EM9).
KEY_WAIT_STALE_S = 6 * 3600.0


@dataclass(frozen=True)
class KeyWatch:
    """Whether an engine watches the limit of a key auto-switch entered, by
    the last heartbeat (decisions DS3, DS4). Truthy when one does.

    ``mode``: what watches, ``"loop"`` (a loop that ticks) or ``"once"`` (a
    ``--once`` tick within :data:`ONCE_WATCH_S`); None when nothing does.
    ``dry_run_only``: the only engine running is a dry run, which never
    leaves a key. ``last_checked_at``: the last tick of an engine that was
    not a dry run, when the heartbeat tells (epoch seconds)."""

    watching: bool = False
    mode: str | None = None
    dry_run_only: bool = False
    last_checked_at: float | None = None

    def __bool__(self) -> bool:
        return self.watching


def key_watch(beat: object, now: float, *, host: str | None = None) -> KeyWatch:
    """Whether the engine behind heartbeat ``beat`` watches a key's limit:
    a loop that still ticks and is not a dry run, or a ``--once`` tick, not
    a dry run, at most :data:`ONCE_WATCH_S` ago. ``host``: a stopping loop's
    own label, so its own heartbeat does not count. Never raises."""
    if not isinstance(beat, dict):
        return KeyWatch()
    real = beat.get("real") if beat.get("dryRun") else None
    if _real_beat(real):
        # A dry run's beat with the last real one kept beside it (DS3): the
        # real engine watches if it still would; else only the dry run runs.
        watch = key_watch({k: v for k, v in real.items() if k != "real"}, now, host=host)
        if watch:
            return watch
        dry = key_watch({k: v for k, v in beat.items() if k != "real"}, now, host=host)
        return KeyWatch(dry_run_only=dry.dry_run_only, last_checked_at=watch.last_checked_at)
    last = beat.get("lastTickAt")
    last = float(last) if isinstance(last, (int, float)) and not isinstance(last, bool) else None
    dry = bool(beat.get("dryRun"))
    checked = None if dry else last
    if engine_running(beat, now) and (host is None or beat.get("host") != host):
        if dry:
            return KeyWatch(dry_run_only=True)
        return KeyWatch(True, "loop", last_checked_at=last)
    if (
        beat.get("mode") == "once" and not dry and last is not None
        and 0 <= now - last <= ONCE_WATCH_S
    ):
        return KeyWatch(True, "once", last_checked_at=last)
    return KeyWatch(last_checked_at=checked)


def key_watch_words(
    key: str, watch: object, now: float | None = None, *, also: str = "",
) -> str | None:
    """What every surface says of a key auto-switch entered, by ``watch``
    (:func:`key_watch`), lower case, no next step: None while a loop
    watches; ``auto-switch entered #5 ci and last checked it 4m ago (qswap
    auto --once)`` while a recent ``--once`` tick does; otherwise ``...
    and is not running`` (or ``and only a dry run is running``) ``, so
    nothing watches its limit``, then ``also`` (doctor's clause), then when
    it last checked (``now``: the clock, read here when None). Same state,
    same words (ux.md)."""
    from ai_quota_swap.display import ago

    now = time.time() if now is None else now
    mode = getattr(watch, "mode", None)
    last = getattr(watch, "last_checked_at", None)
    if watch and mode in ("loop", None):
        return None  # a loop watches (a bare True says no more than that)
    if watch and mode == "once":
        return (
            f"auto-switch entered {key} and last checked it "
            f"{ago(max(0.0, now - last)) if last is not None else 'recently'} "
            "(qswap auto --once)"
        )
    who = (
        "only a dry run is running" if getattr(watch, "dry_run_only", False)
        else "is not running"
    )
    text = f"auto-switch entered {key} and {who}, so nothing watches its limit{also}"
    if last is not None:
        text += f"; it last checked {ago(max(0.0, now - last))}"
    return text


# -- a key the engine entered, and who watches it -------------------------------
#
# docs/design/api-key-sessions.md, "As built": who entered the active key is
# in key_helper.json. When the engine stops while sessions are on a key it
# entered (Ctrl-C on qswap auto, auto-switch turned off, the menu bar quit),
# it says so: sessions stay on the key, nothing watches its limit now, and
# how to go back. It does not move them on the way out; ``enteredBy`` stays
# ``engine``, so a restarted engine carries on managing the key. The surfaces
# (status, list, the menu bar, the dashboard, doctor) use :func:`unwatched_key`.


def unwatched_key(switcher, *, now: float | None = None, host: str | None = None) -> dict | None:
    """The active API key the engine entered, or None: ``{"number",
    "enteredBy", "engineRunning", "underneath", "back", "watchedBy",
    "dryRunOnly", "lastCheckedAt"}``. ``engineRunning`` is whether an engine
    other than the loop ``host`` watches its limit (:func:`key_watch`: a
    ticking loop that is not a dry run, or a recent ``--once`` tick);
    ``watchedBy`` is ``"loop"``, ``"once"`` or None; ``dryRunOnly`` whether
    only a dry run runs; ``lastCheckedAt`` an engine's last real tick
    (epoch seconds) or None. ``back`` the command that goes back (the
    switcher's ``key_way_back``: ``qswap switch N`` to the account
    underneath, ``qswap add`` over a login qswap does not manage, else the
    switch to the first subscription), or None. Never raises."""
    try:
        helper = getattr(switcher, "helper_account", None)
        entered = getattr(switcher, "key_entered_by", None)
        if not callable(helper) or not callable(entered):
            return None
        number = helper()
        if number is None or entered() != "engine":
            return None
        under_of = getattr(switcher, "underneath_account_number", None)
        under = under_of() if callable(under_of) else None
        way_back = getattr(switcher, "key_way_back", None)
        if callable(way_back):
            # The same way back status, list, the menu bar and doctor give.
            back = way_back()
        else:
            target = under if under is not None else next(
                (
                    n for n in switcher.switchable_account_numbers()
                    if switcher.account_kind_for(n) != "api_key"
                ),
                None,
            )
            back = f"qswap switch {target}" if target is not None else None
        now = time.time() if now is None else now
        watch = key_watch(read_heartbeat(Path(switcher.backup_dir), now=now), now, host=host)
        return {
            "number": str(number),
            "enteredBy": "engine",
            "engineRunning": bool(watch),
            "underneath": under,
            "back": back,
            "watchedBy": watch.mode,
            "dryRunOnly": watch.dry_run_only,
            "lastCheckedAt": watch.last_checked_at,
        }
    except Exception:
        return None


def unwatched_key_notice(
    switcher, *, now: float | None = None, host: str | None = None,
) -> str | None:
    """What a stopping engine says while sessions are on a key it entered
    and no other engine watches it; None otherwise. ``host`` is the stopping
    engine's own heartbeat label."""
    key = unwatched_key(switcher, now=now, host=host)
    if key is None or key["engineRunning"]:
        return None
    try:
        who = switcher.label(key["number"], long=False)
    except Exception:
        who = f"#{key['number']}"
    from ai_quota_swap import display

    back = (
        f"To go back: {key['back']}" if key["back"]
        else f"To leave it, {display.KEY_NO_WAY_BACK}"
    )
    only_dry = "only a dry run is running, so " if key.get("dryRunOnly") else ""
    return (
        f"Sessions stay on {who}, which auto-switch entered; {only_dry}nothing watches "
        f"its limit now. {back}"
    )


def set_aside_accounts(
    backup_dir: Path,
    *,
    identity: Callable[[str], tuple[str, str | None] | None] | None = None,
) -> dict[str, str]:
    """Accounts the engine holds out until their owner logs in again
    (account number → reason, e.g. ``"invalid_grant"``). Read-only; every
    view uses this to say ``needs re-login`` for them.

    ``identity(number)`` gives the slot's ``(email, refresh-token
    fingerprint)`` now; an entry whose account or login has been replaced
    since is left out, by the same rule the engine releases it on its next
    tick (``_release_recovered_quarantines``).
    """
    state = _read_state_file(Path(backup_dir) / STATE_FILENAME)
    quarantine = state.get("quarantine")
    if not isinstance(quarantine, dict):
        return {}
    out = {}
    for number, entry in quarantine.items():
        if not isinstance(entry, dict):
            continue
        if identity is not None:
            try:
                now_id = identity(str(number))
            except Exception:
                now_id = None
            if now_id is None:
                continue
            email_now, fingerprint = now_id
            if not email_now or email_now != entry.get("email"):
                continue
            if fingerprint != entry.get("refreshTokenFingerprint"):
                continue
        out[str(number)] = str(entry.get("reason") or "")
    return out


def record_reset_claim(
    backup_dir: Path,
    number: str,
    record: dict,
    *,
    state_path: Path | None = None,
) -> None:
    """Persist one claim (manual or automatic) so every engine sees it.

    ``resetClaims[number]`` is the latest attempt per account (its request id
    is reused to retry an unconfirmed claim idempotently); successful claims
    also append to ``resetLog`` for the daily brake and for ``qswap reset``.
    """
    path = state_path or (backup_dir / STATE_FILENAME)

    def apply(state: dict) -> None:
        claims = state.get("resetClaims")
        if not isinstance(claims, dict):
            claims = state["resetClaims"] = {}
        claims[str(number)] = record
        if record.get("result") in _BRAKE_RESULTS and record.get("result") != "pending":
            log = state.get("resetLog")
            if not isinstance(log, list):
                log = []
            log.append({
                "at": record.get("at"),
                "account": str(number),
                "grantId": record.get("grantId"),
                "result": record.get("result"),
                "auto": bool(record.get("auto")),
            })
            state["resetLog"] = log[-50:]

    _mutate_state_file(path, apply)


def reset_claims_today(state: dict, now: float, *, auto_only: bool = True) -> int:
    """Claims in the last 24h that may have spent a reset: logged results in
    ``_BRAKE_RESULTS`` plus claims still pending (a crash between the POST
    and its record leaves one), so an unknown outcome counts as spent."""
    def recent(item: object) -> bool:
        return (
            isinstance(item, dict)
            and isinstance(item.get("at"), (int, float))
            and now - item["at"] < 86400
            and (bool(item.get("auto")) or not auto_only)
        )

    log = state.get("resetLog")
    logged = sum(
        1 for item in (log if isinstance(log, list) else ())
        if recent(item) and item.get("result", "reset") in _BRAKE_RESULTS
    )
    claims = state.get("resetClaims")
    pending = sum(
        1 for item in (claims.values() if isinstance(claims, dict) else ())
        if recent(item) and item.get("result") == "pending"
    )
    return logged + pending


def reset_claim_settled(record: object, fetched_at: float | None, now: float) -> bool:
    """Whether an account's last claim no longer holds it out of planning."""
    if not isinstance(record, dict):
        return True
    at = record.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return True
    if fetched_at is None or fetched_at <= at:
        return False
    result = record.get("result")
    if result == "reset":
        gap = RESET_SUCCESS_GAP_S
    elif result in ("already_used", "not_limited", "cooldown", "ineligible"):
        gap = RESET_REFUSED_GAP_S
    else:
        gap = RESET_RETRY_GAP_S
    return now - at >= gap


def preview_reset_plan(
    switcher: ClaudeAccountSwitcher,
    settings: AutoSwitchSettings,
    entries: Mapping[str, object],
    *,
    now: float | None = None,
    reset_settings=None,
):
    """The reset the engine's policy would spend right now on ``entries``
    (``usage_entries_by_account()``), or None — for ``qswap reset`` to show.
    Same inputs as :meth:`AutoSwitchEngine._maybe_use_reset`, no side effects.
    ``reset_settings`` replaces the configured ``resets.*`` (to ask what a
    different setting would do)."""
    from ai_quota_swap import resets

    now = time.time() if now is None else now
    rs = reset_settings if reset_settings is not None else switcher.reset_settings()
    if not rs.enabled:
        return None
    state = _read_state_file(switcher.backup_dir / STATE_FILENAME)
    if reset_claims_today(state, now) >= MAX_AUTO_RESETS_PER_DAY:
        return None
    quarantined = set(state.get("quarantine") or {}) if isinstance(state.get("quarantine"), dict) else set()
    claims = state.get("resetClaims") if isinstance(state.get("resetClaims"), dict) else {}
    current = switcher.current_account_number()
    entered_by = getattr(switcher, "key_entered_by", None)
    if current is not None and callable(entered_by) and entered_by() == "engine":
        # As the engine plans: the subscription underneath its key.
        under = getattr(switcher, "underneath_account_number", None)
        current = (under() if callable(under) else None) or current
    policies = switcher.account_policies()
    thresholds = ThresholdMap(
        {n: p.threshold for n, p in policies.items() if p.threshold is not None},
        settings.threshold,
    )
    rotation = [
        n for n in switcher.switchable_account_numbers()
        if n not in quarantined and switcher.account_kind_for(n) != "api_key"
    ]
    accounts = rotation if current in rotation or current is None else [current, *rotation]
    usage = {
        num: entry.decision_value() for num, entry in entries.items()  # type: ignore[union-attr]
    }
    settling = [
        n for n in accounts
        if not reset_claim_settled(claims.get(n), getattr(entries.get(n), "fetched_at", None), now)
    ]
    views = resets.views_from(
        usage,
        claimable=rotation,
        thresholds=thresholds,
        weekly_threshold=settings.weekly_threshold,
        accounts=accounts,
        settling=settling,
    )
    return resets.plan_reset(
        views, current=current, settings=rs,
        watched=parse_model_names(settings.model), now=now,
    )


def _reset_views(
    switcher, state: dict, entries: Mapping[str, object], usage: Mapping[str, object],
    thresholds: Mapping[str, float], weekly_threshold: float | None,
    quarantined: Collection[str], current: str | None, now: float,
) -> tuple[list, str | None]:
    """The views the reset planner plans on (``resets.views_from``): the
    rotation's subscriptions, ``current`` first when it is not one of them,
    and the accounts whose last claim is still settling. Returns ``(views,
    current)``."""
    from ai_quota_swap import resets

    rotation = [
        n for n in switcher.switchable_account_numbers()
        if n not in quarantined and switcher.account_kind_for(n) != "api_key"
    ]
    accounts = rotation if current in rotation or current is None else [current, *rotation]
    claims = state.get("resetClaims") if isinstance(state.get("resetClaims"), dict) else {}
    settling = [
        n for n in accounts
        if not reset_claim_settled(claims.get(n), getattr(entries.get(n), "fetched_at", None), now)
    ]
    views = resets.views_from(
        usage, claimable=rotation, thresholds=thresholds,
        weekly_threshold=weekly_threshold, accounts=accounts, settling=settling,
    )
    return views, current


def kept_resets_now(
    switcher: ClaudeAccountSwitcher,
    settings: AutoSwitchSettings,
    entries: Mapping[str, object],
    *,
    now: float | None = None,
) -> list:
    """The usable resets auto mode keeps now (``resets.KeptReset``, one per
    account), on ``entries`` (``usage_entries_by_account()``), as the engine
    plans: on a key it entered, the account underneath stands for the active
    one. For the surfaces (status, list, the dashboard, the menu bar's key
    row) while a key the engine entered is active: each is a note
    (``KeptReset.note(label)``) and a JSON entry (``to_json()``), decision
    EM4. Read-only; [] when there is nothing to say. Never raises."""
    from ai_quota_swap import resets

    try:
        now = time.time() if now is None else now
        state = _read_state_file(Path(switcher.backup_dir) / STATE_FILENAME)
        quarantine = state.get("quarantine")
        quarantined = set(quarantine) if isinstance(quarantine, dict) else set()
        current = switcher.current_account_number()
        entered_by = getattr(switcher, "key_entered_by", None)
        if current is not None and callable(entered_by) and entered_by() == "engine":
            under = getattr(switcher, "underneath_account_number", None)
            current = (under() if callable(under) else None) or current
        policies = switcher.account_policies()
        thresholds = ThresholdMap(
            {n: p.threshold for n, p in policies.items() if p.threshold is not None},
            settings.threshold,
        )
        usage = {
            num: entry.decision_value() for num, entry in entries.items()  # type: ignore[union-attr]
        }
        views, current = _reset_views(
            switcher, state, entries, usage, thresholds, settings.weekly_threshold,
            quarantined, current, now,
        )
        return resets.kept_resets(
            views, current=current, settings=switcher.reset_settings(),
            watched=parse_model_names(settings.model), now=now,
            claims_today=reset_claims_today(state, now), daily_cap=MAX_AUTO_RESETS_PER_DAY,
        )
    except Exception:
        return []


def _new_reset_request_id() -> str:
    """Claude Code's request id: a random UUID as 32 hex digits."""
    import uuid

    return uuid.uuid4().hex


def reset_request_id(record: object, grant_id: str, host: object = None) -> str:
    """The idempotency key for claiming ``grant_id``: the previous attempt's
    when that attempt never got a decided answer, else a fresh one.

    The id's format is the provider's choice. A ``host`` (the switcher) may
    define ``new_reset_request_id()`` and ``is_reset_request_id(value)``;
    Codex does, for the UUID v4 its consume endpoint expects, and a stored id
    that fails the check is replaced rather than reused. Without them
    (Claude Code) a fresh id is 32 hex digits and any stored string is reused.
    """
    new_id = getattr(host, "new_reset_request_id", None) or _new_reset_request_id
    valid = getattr(host, "is_reset_request_id", None)
    previous = record.get("requestId") if isinstance(record, dict) else None
    if (
        isinstance(record, dict)
        and record.get("grantId") == grant_id
        and not record.get("settled")
        and isinstance(previous, str)
        and (valid is None or valid(previous))
    ):
        return previous
    return new_id()


def reserve_reset_claim(
    state_path: Path,
    number: str,
    grant_id: str,
    *,
    at: float,
    reason: str,
    auto: bool,
    host: object = None,
    admit: Callable[[dict, object], bool],
    keep_auto_on_retry: bool = False,
) -> dict | None:
    """Reserve a claim of ``grant_id`` on account ``number`` before any POST.

    Under the state lock: ``admit(state, previous)`` decides against the
    CURRENT file (``previous`` is the account's last claim record); when it
    does, the pending record is written with the request id taken from that
    same locked read (:func:`reset_request_id`: the stored one for an
    unanswered attempt on this grant, else a fresh one). Returns the record,
    or None when ``admit`` refused, in which case nothing is added to the
    file. The engine and the manual path (``manual_reset.claim``) both
    reserve through here.

    ``keep_auto_on_retry`` (the manual path): when the request id is the
    previous record's (a retry of a claim whose outcome is unknown), the
    record keeps that claim's ``auto`` and is marked ``manual: true``, so an
    engine claim retried by hand still counts toward the automatic daily cap.
    """
    reserved: dict = {}

    def reserve(st: dict) -> None:
        claims = st.get("resetClaims")
        previous = claims.get(str(number)) if isinstance(claims, dict) else None
        if not admit(st, previous):
            return
        if not isinstance(claims, dict):
            claims = st["resetClaims"] = {}
        request_id = reset_request_id(previous, grant_id, host)
        record = {
            "at": at,
            "grantId": grant_id,
            "requestId": request_id,
            "reason": reason,
            "auto": auto,
            "result": "pending",
            "settled": False,
        }
        if (
            keep_auto_on_retry
            and isinstance(previous, dict)
            and previous.get("requestId") == request_id
        ):
            record["auto"] = bool(previous.get("auto"))
            record["manual"] = True
        claims[str(number)] = record
        reserved.update(record)

    _mutate_state_file(state_path, reserve)
    return reserved or None


#: A claim record's results that leave its outcome open: still pending (a
#: POST out, or a crash after it), or answered with no decided outcome.
_OPEN_RESULTS = frozenset({"pending", "error", "unavailable"})


def reset_claim_in_flight(record: object, fetched_at: float | None, now: float) -> bool:
    """Whether an account's last claim may still be on its way: its outcome
    is open (:data:`_OPEN_RESULTS`, and not settled) and it has not yet been
    followed by a reading and the retry gap (:func:`reset_claim_settled`). A
    decided claim (a reset, a refusal) is never in flight, nor one that was
    never sent (``auth_error``, ``rate_limited``)."""
    if not isinstance(record, dict):
        return False
    if record.get("result") not in _OPEN_RESULTS or record.get("settled"):
        return False
    if record.get("detail") == "no_credit":
        return False  # Codex: decided, there was no credit to spend
    return not reset_claim_settled(record, fetched_at, now)


def reset_refill_unread(record: object, fetched_at: float | None, now: float) -> bool:
    """Whether an account's last claim spent a reset that no reading has
    shown yet: answered ``reset``, and the account's usage was last read
    before the claim. The stored reading is then the full one from before
    the refill. Bounded by :data:`RESET_SUCCESS_GAP_S`, so an account whose
    usage stays unreadable does not hold an API key back for ever."""
    if not isinstance(record, dict) or record.get("result") != "reset":
        return False
    at = record.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return False
    if fetched_at is not None and fetched_at > at:
        return False
    return 0 <= now - at < RESET_SUCCESS_GAP_S


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class TickOutcome(enum.Enum):
    """Outcome of one evaluation tick; values double as --once exit codes."""

    SWITCHED = 0
    ERROR = 1
    NO_ACTION = 2
    BLOCKED = 3  # wanted to switch but no viable target / all exhausted


def _window_pcts(
    usage: dict | None, models: tuple[str, ...] = ()
) -> dict[str, float]:
    """Ordered window label → pct: "5h", "7d", then configured scoped names.

    Deliberately restricted to the windows the *decision* reads (same
    ``models`` filter): showing an unconfigured scoped window at 100% next
    to a switch onto that account would look like a bug, when the engine
    correctly ignored it. Full per-model usage lives in ``qswap list``.
    """
    return {
        name: pct for name, pct, _ in oauth.relevant_windows(usage, models)
    }


# Reset math moved to poll_policy with the cadence numbers; aliased for the
# engine's sleep scheduling and the test suite.
_limiting_reset_ts = poll_policy.limiting_reset_ts
_earliest_future_reset_ts = poll_policy.earliest_future_reset_ts
_parse_reset_ts = poll_policy.parse_reset_ts


def _seven_day_reset_ts(usage: dict | str | None, now: float) -> float | None:
    """Epoch of an account's 7-day (weekly) window reset, or None if unknown
    or already past.

    The consume-first strategy ranks by this — the weekly window is the
    perishable quota (the 5-hour one recycles too fast to be worth planning
    around). A stale snapshot can carry a ``resets_at`` that has since
    elapsed; treated as a real instant it would sort the *just-rolled-over*
    account (the least perishable quota of all) as "soonest", so past ==
    unknown. Plain ``ts <= now``: RESET_SLACK_S is poll-scheduling lag
    tolerance, not ranking input — padding here would turn a genuinely
    imminent reset into a false reset-unknown hold.
    """
    if isinstance(usage, dict):
        window = usage.get("seven_day")
        if isinstance(window, dict):
            ts = _parse_reset_ts(window.get("resets_at"))
            if ts is not None and ts > now:
                return ts
    return None


def _binding_recovery_ts(
    usage: dict | str | None,
    models: Sequence[str],
    now: float,
    *,
    threshold: float | None = None,
    weekly_threshold: float | None = None,
    scale: float | None = None,
) -> float:
    """When this account's *binding* window comes back, as a sort key.

    The binding window is the one holding the account back — the window with
    the least headroom against its own switch line (``lines.binding_window``),
    which with one line is simply the highest utilization among the windows
    that gate it (the same set ``account_headroom`` measures, so ranking and
    headroom can never disagree about which window matters). Its reset is the
    moment the account becomes useful again. With a weekly line both lines
    are required; without one the threshold cannot change the answer.

    Not the weekly window: with every account in the 90s the thing that
    decides where to go is which 5-hour window rolls over first, and that is
    routinely minutes away while the weekly one is days away.

    Returns ``inf`` when unknown or already past, so such accounts sort last
    rather than masquerading as "back immediately" — a stale ``resets_at``
    would otherwise rank a snapshot nobody has refreshed above a measured,
    genuinely imminent one.
    """
    # Pick the BINDING window first, then ask for its reset. Filtering on the
    # reset before the max lets a lower window win whenever the binding one's
    # reset is unknown or past — measured: 7d at 95% with no resets_at and 5h
    # at 40% resetting in an hour returned "back in an hour", which is the
    # opposite of what binds. An account whose binding window has no usable
    # reset is one we cannot schedule around, and inf sorts it last.
    windows = list(oauth.relevant_windows(usage, models))
    if not windows:
        return float("inf")
    if weekly_threshold is None:
        _label, _pct, resets_at = max(windows, key=lambda w: w[1])
    else:
        if threshold is None:
            raise ValueError("threshold is required alongside weekly_threshold")
        resets_at = binding_window(
            windows, threshold, weekly_threshold, scale=scale
        ).resets_at
    ts = _parse_reset_ts(resets_at)
    return ts if ts is not None and ts > now else float("inf")


def _login_ending(login_left: Mapping[str, float] | None, num: str) -> bool:
    """Whether ``num``'s saved login ends within ``LOGIN_ENDING_S`` or has
    passed its end date (``login_left`` is seconds left, negative once
    past; an account without an end date is absent)."""
    left = login_left.get(num) if login_left else None
    return left is not None and left <= LOGIN_ENDING_S


def _login_leaving(login_left: Mapping[str, float] | None, num: str) -> bool:
    """Whether ``num``'s saved login ends within the next ``LOGIN_LEAVE_S``:
    the window rule 2 leaves in, and a move by choice keeps out of. A date
    already passed is not in it: stored dates go stale on logins that keep
    working (a refresh never rewrites them, and the server has not been
    seen to hold to them), so a passed date only ranks last
    (``_login_ending``); a login that really stopped is the failover path's."""
    left = login_left.get(num) if login_left else None
    return left is not None and 0 < left <= LOGIN_LEAVE_S


#: Moves made by choice, while the active account still has room: they never
#: land on a login about to end (``LOGIN_LEAVE_S``), which the next check
#: would leave again. The escapes (at-limit, failover) may, last.
_CHOSEN_MOVES = frozenset({"proactive", "consume-first", "priority"})


class ThresholdMap(dict):
    """Effective switch threshold per account number — total by construction.

    Every account with a per-account override maps to that override; every
    other account, including one that is not in the fleet at all, reads the
    global ``autoswitch.threshold``. Totality lives here rather than at each
    of the ten call sites: they subscript directly (``thresholds[num]``), and
    a ``.get(num, default)`` convention would be one forgotten default away
    from a ``KeyError`` mid-tick, in a code path that runs unattended.
    """

    def __init__(self, overrides: Mapping[str, float], default: float) -> None:
        super().__init__(overrides)
        self.default = default

    def __missing__(self, key: str) -> float:
        return self.default


def _every_candidate_above_threshold(
    candidates: Sequence[str],
    over: dict[str, bool | None],
) -> bool:
    """Whether every measured candidate is at or over its own switch lines.

    An unmeasured candidate (``None`` = no readable window) does not block the
    verdict (it may be healthy, but it cannot be *chosen* either — the caller
    skips unreadable rows) as long as at least one candidate was measured.
    """
    # Each flag is that account's verdict against ITS OWN lines, so a fleet is
    # only "all above" when no account has room under the rule it is actually
    # governed by. One account with a higher line still sitting under it is a
    # real landing spot, and the all-above regime must not swallow it.
    measured = [over.get(n) for n in candidates if over.get(n) is not None]
    if not measured:
        return False
    return all(measured)


def _every_account_above_threshold(
    candidates: Sequence[str],
    over: dict[str, bool | None],
    active_over: bool | None,
) -> bool:
    """Whether the active account AND every measured candidate are at or over
    their own switch lines — the state where "land somewhere healthy" has no
    answer.

    Requires the active account's own verdict to be known (``None`` = no
    readable window): without it we do not know we are in this state, and
    guessing here would relax the landing rule on an ordinary tick. Reads the
    same per-window verdict as the trigger and the landing gate, so the three
    cannot disagree about what "above the threshold" means.
    """
    if not active_over:
        return False
    return _every_candidate_above_threshold(candidates, over)


def _ref(number: str, email: str) -> dict:
    return {"number": int(number), "email": email}


def _api_budget(entry: object) -> tuple[float, float, str, str | None] | None:
    """``(used, limit, month, source)`` of an API-key account with a budget
    and a spend figure (``UsageEntry.api_spend``), else None: an account with
    no budget, or nothing to hold it against, is left exactly as before."""
    from ai_quota_swap import api_spend

    reading = getattr(entry, "api_spend", None)
    state = api_spend.budget_state(reading)
    if state is None:
        return None
    month = reading.get("month") if isinstance(reading.get("month"), str) else ""
    source = reading.get("source") if isinstance(reading.get("source"), str) else None
    return state[0], state[1], month, source


def _limit_reason(entry: object) -> str | None:
    """Why an API-key account is at its limit by its own figures: ``budget``,
    ``credit-spent`` or ``credit-expired`` (api_spend.limit_reason); None
    when it is not. A latched limit is not counted here: the key stays a
    candidate so that the engine says why it does not enter it."""
    from ai_quota_swap import api_spend

    return api_spend.limit_reason(getattr(entry, "api_spend", None), latched=False)


def _over_budget(entry: object) -> bool:
    """At its monthly budget, or its credit spent or expired: whichever is
    reached first applies (docs/design/api-key-sessions.md, "Credit")."""
    return _limit_reason(entry) is not None


def key_entry_hold(reading: object, *, now: float, record: object = None) -> str | None:
    """Why the engine would not enter an API key now, from its reading (and
    account record) alone: ``key-no-limit`` with neither a budget nor a
    credit (decision A2), ``spend-unknown`` with no spend figure from the
    last 20 minutes (A4), ``limit-latched`` when a limit reached earlier
    still holds (A5, the reading's ``latched``), ``key-left`` while another
    key's brake holds every other key (A10, the reading's ``key_left``);
    None when it may. The engine's own check (``_enterable_keys``) asks its
    state for the latch; the dashboard's "Next best" asks this."""
    from ai_quota_swap import api_spend

    if not api_spend.has_limit(reading, record):
        return "key-no-limit"
    if api_spend.limit_reason(reading, latched=False) is None and api_spend.latch_of(reading):
        return "limit-latched"
    if api_spend.key_left_of(reading):
        return "key-left"
    if api_spend.engine_limit_reason(reading, now=now, limited=True) == api_spend.SPEND_UNKNOWN:
        return "spend-unknown"
    return None


@dataclass(frozen=True)
class Candidates:
    """The accounts one tick may switch to, each list in rotation order.

    ``considered`` is every rotation account but the active one and those
    set aside; ``oauth`` the subscription logins among them; ``api_key`` the
    API-key accounts the settings let in, less any at its budget.
    """

    considered: tuple[str, ...]
    oauth: tuple[str, ...]
    api_key: tuple[str, ...]


def rotation_candidates(
    switchable: Sequence[str],
    current: str | None,
    *,
    set_aside: Collection[str],
    kind_of: Callable[[str], str],
    include_api_key_accounts: bool,
    entries: Mapping[str, object] | None = None,
) -> Candidates:
    """Which accounts a tick considers as switch targets: the engine's rule,
    pure, so the dashboard's "Next best" list asks the same question.

    ``switchable`` is the provider's rotation (``switchable_account_numbers``:
    a saved login, not disabled). Left out: ``current``; accounts in
    ``set_aside`` (the engine's quarantine: they need re-login); API-key
    accounts unless ``include_api_key_accounts``, and then any at its budget
    (``entries`` holds their spend readings). ``kind_of`` is
    ``account_kind_for``.
    """
    entries = entries or {}
    considered = tuple(n for n in switchable if n != current and n not in set_aside)
    kinds = {n: kind_of(n) for n in considered}
    oauth_accounts = tuple(n for n in considered if kinds[n] != "api_key")
    api_accounts = (
        tuple(
            n for n in considered
            if kinds[n] == "api_key" and not _over_budget(entries.get(n))
        )
        if include_api_key_accounts
        else ()
    )
    return Candidates(considered, oauth_accounts, api_accounts)


# `_maybe_use_reset`'s answer in a dry run that planned a reset: the tick ends.
_RESET_PLANNED = object()
# `_perform`'s answer for a target that turned out unusable (an API-key slot
# that cannot give a key): nothing changed, try the next candidate.
_SKIPPED = object()


def _headroom_by_account(
    usage: dict[str, dict | str | None], models: tuple[str, ...]
) -> dict[str, float | None]:
    """Per-account headroom derived from decision values."""
    return {
        num: oauth.account_headroom(
            value if isinstance(value, dict) else None, models
        )
        for num, value in usage.items()
    }


class AutoSwitchEngine:
    """Threshold-policy auto-switcher over one provider's switcher (an
    ``providers.EngineHost``: :class:`ClaudeAccountSwitcher` or ``CodexSwitcher``).

    ``on_event`` receives every :class:`AutoSwitchEvent`; exceptions it raises
    are not caught (a broken frontend should fail loudly in tests). ``clock``
    is wall time (persisted cooldown timestamps must survive processes).
    """

    def __init__(
        self,
        switcher: ClaudeAccountSwitcher,
        settings: AutoSwitchSettings,
        on_event: Callable[[AutoSwitchEvent], None],
        *,
        dry_run: bool = False,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.switcher = switcher
        self.settings = settings
        # Model(s) whose per-model weekly limit also binds the switch decision
        # (empty = account-wide 5h/7d only). ``settings.model`` is a comma-
        # separated list ("Fable", "Opus,Sonnet", "all"); parse once here and
        # pass everywhere usage windows are read — decisions, cadence, and
        # reset scheduling must all see the same axes.
        self._models = parse_model_names(settings.model)
        # Poll plans written by the collector must key on the same lines/
        # models the engine decides with (CLI overrides included), not on
        # whatever the settings file happens to say.
        # The fleet MINIMUM, not the global: poll_policy's urgent mode fires
        # at `new_pct >= threshold - 15`, so the lowest line in the fleet is
        # the one that decides when collection must already be tight. Taking
        # the minimum can only make collection earlier, never lazier — the
        # safe direction when accounts disagree about where their line is.
        switcher.set_poll_policy_inputs(
            self._min_effective_threshold(), settings.weekly_threshold, self._models
        )
        self.on_event = on_event
        self.dry_run = dry_run
        self.state_path = state_path or (switcher.backup_dir / STATE_FILENAME)
        self.clock = clock
        self._stop = threading.Event()
        # Cuts the current inter-tick sleep short (a session threshold change
        # from the TUI should show a fresh decision now, not next interval).
        self._wake = threading.Event()
        self._unhealthy_ticks = 0
        self._health_account: str | None = None
        # Both set per tick: a known-reset sleep target, and whether a BLOCKED
        # outcome is static enough (truly exhausted / no candidates) to wait
        # longer than the normal interval.
        self._sleep_until_ts: float | None = None
        self._blocked_wait_long = False
        # Idle-hold: when the active token expired while Claude Code owns it
        # (and is therefore idle), crawl instead of counting unhealthy ticks.
        # ``_idle_hold_since`` survives across ticks (elapsed-time cap);
        # ``_idle_hold_slow`` is per-tick like ``_blocked_wait_long``.
        self._idle_hold_since: float | None = None
        self._idle_hold_slow = False
        # Whether this hold episode has written its "dead refresh token?"
        # warning (once per episode, never once per tick).
        self._idle_hold_warned = False
        # The open offline episode, or None: ``{"since", "detail",
        # "failures"}``, persisted as ``offline`` in the state file so `--once`
        # runs share one episode. ``_net`` is this check's verdict: "online",
        # "offline", or None while no read said either way.
        self._offline: dict | None = None
        self._offline_loaded = False
        # Checks in a row whose reads failed while the host took a connection,
        # before an episode opens on the second: ``{"count", "failures",
        # "detail", "at"}``, persisted as ``offlineSuspect``.
        self._suspect: dict | None = None
        self._records_unchecked = False
        self._net: str | None = None
        self._collect_started: float | None = None
        # This check's reads, gathered after each collection call: whether
        # one worked or the server answered one, and account -> what a read
        # that failed without an answer said (``_observe_reads``).
        self._pass_answered = False
        self._pass_failed: dict[str, str] = {}
        # The reachability check's last answer: (checked at, host, problem).
        self._reach: tuple[float, str, str | None] | None = None
        self._quiet: RepeatFailureFilter | None = None
        # Accounts that stopped being readable, and when: number ->
        # (cause code, since); persisted as ``unreadable``. None until read.
        self._unreadable: dict[str, tuple[str, float]] | None = None
        # One-shot typo guard for ``autoswitch.model``: resolved (and possibly
        # warned) on the first tick where every relevant account has readable
        # usage — adaptive polling legitimately leaves gaps before that.
        self._model_check_done = not self._models
        # (account, month) budget warnings this engine has emitted; the state
        # file carries them across processes, this covers dry-run too.
        self._budget_warned: set[tuple[str, str]] = set()
        # Who runs this engine, for the heartbeat (`qswap status`, `doctor`).
        self.host_label = "qswap auto"
        self._started_at = clock()
        # Whether run_loop drives this engine (a `--once` tick does not), and
        # the keys-off record (its leave time) already warned about (#15).
        self._looping = False
        self._keys_off_warned: float | None = None
        # What this tick's events need for their human text (aliases, how
        # each account stood), attached by `_emit`; and the facts a switch's
        # reason quotes. Neither is ever serialized or read by a decision.
        self._context: EventContext | None = None
        self._tick_cause: dict = {}
        # The account records as this tick read them (budgets, credits).
        self._tick_records: dict = {}
        # Limits reached and latched (``limitLatch``), as this tick read them;
        # a dry run keeps its own in memory.
        self._latches: dict = {}
        self._dry_latches: dict = {}
        # Whether this tick claimed a usage reset (free before paid), and the
        # account whose planned reset it put off for want of a fresh reading.
        self._reset_claimed = False
        self._reset_deferred: str | None = None
        # API keys whose ledger figure this tick's scan could not vouch for
        # (decision EM3): their spend counts as unknown.
        self._ledger_unsure: set[str] = set()
        # The last ledger scan, when it could not cover the period (its
        # ``spendScan`` record): every ledger figure counts as unknown until
        # one does, and the words name why (``api_spend.scan_failure_words``).
        self._scan_failure: dict | None = None
        # Whether this tick wanted an API key (no subscription could take the
        # sessions), and since when checks have (``keyWanted`` in the state
        # file; a dry run keeps it here only): the unreadable hold of EM9.
        self._wanted_key = False
        self._dry_key_wanted: dict | None = None
        self._key_wait_recorded = False
        # Whether this tick could not tell if a key was wanted (the active
        # account unread, the settings unreadable, no managed active
        # account): such a check does not end the wait.
        self._key_wait_undecided = False
        # The state file as this tick read it (the rows quote ``keyLeft``).
        self._tick_state: dict = {}
        # The settings file's stamp and what it said, for the settings a
        # running engine follows (``_follow_settings_file``).
        self._settings_stamp: tuple | None = None

    # -- state file ---------------------------------------------------------

    def _state_lock(self) -> FileLock:
        return _state_lock_for(self.state_path)

    def _read_state(self) -> dict:
        return _read_state_file(self.state_path)

    def _mutate_state(self, mutator: Callable[[dict], None]) -> dict:
        """Read-modify-write the state file under its lock; returns new state.

        The lock prevents two concurrent engines (loop + cron ``--once``) from
        overwriting each other's quarantine/cooldown updates. Never called
        while any other lock is held.
        """
        return _mutate_state_file(self.state_path, mutator)

    # -- usage resets ---------------------------------------------------------

    def _maybe_use_reset(
        self,
        state: dict,
        current: str,
        entries: dict,
        usage: dict,
        thresholds: "ThresholdMap",
        quarantined: set[str],
    ) -> tuple[dict, dict, dict] | None:
        """Spend at most one usage reset this tick, if the policy wants one.

        Runs after collection and before the switch decision, so a refill
        lands in the same tick's decision: an active account brought back
        under its line stays, a refilled peer becomes a target. Returns the
        re-read ``(entries, usage, headroom)`` after a successful claim, None
        otherwise. Only rotation accounts (switchable, not quarantined, OAuth)
        ever spend; an account whose last claim has not been followed by a
        fresh reading is held out (``reset_claim_settled``), and the fleet
        stops after ``MAX_AUTO_RESETS_PER_DAY`` automatic resets a day.
        """
        from ai_quota_swap import resets

        # Nothing to plan unless some reading carries grants: checked first,
        # so a fleet without resets pays no settings read and no clock read
        # (the tick's clock reads are part of its decision snapshot).
        if not any(
            isinstance(u, dict)
            and isinstance(u.get("resets"), dict)
            and u["resets"].get("grants")
            for u in usage.values()
        ):
            return None
        rs = self.switcher.reset_settings()
        if not rs.enabled or rs.auto not in ("active", "last-resort", "on-limit"):
            return None
        now = self.clock()
        if reset_claims_today(state, now) >= MAX_AUTO_RESETS_PER_DAY:
            return None
        rotation = [
            n for n in self.switcher.switchable_account_numbers()
            if n not in quarantined and self.switcher.account_kind_for(n) != "api_key"
        ]
        # On a key the engine entered, the account underneath stands for the
        # active one (the active and last-resort policies key on it), so a
        # reset that becomes usable there is claimed and the return follows.
        current = self._reset_planning_account(current, rotation)
        accounts = rotation if current in rotation else [current, *rotation]

        def plan_on(entries_now: dict, usage_now: dict, claims: dict, at: float):
            settling = [
                n for n in accounts
                if not reset_claim_settled(
                    claims.get(n),
                    entries_now[n].fetched_at if n in entries_now else None,
                    at,
                )
            ]
            views = resets.views_from(
                usage_now,
                claimable=rotation,
                thresholds=thresholds,
                weekly_threshold=self.settings.weekly_threshold,
                accounts=accounts,
                settling=settling,
            )
            return resets.plan_reset(
                views, current=current, settings=rs, watched=self._models, now=at
            )

        claims = state.get("resetClaims")
        plan = plan_on(entries, usage, claims if isinstance(claims, dict) else {}, now)
        if plan is None:
            return None
        if self.dry_run:
            ref = _ref(plan.account, self.switcher.account_email(plan.account))
            self._emit(ResetEvent(account=ref, plan=plan.to_json(), dry_run=True))
            # What a real tick decides next rests on the refill, which a dry
            # run cannot see: the tick ends here rather than also report a
            # switch the reset would have made unnecessary.
            return _RESET_PLANNED

        # Re-read the account before spending: the stored reading can be
        # minutes old (an hour under extended trust), and a reset taken in
        # Claude Code or by another surface meanwhile is invisible in it.
        # Plan again on the fresh numbers; no fresh reading, no spend.
        target = plan.account
        entries = {**entries, **self.switcher.refresh_usage({target})}
        fresh = entries.get(target)
        now = self.clock()
        if fresh is None or fresh.fetched_at is None or now - fresh.fetched_at > RESET_FRESH_READ_S:
            _logger.info("usage reset on account %s deferred: no fresh reading", target)
            # A reset auto mode spends comes before a key (A7, EM4): the key
            # waits for it, at most one cooldown (``reset-pending``).
            self._reset_deferred = target
            return None
        usage = {**usage, target: fresh.decision_value()}
        plan = plan_on(entries, usage, claims if isinstance(claims, dict) else {}, now)
        if plan is None:
            return None
        ref = _ref(plan.account, self.switcher.account_email(plan.account))
        fetched_at = entries[plan.account].fetched_at if plan.account in entries else None

        # Reserve under the state lock: re-check the brake and the account's
        # last claim against the CURRENT file (another engine — the menu
        # bar, the TUI, a cron --once — may have claimed since this tick's
        # snapshot), take the request id from that fresh record, and write
        # the pending record before any POST.
        reserved = reserve_reset_claim(
            self.state_path, plan.account, plan.grant_id,
            at=now, reason=plan.reason, auto=True, host=self.switcher,
            admit=lambda st, previous: (
                reset_claims_today(st, now) < MAX_AUTO_RESETS_PER_DAY
                and reset_claim_settled(previous, fetched_at, now)
            ),
        )
        if not reserved:
            return None
        # Free before paid: whatever the answer, this tick enters no key.
        self._reset_claimed = True
        result = self.switcher.claim_usage_reset(
            plan.account, plan.grant_id, reserved["requestId"]
        )
        try:
            record_reset_claim(
                self.switcher.backup_dir, plan.account,
                {
                    **reserved,
                    "result": result.result,
                    "settled": result.settled,
                    "detail": result.reason or result.detail,
                },
                state_path=self.state_path,
            )
        except Exception as e:  # the pending record still holds the request id
            _logger.warning("could not record usage reset claim: %r", e)
        self._emit(ResetEvent(account=ref, plan=plan.to_json(), result=result.to_json()))
        if not result.ok:
            return None
        # claim_usage_reset already re-read the claimed account; serve the
        # store for everyone else (no extra requests).
        entries = self.switcher.usage_entries_by_account(fetch=set())
        usage = {num: entry.decision_value() for num, entry in entries.items()}
        return entries, usage, _headroom_by_account(usage, self._models)

    def _own_reset_ahead(
        self,
        state: dict,
        current: str,
        entries: Mapping[str, object],
        usage: Mapping[str, object],
        thresholds: "ThresholdMap",
        quarantined: set[str],
        binding: BindingWindow | None,
    ) -> tuple[str, float] | None:
        """``(noun, line)`` when ``resets.beforeSwitch`` holds the switch:
        under ``resets.auto`` ``active`` or ``on-limit``, the active account,
        over its switch line on ``binding``, holds a reset of its own that
        auto mode spends once that window reaches ``resets.threshold``,
        leaving every window under its line (docs/resets.md, "Before
        switching"). None otherwise, and always with the setting off, which
        reads nothing else. Asks the planner with the window's own figure as
        its line, so every other guard (the time left, the kind, the daily
        cap, a claim settling) still applies; a reset whose last claim failed
        or was refused never holds. Neither does a reading the account no
        longer gives (``_reading_holds``). A reset usable only once a limit
        is reached holds only with ``resets.threshold`` 100. Never raises."""
        from ai_quota_swap import resets
        from ai_quota_swap.settings import RESET_BEFORE_SWITCH_MODES

        try:
            own = usage.get(current)
            if binding is None or not (
                isinstance(own, dict)
                and isinstance(own.get("resets"), dict)
                and own["resets"].get("grants")
            ):
                return None
            rs = self.switcher.reset_settings()
            if (
                not rs.before_switch
                or not rs.enabled
                or rs.auto not in RESET_BEFORE_SWITCH_MODES
                or binding.pct >= rs.threshold
            ):
                return None
            now = self.clock()
            if not _reading_holds(entries.get(current), now):
                return None
            if reset_claims_today(state, now) >= MAX_AUTO_RESETS_PER_DAY:
                return None
            rotation = [
                n for n in self.switcher.switchable_account_numbers()
                if n not in quarantined and self.switcher.account_kind_for(n) != "api_key"
            ]
            if current not in rotation:
                return None
            claims = state.get("resetClaims")
            claims = claims if isinstance(claims, dict) else {}
            last = claims.get(current)
            # As _maybe_use_reset plans: every account whose last claim has
            # not been followed by a fresh reading is held out.
            settling = [
                n for n in rotation
                if not reset_claim_settled(
                    claims.get(n), getattr(entries.get(n), "fetched_at", None), now
                )
            ]
            if rs.threshold >= 100:
                # A reset usable only once a limit is reached (#24): auto
                # mode spends it at the limit, where resets.threshold 100
                # spends anyway, so it holds as one usable now does. At any
                # other line it stays banked, as with the setting off.
                usage = {**usage, current: resets.as_at_limit(usage.get(current), now)}
            views = resets.views_from(
                usage, claimable=rotation, thresholds=thresholds,
                weekly_threshold=self.settings.weekly_threshold,
                accounts=rotation, settling=settling,
            )
            plan = resets.plan_reset(
                views, current=current, settings=replace(rs, threshold=binding.pct),
                watched=self._models, now=now,
            )
            if plan is None or plan.account != current or plan.window != binding.label:
                return None
            for label, pct in plan.projected.items():
                if pct >= window_line(label, thresholds[current], self.settings.weekly_threshold):
                    return None
            if (
                isinstance(last, dict)
                and last.get("result") != "reset"
                and last.get("grantId") in (None, plan.grant_id)
            ):
                return None  # its claim failed or was refused: the line stands
            return plan.noun, float(rs.threshold)
        except Exception as e:  # the line stands; never cost the tick
            _logger.debug("could not tell whether the active account's reset comes first: %r", e)
            return None

    def _reset_planning_account(self, current: str, rotation: Sequence[str]) -> str:
        """The account the reset planner treats as active: the subscription
        underneath a key the engine entered, else ``current``. On a key the
        user entered nothing changes (only the expiry runway spends)."""
        if self._helper_key_mode(current) != "engine":
            return current
        underneath_of = getattr(self.switcher, "underneath_account_number", None)
        try:
            under = underneath_of() if callable(underneath_of) else None
        except Exception:
            under = None
        return under if under is not None and under in rotation else current

    def _reset_in_flight(self, state: dict, entries: Mapping[str, object]) -> bool:
        """Whether a usage reset claim on any account may still be on its
        way, or answered with a reset whose refill has not been read yet
        (:func:`reset_refill_unread`): either may give a subscription room,
        so the engine does not enter an API key on the reading before it."""
        claims = state.get("resetClaims")
        if not isinstance(claims, dict):
            return False
        now = self.clock()
        return any(
            reset_claim_in_flight(record, fetched, now)
            or reset_refill_unread(record, fetched, now)
            for num, record in claims.items()
            for fetched in (getattr(entries.get(str(num)), "fetched_at", None),)
        )

    def _kept_resets(
        self,
        state: dict,
        entries: Mapping[str, object],
        usage: Mapping[str, object],
        thresholds: "ThresholdMap",
        quarantined: set[str],
        current: str,
    ) -> list:
        """The usable resets the planner keeps this tick
        (``resets.kept_resets``), on the views it plans on. Never raises."""
        from ai_quota_swap import resets

        try:
            rs = self.switcher.reset_settings()
            now = self.clock()
            views, planning = _reset_views(
                self.switcher, state, entries, usage, thresholds,
                self.settings.weekly_threshold, quarantined,
                self._reset_planning_account(current, [
                    n for n in self.switcher.switchable_account_numbers()
                    if n not in quarantined and self.switcher.account_kind_for(n) != "api_key"
                ]),
                now,
            )
            return resets.kept_resets(
                views, current=planning, settings=rs, watched=self._models, now=now,
                claims_today=reset_claims_today(state, now),
                daily_cap=MAX_AUTO_RESETS_PER_DAY,
            )
        except Exception as e:  # words only; never cost the tick
            _logger.debug("could not tell which usage resets are kept: %r", e)
            return []

    def _label_of(self, num: str) -> str:
        """``#1 personal`` or ``#1 a@example.com``, for event text."""
        from ai_quota_swap.autolog import number_label

        try:
            email = self.switcher.account_email(num) or ""
        except Exception:
            email = ""
        return number_label(num, email, self._context)

    # -- quarantine -----------------------------------------------------------

    def _quarantine(self, number: str, email: str, reason: str) -> None:
        creds = self.switcher.read_account_credentials(number, email)
        fingerprint = self.switcher.credential_fingerprint(creds) if creds else None

        def add(state: dict) -> None:
            state.setdefault("quarantine", {})[number] = {
                "email": email,
                "reason": reason,
                "at": _now_iso(),
                "refreshTokenFingerprint": fingerprint,
            }

        self._mutate_state(add)
        if self._context is not None and self._context.accounts:
            # The rest of this tick's text sees it as set aside too.
            self._context = replace(self._context, accounts=tuple(
                replace(v, state="needs-relogin", set_aside=reason) if v.number == number else v
                for v in self._context.accounts
            ))
        recover = getattr(self.switcher, "recover_hint", None)
        self._emit(QuarantineEvent(
            number=number, email=email, reason=reason,
            recover=recover if isinstance(recover, str) else "",
        ))

    def _release_recovered_quarantines(self, state: dict) -> dict:
        """Drop quarantine entries whose credential was replaced since.

        A changed refresh-token fingerprint (or a removed/re-added slot) means
        the user re-logged in and re-captured the account — the dead lineage
        is gone, so it re-enters rotation.
        """
        quarantine = state.get("quarantine")
        if not isinstance(quarantine, dict) or not quarantine:
            return state
        to_release: list[tuple[str, str, str]] = []
        for number, entry in quarantine.items():
            email_now = self.switcher.account_email(number)
            if not email_now or email_now != entry.get("email"):
                to_release.append(
                    (number, entry.get("email", ""), "account-replaced")
                )
                continue
            creds = self.switcher.read_account_credentials(number, email_now)
            fingerprint = (
                self.switcher.credential_fingerprint(creds) if creds else None
            )
            if fingerprint != entry.get("refreshTokenFingerprint"):
                to_release.append((number, email_now, "credentials-replaced"))
        if not to_release:
            return state

        def drop(s: dict) -> None:
            q = s.get("quarantine")
            if isinstance(q, dict):
                for number, _, _ in to_release:
                    q.pop(number, None)

        state = self._mutate_state(drop)
        for number, email, reason in to_release:
            self._emit(UnquarantineEvent(number=number, email=email, reason=reason))
        return state

    # -- freshening -----------------------------------------------------------

    def _freshen_target(self, number: str, email: str) -> str:
        """Ensure a candidate's stored token outlives Claude Code's 5-min
        refresh buffer before it gets activated.

        Returns ``"ok"``, ``"invalid_grant"`` (dead lineage — quarantine),
        ``"identity-conflict"`` (alive but authenticates as a different
        account — quarantine, do not activate), ``"transient"`` (network
        trouble — try again next tick) or ``"skip-live-session"``. Only ever
        touches the slot's *backup* store; the active credential belongs to
        Claude Code.
        """
        if self.switcher.account_kind_for(number) == "api_key":
            return "ok"  # API keys don't expire/refresh
        if self.switcher.live_session_pids_for(number, email):
            # A live `qswap run` session owns this account's token in its own
            # profile. Auto-activating it as the default login too would put
            # one rotating refresh token in two config dirs (the stale-copy
            # failure class) with nobody reading the warning — and its quota
            # is already being consumed by that session anyway. Manual
            # switch_to keeps its warn-and-proceed behavior; auto skips.
            return "skip-live-session"
        creds = self.switcher.read_account_credentials(number, email)
        if not creds:
            return "transient"
        try:
            expires_at = self.switcher.credential_expires_at_ms(creds)
        except CredentialFormatError:
            return "invalid_grant"
        now_ms = self.clock() * 1000
        near_expiry = (
            isinstance(expires_at, (int, float))
            and now_ms + FRESHEN_BUFFER_MS >= expires_at
        )
        if not near_expiry:
            return "ok"
        # The consume gate serializes every backup-rt POST (the recovery
        # branch in `_fetch_active_usage` is a second call site, under the
        # same per-slot consume lock):
        # it re-reads under the slot lock (our snapshot may be superseded),
        # consults the session profile for a newer generation, and persists
        # via fingerprint CAS — so a freshen racing the collector (or a
        # sibling surface) can no longer double-consume one grant.
        outcome = self.switcher.consume_backup_grant(number, email, creds)
        if outcome.error is None and outcome.credentials:
            # The gate already persisted the successor (or adopted a racing
            # writer's newer lineage) under its own lock.
            if self._note_token_identity(number, outcome.token_account):
                # The slot's stored credential authenticates as a *different*
                # account — activating it would put the user on the wrong
                # account with every gauge reading normal. Not a viable
                # target; the caller quarantines it (released automatically
                # once the credential is replaced by a re-add).
                return "identity-conflict"
            return "ok"
        if outcome.error in ("invalid_grant", "no_refresh_token"):
            return "invalid_grant"
        if outcome.error in _SYSTEMIC_STATUSES:
            # Deterministic conditions, not network trouble: every candidate
            # refuses identically and keeps refusing until something outside
            # this process changes — the shell for store-unmirrored (an
            # inherited CLAUDE_SECURESTORAGE_CONFIG_DIR), our OAuth client
            # registration for invalid_client. Reported distinctly so the tick
            # error names the real cause instead of "(network?)", which would
            # send the user to check a connection that is fine.
            return outcome.error
        return "transient"

    def _note_token_identity(
        self, number: str, token_account: dict | None
    ) -> bool:
        """Use the token endpoint's free identity to verify/backfill a slot.

        The refresh grant just ran against the slot's own stored credential,
        so ``token_account`` (when the server includes it) names who that
        credential really is. Returns True on a *conflict*: the credential
        authenticates under a different organization than the slot records
        (org compared first, whenever both sides record one), or as a
        different account uuid. An empty slot uuid (blank-uuid records from
        older versions, add-token placeholders) is backfilled — but only
        when no org conflict exists: a wrong-org credential is evidence the
        slot holds the wrong account, and backfilling *its* uuid would
        poison the slot's identity record (backfill never rewrites a
        non-empty uuid, so that corruption would be sticky).

        ``_parse_token_account`` already enforces a strict boundary, but this
        identity is opportunistic — re-check types here so malformed data can
        never break the freshen that carried it (the successor credential is
        already persisted by the time this runs).
        """
        if not isinstance(token_account, dict):
            return False
        ta_uuid = token_account.get("uuid")
        if not isinstance(ta_uuid, str) or not ta_uuid.strip():
            return False
        ta_uuid = ta_uuid.strip()
        slot_identity = self.switcher.account_identity(number)
        ta_org = token_account.get("organizationUuid")
        slot_org = slot_identity.get("organizationUuid") or ""
        if isinstance(ta_org, str) and ta_org and slot_org and ta_org != slot_org:
            return True
        if not slot_identity.get("uuid"):
            try:
                self.switcher.backfill_account_uuid(number, ta_uuid)
            except Exception as e:  # never let bookkeeping break a freshen
                _logger.debug("uuid backfill failed for account %s: %r", number, e)
            return False
        return slot_identity["uuid"] != ta_uuid

    # -- the network ------------------------------------------------------------
    #
    # Offline or not, from this check's usage reads (``_observe_reads``), and
    # when they say neither, from the usage host (``host_unreachable``). The
    # episode, its two log lines and the held-back failure lines live here;
    # what the tick does while offline is in ``_tick_inner``'s unreadable
    # branch.
    #
    # An episode opens at once when reads fail and the host takes no
    # connection, or when no read was due and it takes none (unless a read
    # worked within RECENT_READ_S); when the host does take a connection, it
    # opens on the second check in a row whose reads fail (``offlineSuspect``).
    # It ends on a read that works, or on the host answering when no read it
    # failed is still waiting out its backoff. Reads it failed skip the rest
    # of their backoff once, when the host answers again after it did not.

    def _observe_reads(self, entries: Mapping[str, object]) -> None:
        """Gather what this check's usage reads said, after each collection
        call.

        A read is this check's when it was attempted since collection began;
        one another process still has in flight is not counted. Gathered per
        call, not judged on the last call's entries alone: a later call can
        overlay a state (an expired active token) on a row whose read failed
        moments earlier in the same check. A token refresh that failed
        (``refresh-failed``) is no usage read, and says nothing either way:
        the token host is not the usage host.
        """
        started = self._collect_started
        if started is None:
            return
        for num, entry in entries.items():
            if getattr(entry, "sentinel", None) is not None:
                continue
            last_error = getattr(entry, "last_error", None)
            if last_error is None:
                fetched = _number(getattr(entry, "fetched_at", None))
                if fetched is not None and fetched >= started:
                    self._pass_answered = True
                continue
            if last_error == "refresh-failed":
                continue
            attempted = _number(getattr(entry, "last_attempt_at", None))
            if attempted is None or attempted < started:
                continue
            claimed = getattr(entry, "claimed", None)
            # The collection's own instant, not a fresh clock read: a tick's
            # clock reads are part of its decision snapshot.
            if callable(claimed) and claimed(started):
                continue
            cause = entry.network_failure() if hasattr(entry, "network_failure") else None
            if cause is not None:
                self._pass_failed[str(num)] = cause
            elif _server_answered(last_error, getattr(entry, "error_detail", None)):
                self._pass_answered = True

    def _pass_network(self) -> tuple[str | None, str | None, int]:
        """``(verdict, what failed, reads failed)`` for this check's reads:
        ``"online"`` once a read succeeded or the server answered one,
        ``"offline"`` when none did and one failed without an answer, None
        when no read said either way (nothing was due, or every result was a
        state such as an expired token)."""
        if self._pass_answered:
            return "online", None, 0
        if self._pass_failed:
            first = min(self._pass_failed, key=lambda n: (0, int(n)) if n.isdigit() else (1, n))
            return "offline", self._pass_failed[first], len(self._pass_failed)
        return None, None, 0

    def _check_instant(self) -> float:
        return self._collect_started if self._collect_started is not None else self.clock()

    def _follow_network(self, entries: Mapping[str, object], *, again: bool = False) -> bool:
        """Note this check's verdict (``_net``) and open or end the offline
        episode. True when the host answers again after it did not and reads
        the episode failed were let through: the caller reads once more, now,
        and calls again with ``again``."""
        self._drop_stale_records()
        verdict, detail, failed = self._pass_network()
        if verdict == "online":
            self._forget_reach(problem=True)  # a read worked: the host is there
            self._net = "online"
            self._end_offline()
            self._clear_suspect()
            return False
        if verdict == "offline":
            self._forget_reach(problem=False)  # a read failed: ask the host again
            problem = self._usage_host_problem()
            detail = detail or "network"
            if self._offline is not None:
                self._note_offline(detail, failed, entries, probe_failed=problem is not None)
            elif problem is not None:
                # Reads fail and the host takes no connection: offline now.
                self._note_offline(detail, failed, entries, probe_failed=True)
            elif self._suspect_check(detail, failed) >= 2:
                # The host takes a connection but reads have failed on two
                # checks in a row: a half-open network, offline all the same.
                suspect = self._suspect or {}
                self._clear_suspect()
                self._note_offline(
                    detail, int(suspect.get("failures") or failed), entries,
                    probe_failed=False,
                )
            else:
                # One failing check, the host answering: not offline yet.
                self._net = None
                return False
            self._net = "offline"
            return False
        if self._offline is None:
            self._net = None  # the unreadable branch asks the host if it must
            return False
        problem = self._usage_host_problem()
        if problem is not None:
            self._note_offline(self._offline["detail"], 0, entries, probe_failed=True)
            self._net = "offline"
            return False
        waiting = self._network_waiting(entries)
        if not waiting:
            # Nothing the episode failed is waiting out a backoff: the host
            # taking a connection is the evidence.
            self._net = "online"
            self._end_offline()
            return False
        if not again and self._offline.get("probeFailed"):
            # The host answers again after it did not: the reads it failed are
            # taken now, once, rather than at the end of their backoff.
            self._offline["probeFailed"] = False
            self._save_offline()
            if self._lift_network_backoff(waiting):
                return True
        # A TCP connection is not a read: the episode ends on a read.
        self._note_offline(self._offline["detail"], 0, entries, probe_failed=False)
        self._net = "offline"
        return False

    def _offline_now(self, entries: Mapping[str, object]) -> bool:
        """Whether this check is offline, asking the usage host when no read
        said either way: before an unreadable active account counts toward
        failover, or a long idle hold is taken for a dead token. A read that
        worked within ``RECENT_READ_S`` outranks the host's silence."""
        if self._net is None:
            problem = self._usage_host_problem()
            if problem is None or self._read_worked_recently(entries):
                self._net = "online"
            else:
                self._net = "offline"
                self._note_offline(problem, 0, entries, probe_failed=True)
        return self._net == "offline"

    def _read_worked_recently(self, entries: Mapping[str, object]) -> bool:
        """Whether an account's latest read worked within ``RECENT_READ_S``."""
        cutoff = self._check_instant() - RECENT_READ_S
        for entry in entries.values():
            if getattr(entry, "sentinel", None) is not None or getattr(entry, "last_error", None):
                continue
            fetched = _number(getattr(entry, "fetched_at", None))
            if fetched is not None and fetched >= cutoff:
                return True
        return False

    def _usage_host_problem(self) -> str | None:
        """``host_unreachable`` for the provider's usage host, its answer
        reused for ``REACHABILITY_TTL_S`` on this engine's clock."""
        host = getattr(self.switcher, "usage_host", None)
        host = host if isinstance(host, str) and host else oauth.USAGE_HOST
        now = self.clock()
        cached = self._reach
        if cached is not None and cached[1] == host and 0 <= now - cached[0] < REACHABILITY_TTL_S:
            return cached[2]
        try:
            problem = host_unreachable(host)
        except Exception as e:  # a broken check must not cost the tick
            _logger.debug("reachability check failed: %r", e)
            problem = None
        self._reach = (now, host, problem)
        return problem

    def _forget_reach(self, *, problem: bool) -> None:
        """Drop the reachability check's cached answer when a read just said
        the opposite: ``problem`` True drops a cached "unreachable"."""
        if self._reach is not None and (self._reach[2] is not None) == problem:
            self._reach = None

    def _network_waiting(self, entries: Mapping[str, object]) -> set[str]:
        """The accounts whose last read failed for want of a network and
        that are still waiting out its backoff: what a lift could release."""
        now = self._check_instant()
        return {
            num for num in self._network_failed(entries)
            if getattr(entries[num], "in_backoff", None) is not None
            and entries[num].in_backoff(now)
        }

    @staticmethod
    def _network_failed(entries: Mapping[str, object]) -> set[str]:
        """The accounts whose last read failed for want of a network. A state
        laid over the row (an expired active token) does not hide it: that
        row's refresh is what the network has to come back for."""
        return {
            str(num) for num, entry in entries.items()
            if getattr(entry, "sentinel", None) != USAGE_API_KEY
            and callable(getattr(entry, "network_failure", None))
            and entry.network_failure() is not None
        }

    def _lift_network_backoff(self, nums: set[str]) -> bool:
        """Let the reads the episode failed be taken now, at most one per
        account a minute (``OFFLINE_RETRY_S``); whether any was let through.
        A timed-out read is never let through early (the store's rule): a
        host that takes connections but times out reads is not back."""
        lift = getattr(self.switcher, "lift_network_backoff", None)
        if not callable(lift) or not nums:
            return False
        try:
            return bool(lift(nums, attempted_before=self.clock() - OFFLINE_RETRY_S))
        except Exception as e:  # the backoff then runs out by itself
            _logger.debug("could not lift the network backoff: %r", e)
            return False

    def _suspect_check(self, detail: str, failed: int) -> int:
        """Count a check whose reads failed while the host takes a
        connection; how many in a row now (``offlineSuspect``)."""
        suspect = self._suspect or {"count": 0, "failures": 0}
        suspect = {
            "count": int(suspect.get("count") or 0) + 1,
            "failures": int(suspect.get("failures") or 0) + failed,
            "detail": detail,
            "at": self._check_instant(),
        }
        self._suspect = suspect
        self._save_state_key("offlineSuspect", suspect)
        return suspect["count"]

    def _clear_suspect(self) -> None:
        if self._suspect is not None:
            self._suspect = None
            self._save_state_key("offlineSuspect", None)

    def _load_offline(self, state: dict) -> None:
        """Take over an episode the state file holds (an earlier ``--once``
        run, or this engine's previous process), once per engine, before the
        check's reads: its held-back failure lines stay held back. A record
        not touched for ``2 * IDLE_HOLD_MAX_S`` is dropped, as the health
        counters are: it describes a network long since back or gone."""
        if self._offline_loaded:
            if self._offline is not None:
                self._quiet_repeats(self._offline.get("logged") or ())
            return
        self._offline_loaded = True
        # No clock read here (a tick's clock reads are its decision snapshot):
        # whether a loaded record is still fresh is checked after the check's
        # collection, on its instant (``_drop_stale_records``).
        self._records_unchecked = True
        stored = state.get("offlineSuspect")
        if isinstance(stored, dict) and self._suspect is None:
            self._suspect = dict(stored)
        stored = state.get("offline")
        if self._offline is None and isinstance(stored, dict):
            since = _number(stored.get("since"))
            if since is not None:
                failures = stored.get("failures")
                detail = stored.get("detail")
                logged = stored.get("logged")
                self._offline = {
                    "since": since,
                    "detail": detail if isinstance(detail, str) and detail else "network",
                    "failures": failures if isinstance(failures, int)
                    and not isinstance(failures, bool) and failures >= 0 else 0,
                    "logged": sorted(str(n) for n in logged) if isinstance(logged, list) else [],
                    "probeFailed": stored.get("probeFailed") is True,
                    "at": _number(stored.get("at")),
                }
        if self._offline is not None:
            self._quiet_repeats(self._offline.get("logged") or ())

    def _drop_stale_records(self) -> None:
        """Drop a loaded offline record (or suspect count) not stamped for
        ``2 * IDLE_HOLD_MAX_S``, without a line: it describes a network long
        since back, or gone with a process that stopped."""
        if not self._records_unchecked:
            return
        self._records_unchecked = False
        now = self._check_instant()
        if self._suspect is not None and not _fresh_record(self._suspect, now):
            self._clear_suspect()
        if self._offline is not None and not _fresh_record(self._offline, now):
            self._offline = None
            self._release_quiet()
            self._save_offline()

    def _note_offline(
        self, detail: str, failed: int, entries: Mapping[str, object], *, probe_failed: bool,
    ) -> None:
        """Open the offline episode (its one WARNING line), or count this
        check's failed reads toward the open one."""
        now = self._check_instant()
        if self._offline is None:
            # Accounts whose failure line is already written: this check's,
            # and any whose last read failed the same way before.
            logged = sorted(set(self._pass_failed) | self._network_failed(entries))
            self._offline = {
                "since": now, "detail": detail, "failures": failed, "logged": logged,
                "probeFailed": probe_failed, "at": now,
            }
            _logger.warning(
                "Offline: %s usage reads are failing (%s); auto-switch waits for "
                "the network and does not fail over meanwhile",
                self._display_name(), detail,
            )
            self._quiet_repeats(logged)
            self._save_offline()
            return
        episode = self._offline
        changed = bool(failed) or (probe_failed and not episode.get("probeFailed"))
        episode["failures"] = int(episode.get("failures") or 0) + failed
        if probe_failed:
            episode["probeFailed"] = True
        self._quiet_repeats(episode.get("logged") or ())
        if self._quiet is not None and set(self._quiet.logged) != set(episode.get("logged") or ()):
            episode["logged"] = sorted(self._quiet.logged)
            changed = True
        if changed or now - float(episode.get("at") or now) >= RECORD_TOUCH_S:
            episode["at"] = now
            self._save_offline()

    def _end_offline(self) -> None:
        """End the open offline episode with its one INFO line: how long it
        lasted and how many reads failed."""
        episode, self._offline = self._offline, None
        self._release_quiet()
        if episode is None:
            return
        from ai_quota_swap.autolog import duration_text

        failures = int(episode.get("failures") or 0)
        _logger.info(
            "Back online: %s usage reads work again after %s offline; %d %s failed meanwhile",
            self._display_name(),
            duration_text(max(0.0, self.clock() - float(episode["since"]))),
            failures, "read" if failures == 1 else "reads",
        )
        self._save_offline()

    def _save_offline(self) -> None:
        self._save_state_key("offline", dict(self._offline) if self._offline is not None else None)

    def _save_state_key(self, key: str, value: object) -> None:
        """Set (or, with None, drop) one key of the state file; bookkeeping
        that never costs the tick, and that a dry run keeps in memory."""
        if self.dry_run:
            return

        def store(state: dict) -> None:
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value

        try:
            self._mutate_state(store)
        except Exception as e:  # the record lives on in memory
            _logger.debug("could not record %s: %r", key, e)

    def _quiet_repeats(self, logged: Collection[str]) -> None:
        """Hold back repeated failure lines while the episode is open:
        ``logged`` are the accounts whose line is already written."""
        if self._quiet is None:
            self._quiet = RepeatFailureFilter(self._provider_id(), logged)
            _logger.addFilter(self._quiet)
        self._quiet.touch()

    def _release_quiet(self) -> None:
        if self._quiet is not None:
            _logger.removeFilter(self._quiet)
            self._quiet = None

    def _offline_event(self) -> NoSwitchEvent:
        episode = self._offline or {"since": self.clock(), "detail": "network"}
        since = _iso_at(float(episode["since"]))
        return NoSwitchEvent(
            reason="offline",
            detail=f"{episode['detail']} since {since}",
            since=since,
            cause=str(episode["detail"]),
        )

    # -- saved logins that end ---------------------------------------------------

    def _login_left(
        self, entries: Mapping[str, object], settings: AutoSwitchSettings
    ) -> dict[str, float]:
        """Seconds until each account's saved login ends (negative once its
        end date has passed), from ``UsageEntry.login_expires_at``, which the
        collector reads from the credentials it already holds. Empty with
        autoswitch.watchLoginExpiry off; an account without an end date (an
        API key, a setup-token, Codex) is absent. No clock read of its own:
        the collection's instant."""
        if not getattr(settings, "watch_login_expiry", True):
            return {}
        now = self._collect_started if self._collect_started is not None else self.clock()
        left: dict[str, float] = {}
        for num, entry in entries.items():
            ends = _number(getattr(entry, "login_expires_at", None))
            if ends is not None:
                left[str(num)] = ends - now
        return left

    def _login_ending_hold(self, current: str, entries: Mapping[str, object]) -> TickOutcome:
        """The active account's login is about to end and no account with
        room has a login that lasts: stay, and say why and what renews it."""
        ends = _number(getattr(entries.get(current), "login_expires_at", None))
        when = f" at {_iso_at(ends)}" if ends is not None else ""
        now = self._collect_started if self._collect_started is not None else self.clock()
        self._emit(NoSwitchEvent(
            reason="login-ending",
            detail=(
                f"account {current}'s login ends{when}, and no account with room has "
                "a login that lasts longer"
            ),
            account=str(current),
            login_ends_at=ends,
            login_left_s=ends - now if ends is not None else None,
        ))
        return TickOutcome.NO_ACTION

    # -- accounts that stop being readable ---------------------------------------
    #
    # One log line when an account stops being readable for a reason that
    # will not clear by itself (what was seen, and the step that fixes it),
    # and one when a read works again. Network trouble, rate limits and an
    # idle expired token are not such reasons.

    def _log_name(self, num: str) -> str:
        """``Account 3`` (``Codex account 3``), opening a log line: the log
        names accounts by number only, as its fetch lines do."""
        if self._provider_id() == "claude":
            return f"Account {num}"
        return f"{self._display_name()} account {num}"

    def _login_step(self, num: str) -> str:
        """The step that renews a refused or lapsed login, for a log line."""
        hint = getattr(self.switcher, "recover_hint", None)
        if self._provider_id() != "claude" and isinstance(hint, str) and hint:
            return hint
        return f"To fix it, run: qswap login {num}"

    def _unreadable_cause(
        self, num: str, entry: object, quarantine: Mapping, now: float
    ) -> tuple[str, str, str] | None:
        """``(code, what was seen, what to do)`` when ``num`` cannot be read
        for a reason that will not clear by itself, else None."""
        sentinel = getattr(entry, "sentinel", None)
        if sentinel == USAGE_API_KEY:
            return None
        expires = _number(getattr(entry, "login_expires_at", None))
        lapsed = (
            f"its login reached its end date ({_iso_at(expires)})"
            if expires is not None and expires <= now else ""
        )
        last_error = getattr(entry, "last_error", None)
        record = quarantine.get(num) if isinstance(quarantine, Mapping) else None
        if isinstance(record, dict) and record.get("reason") == "identity-conflict":
            code, seen = "identity", "its saved login signs in as another account"
        elif isinstance(record, dict) or sentinel == USAGE_RELOGIN_REQUIRED:
            why = (record or {}).get("reason") if isinstance(record, dict) else last_error
            code = "refused"
            if why == "no_refresh_token":
                seen = "its saved login has no refresh token"
            else:
                seen = f"its token refresh was refused ({why or 'invalid_grant'})"
        elif sentinel == USAGE_KEYCHAIN_UNAVAILABLE:
            return (
                "keychain", "the Keychain could not be read (locked or busy)",
                "Reads resume by themselves once the Keychain can be read",
            )
        elif sentinel == USAGE_FOREIGN_CREDENTIAL:
            switch = "qswap codex switch" if self._provider_id() == "codex" else "qswap switch"
            return (
                "foreign", "the live login belongs to another account",
                f"Switching to it repairs it: {switch} {num}",
            )
        elif getattr(entry, "error_detail", None) == oauth.REFUSED_AFTER_REFRESH:
            code, seen = "refused-after-refresh", (
                "the usage endpoint refused a freshly renewed token (HTTP 401)"
            )
        elif lapsed and sentinel is None and _auth_refusal(
            last_error, getattr(entry, "error_detail", None)
        ):
            code, seen, lapsed = "lapsed", lapsed, ""
        else:
            return None
        if lapsed:
            seen = f"{seen}; {lapsed}"
        return code, seen, self._login_step(num)

    def _note_readability(self, entries: Mapping[str, object], state: dict) -> None:
        """Write the line for each account that stopped being readable this
        check, and for each that was read again since it did."""
        try:
            self._note_readability_inner(entries, state)
        except Exception as e:  # log lines only; never cost the tick
            _logger.debug("could not follow account readability: %r", e)

    def _note_readability_inner(self, entries: Mapping[str, object], state: dict) -> None:
        if self._unreadable is None:
            stored = state.get("unreadable")
            self._unreadable = {
                str(num): (str(item[0]), float(item[1]))
                for num, item in (stored.items() if isinstance(stored, dict) else ())
                if isinstance(item, list) and len(item) == 2 and _number(item[1]) is not None
            }
        quarantine = state.get("quarantine")
        quarantine = quarantine if isinstance(quarantine, dict) else {}
        now = self._collect_started if self._collect_started is not None else self.clock()
        before = self._unreadable
        after: dict[str, tuple[str, float]] = {}
        for num in sorted(entries, key=lambda n: (0, int(n)) if str(n).isdigit() else (1, str(n))):
            entry = entries[num]
            cause = self._unreadable_cause(str(num), entry, quarantine, now)
            was = before.get(str(num))
            if cause is not None:
                code, seen, step = cause
                if was is not None and was[0] == code:
                    after[str(num)] = was
                    continue
                _logger.warning(
                    "%s is no longer readable: %s. %s", self._log_name(str(num)), seen, step,
                )
                after[str(num)] = (code, now)
                continue
            if was is None:
                continue
            fetched = _number(getattr(entry, "fetched_at", None))
            if getattr(entry, "last_error", None) is None and fetched is not None and fetched > was[1]:
                _logger.info("%s is readable again", self._log_name(str(num)))
            else:
                after[str(num)] = was  # cleared, but not read since: not yet
        self._unreadable = after
        if after == before or self.dry_run:
            return

        def store(s: dict) -> None:
            if after:
                s["unreadable"] = {num: [code, at] for num, (code, at) in after.items()}
            else:
                s.pop("unreadable", None)

        self._mutate_state(store)

    # -- tick -----------------------------------------------------------------

    def tick(self) -> TickOutcome:
        """Evaluate once: poll usage, maybe switch. Never raises."""
        try:
            self._wanted_key = False
            self._key_wait_undecided = True
            scope = getattr(self.switcher, "check_scope", None)
            # One check: the switcher works out its backup tokens' state once.
            with scope() if callable(scope) else contextlib.nullcontext():
                outcome = self._tick_inner()
            self._persist_health_counters(self._health_account)
            if not self._wanted_key and not self._key_wait_undecided:
                # Only a check that read the active account and found no key
                # wanted ends the wait; one that could not tell keeps it.
                self._end_key_wait()
            return outcome
        except ProviderError as e:
            self._emit(ErrorEvent(message=str(e), transient=True))
            return TickOutcome.ERROR
        except Exception as e:  # pragma: no cover - safety net
            self._emit(
                ErrorEvent(message=f"{type(e).__name__}: {e}", transient=True)
            )
            return TickOutcome.ERROR

    def _resolve_thresholds(
        self, settings: AutoSwitchSettings | None = None,
        *, policies: Mapping[str, AccountPolicy] | None = None,
    ) -> ThresholdMap:
        """The effective threshold for every account, resolved once per tick.

        Resolution is ``policy(n).threshold if set else settings.threshold``.
        The result is passed DOWN as a parameter rather than looked up where
        it is needed: ``_rank_candidates`` is documented pure and runs twice
        per tick under the consume-first two-phase commit, so a store read
        inside it could decide phase 1 and phase 2 on different lines.

        The ``settings`` argument exists so a tick resolves against the same
        snapshot it gates with, even if ``apply_threshold()`` lands mid-tick.
        """
        effective = settings or self.settings
        if policies is None:
            policies = self.switcher.account_policies()
        return ThresholdMap(
            {
                num: policy.threshold
                for num, policy in policies.items()
                if policy.threshold is not None
            },
            effective.threshold,
        )

    def _min_effective_threshold(
        self, thresholds: ThresholdMap | None = None
    ) -> float:
        """The lowest effective threshold across switchable accounts.

        Used only for poll cadence (``set_poll_policy_inputs``), never for a
        switch decision — cadence is fleet-wide, so it has to be tight enough
        for whichever account crosses its own line first. With no overrides
        this is exactly ``settings.threshold``.

        ``thresholds`` lets a tick reuse the map it already resolved, so the
        cadence it pins and the lines it gates on come from one store read of
        one snapshot. Callers outside a tick (construction, ``apply_threshold``)
        omit it and resolve their own.
        """
        thresholds = thresholds if thresholds is not None else self._resolve_thresholds()
        values = [
            thresholds[num]
            for num in self.switcher.switchable_account_numbers()
        ]
        return min(values) if values else self.settings.threshold

    def _refresh_poll_policy_inputs(self, thresholds: ThresholdMap) -> None:
        """Re-pin poll cadence from this tick's threshold map.

        ``set_poll_policy_inputs`` used to be called in exactly two places,
        ``__init__`` and ``apply_threshold()``. Neither is on the path a
        *persisted* policy write takes: ``qswap threshold 1 50`` runs in a
        separate process from ``qswap auto``, so a running engine re-read the
        new line for its DECISION every tick (``_resolve_thresholds``) while
        its CADENCE stayed pinned to the minimum as it stood at boot.

        That defeats the reason the cadence is pinned to the fleet minimum at
        all. The minimum is chosen because ``poll_policy``'s urgent mode
        fires at ``new_pct >= threshold - 15``, so the fleet minimum can only
        make collection *earlier* — never lazier, and no crossing is missed.
        A stale 90 against a live 50 goes urgent at 75% instead of 35%, which
        is lazier in exactly the direction that reason rules out, on every
        tick until the process restarts.

        Called before ``_collect_scheduled_usage`` so the tick that discovers
        the change also plans on it. The pin itself is a bare attribute write
        (``ClaudeAccountSwitcher.set_poll_policy_inputs``); the only added
        per-tick cost is one ``switchable_account_numbers()`` read, which
        ``_tick_inner`` already performs for candidate construction.
        """
        self.switcher.set_poll_policy_inputs(
            self._min_effective_threshold(thresholds),
            self.settings.weekly_threshold,
            self._models,
        )

    def _load_health_counters(self, state: dict, current: str) -> None:
        """Seed the unreadable-active counters from the state file.

        They are persisted so a fresh engine per tick (``auto --once``) keeps
        counting toward failover instead of restarting at zero. Counters left
        by another account, or by a tick longer ago than twice the idle-hold cap,
        are dropped. Until the managed active account changes the in-memory values
        are authoritative, so dry-run (which never persists) and long gaps
        between loop ticks keep their progress.
        """
        ticks = state.get("unhealthyTicks")
        since = state.get("idleHoldSince")
        at = state.get("healthTickAt")
        fresh = (
            state.get("healthAccount") == current
            and isinstance(at, (int, float))
            and not isinstance(at, bool)
            and 0 <= self.clock() - at <= 2 * IDLE_HOLD_MAX_S
        )
        self._unhealthy_ticks = (
            ticks
            if fresh
            and isinstance(ticks, int)
            and not isinstance(ticks, bool)
            and ticks > 0
            else 0
        )
        self._idle_hold_since = (
            float(since)
            if fresh
            and isinstance(since, (int, float))
            and not isinstance(since, bool)
            else None
        )
        self._idle_hold_warned = bool(
            self._idle_hold_since is not None and state.get("idleHoldWarned") is True
        )

    def _persist_health_counters(self, current: str | None) -> None:
        if self.dry_run:
            return
        ticks, since = self._unhealthy_ticks, self._idle_hold_since
        warned = self._idle_hold_warned and since is not None
        now = self.clock()

        def store(state: dict) -> None:
            if current is not None and (ticks or since is not None):
                state["unhealthyTicks"] = ticks
                state["idleHoldSince"] = since
                state["healthAccount"] = current
                state["healthTickAt"] = now
                if warned:
                    state["idleHoldWarned"] = True
                else:
                    state.pop("idleHoldWarned", None)
            else:
                for key in (
                    "unhealthyTicks", "idleHoldSince", "healthAccount",
                    "healthTickAt", "idleHoldWarned",
                ):
                    state.pop(key, None)

        stored = self._read_state()
        if not (ticks or since is not None) and "healthAccount" not in stored:
            return
        self._mutate_state(store)

    def _follow_settings_file(self) -> AutoSwitchSettings:
        """``self.settings`` with ``autoswitch.includeApiKeyAccounts`` read
        again from the settings file it was loaded from, reloaded only when
        the file changes (as ``resets.*`` is): turned off, a running engine
        leaves the key it entered on its next check, turned on it may use
        one (decision EM11). A value set by a command-line flag stays."""
        current = self.settings
        root = current.settings_root
        if not root or "include_api_key_accounts" in current.pinned:
            return current
        from ai_quota_swap.settings import load_settings, settings_path

        try:
            st = settings_path(Path(root)).stat()
            stamp: tuple | None = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            stamp = None
        if self._settings_stamp is not None and self._settings_stamp[0] == stamp:
            value = self._settings_stamp[1]
        else:
            value = load_settings(Path(root)).include_api_key_accounts
            self._settings_stamp = (stamp, value)
        if value != current.include_api_key_accounts:
            self.settings = replace(current, include_api_key_accounts=value)
        return self.settings

    def _tick_inner(self) -> TickOutcome:
        self._sleep_until_ts = None
        self._blocked_wait_long = False
        self._idle_hold_slow = False
        self._tick_cause = {}
        self._reset_claimed = False
        self._reset_deferred = None
        self._ledger_unsure = set()
        self._context = EventContext(
            provider=self._provider_id(), names=self._alias_names()
        )
        settings = self._follow_settings_file()
        priority_mode = settings.strategy == "priority-consume-first"
        state = self._read_state()
        self._tick_state = state
        from ai_quota_swap.api_spend import failed_scan_record

        scan = state.get("spendScan")
        # Read the clock only for a failed scan: a tick's clock reads are part
        # of its decision snapshot.
        self._scan_failure = (
            failed_scan_record(scan, self.clock())
            if isinstance(scan, dict) and scan.get("ok") is False else None
        )
        self._key_wait_recorded = "keyWanted" in state
        if not self.dry_run:
            # Dry-run must not write anything, so recovered quarantines are
            # only released (state mutation) on real ticks.
            state = self._release_recovered_quarantines(state)
        quarantined = set(
            state.get("quarantine", {})
            if isinstance(state.get("quarantine"), dict)
            else {}
        )

        held = self._key_line_unreadable_hold(settings)
        if held is not None:
            return held
        self._reconcile_key_line()
        self._keep_keys_off_record(state, settings)

        current = self.switcher.current_account_number()
        # A tick with no managed active account keeps the current context;
        # a different account reseeds from the state file so its counts are
        # never inherited from the previous one.
        if current is not None and current != self._health_account:
            self._load_health_counters(state, current)
            self._health_account = current
        if current is None:
            self._emit(
                PollEvent(
                    active=None,
                    headroom={},
                    threshold=settings.threshold,
                    weekly_threshold=settings.weekly_threshold,
                )
            )
            add = self._add_command()
            if self.switcher.has_live_login():
                # Live login exists but qswap doesn't manage it: never act —
                # a switch would overwrite it without a backup.
                self._emit(
                    NoSwitchEvent(
                        reason="unmanaged-active-account",
                        detail=f"run '{add}' to include it in rotation",
                    )
                )
            else:
                self._emit(
                    NoSwitchEvent(
                        reason="no-active-account",
                        detail=f"log in and run '{add}' first",
                    )
                )
            return TickOutcome.NO_ACTION

        current_email = self.switcher.account_email(current)
        active_ref = _ref(current, current_email) if current_email else {
            "number": int(current),
            "email": "",
        }

        # One resolution per tick, threaded down as a parameter from here on.
        # Every gate below reads `thresholds[...]`; the map is total, so an
        # account absent from it (never sequenced, just removed) reads the
        # global rather than raising mid-tick.
        policies = self.switcher.account_policies()
        thresholds = self._resolve_thresholds(settings, policies=policies)
        # Cadence follows the same snapshot, and does so BEFORE collection is
        # planned below — see `_refresh_poll_policy_inputs`.
        self._refresh_poll_policy_inputs(thresholds)
        # An open offline episode holds back repeated failure lines from the
        # first read of the check, in a fresh `--once` process too.
        self._load_offline(state)
        entries, usage, headroom = self._collect_scheduled_usage(
            current,
            quarantined,
            threshold=thresholds[current],
            weekly_threshold=settings.weekly_threshold,
        )
        # Offline or not (docs/auto-switch.md, "When something fails"): the
        # network came back during an episode, so the reads it failed are
        # taken again now rather than at the end of their backoff.
        if self._follow_network(entries):
            entries, usage, headroom = self._collect_scheduled_usage(
                current,
                quarantined,
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
            )
            self._follow_network(entries, again=True)
        self._note_readability(entries, state)
        # The account records and the latches this tick reads (API-key
        # budgets and credits), before the views that quote them.
        self._tick_records = self._read_account_records()
        self._latches = self._read_latches(state)
        self._end_key_brake(state, usage, headroom, quarantined)
        self._context = replace(
            self._context or EventContext(),
            accounts=self._account_views(
                entries, usage, state, current, thresholds, settings
            ),
            active=current,
        )
        self._emit(
            PollEvent(
                active=active_ref,
                headroom=headroom,
                # The active account's own line: the number the CLI and TUI
                # render as "the threshold" must be the one the departure
                # gate below actually used, or the UI contradicts the engine.
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                fetch_errors={
                    num: entry.last_error
                    for num, entry in entries.items()
                    if usage.get(num) is None and entry.last_error
                },
                windows={
                    num: pcts
                    for num, value in usage.items()
                    if (pcts := _window_pcts(
                        value if isinstance(value, dict) else None, self._models
                    ))
                },
            )
        )

        if not self._model_check_done:
            self._check_model_names(quarantined, usage)

        refilled = self._maybe_use_reset(
            state, current, entries, usage, thresholds, quarantined
        )
        if refilled is _RESET_PLANNED:
            return TickOutcome.NO_ACTION  # dry run: "would use a reset" ends the tick
        if refilled is not None:
            entries, usage, headroom = refilled

        # API-key budgets and credits (docs/api-accounts.md): one warning per
        # account per month, and an active key at its budget, its credit, or
        # with no fresh figure for either, is at its limit. While such a key
        # is active the engine keeps its figure fresh itself.
        current_is_key = self.switcher.account_kind_for(current) == "api_key"
        if current_is_key and self._key_limited(current, entries):
            entries = self._keep_spend_fresh(
                state, dict(entries), {current}, every=SPEND_SCAN_INTERVAL_S
            )
        self._note_reached_limits(entries)
        self._warn_budgets(state, entries)
        active_limit = self._key_brake(current, entries) if current_is_key else None
        active_over_budget = active_limit is not None

        # An API key active through the helper line (docs/design/
        # api-key-sessions.md): one the engine entered is left as soon as a
        # subscription has room; one the user entered only at its budget, or
        # when its credit is spent or expired.
        key_mode = self._helper_key_mode(current)
        if key_mode is not None:
            self._key_wait_undecided = False
            return self._leave_key_tick(
                current, key_mode, entries, usage, headroom, thresholds, settings,
                quarantined, policies, state=state,
            )

        # A backup token active while its login works again (docs/design/
        # backup-token.md): back to the login, cooldown or not.
        returned = self._return_from_backup(
            current, entries, usage, headroom, thresholds, settings, quarantined, state,
        )
        if returned is not None:
            return returned

        if (
            current_is_key
            and not settings.include_api_key_accounts
            and not active_over_budget
        ):
            self._emit(
                NoSwitchEvent(
                    reason="active-api-key",
                    detail="API-key accounts have no quota to watch",
                )
            )
            return TickOutcome.NO_ACTION

        active_headroom = headroom.get(current)
        active_binding: BindingWindow | None = None
        self._key_wait_undecided = not active_over_budget and active_headroom is None
        # Each saved login's end date (autoswitch.watchLoginExpiry): seconds
        # left per account, read from the credentials this check's collection
        # already holds. ``leaving``: the active account's login ends within
        # the next LOGIN_LEAVE_S.
        login_left = self._login_left(entries, settings)
        leaving = not current_is_key and _login_leaving(login_left, current)
        # What usage alone decides on a readable active account, for when
        # login-expiry cannot move (``fall_back``): a trigger, or None with the
        # event that says why it stays.
        usage_trigger: str | None = None
        stay_event: NoSwitchEvent | None = None
        if active_over_budget:
            # The budget is this account's limit: leave it like an exhausted
            # one (at-limit skips the cooldown and the landing hysteresis).
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            trigger = "at-limit"
        elif active_headroom is not None:
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            # Each window against its OWN line, the closest one decides (see
            # lines.py). A readable headroom means a readable window, so the
            # account-wide fallback is unreachable; kept as the exact old test.
            active_binding = self._binding(
                usage.get(current), settings, thresholds[current]
            )
            below = (
                not active_binding.over
                if active_binding is not None
                else (100.0 - active_headroom) < thresholds[current]
            )
            if below:
                if settings.strategy != "consume-first" and not priority_mode:
                    stay_event = NoSwitchEvent(
                        reason="below-threshold",
                        # Both sides through pct_label: .0f utilization could
                        # display an impossible "100% < 99.9%".
                        detail=_below_line_detail(
                            active_binding,
                            active_headroom,
                            thresholds[current],
                        ),
                        binding=active_binding,
                    )
                else:
                    # consume-first: below the threshold we still proactively
                    # move to whichever account's weekly window resets soonest,
                    # to burn the most-perishable quota first. Candidate
                    # selection decides whether a sooner-resetting account with
                    # room actually exists.
                    usage_trigger = "priority" if priority_mode else "consume-first"
            else:
                # Exhaustion is physical: at-limit reads the raw headroom.
                usage_trigger = "at-limit" if active_headroom <= 0 else "proactive"
                ahead = (
                    self._own_reset_ahead(
                        state, current, entries, usage, thresholds, quarantined,
                        active_binding,
                    )
                    if usage_trigger == "proactive" else None
                )
                if ahead is not None:
                    # resets.beforeSwitch: the account's own reset is spent at
                    # resets.threshold, rather than switching away at its line
                    # (docs/resets.md, "Before switching").
                    usage_trigger = None
                    stay_event = NoSwitchEvent(
                        reason="reset-ahead",
                        detail=(
                            f"account {current}'s own {ahead[0]} is spent when "
                            f"{active_binding.label} reaches {pct_label(ahead[1])}% "
                            "(resets.beforeSwitch)"
                        ),
                        binding=active_binding,
                        account=str(current),
                        reset_noun=ahead[0],
                        reset_line=ahead[1],
                    )
            if leaving and usage_trigger != "at-limit":
                # Its login ends within LOGIN_LEAVE_S: leave it while it still
                # works, for an account whose login lasts (rule 2). Its landing
                # rule takes any healthy account, hysteresis or not; when it
                # cannot move, the check does what usage alone would have done
                # (``fall_back``).
                trigger = "login-expiry"
            elif stay_event is not None:
                self._emit(stay_event)
                return TickOutcome.NO_ACTION
            else:
                trigger = usage_trigger
        else:
            if self._offline_now(entries):
                # No read reaches the server: nothing about the active
                # account can be learned, and failover would only move onto
                # another account nobody can read either. Hold at the normal
                # cadence (the network may be back on the next check), count
                # nothing toward failover, and let no idle hold run into its
                # cap: the hold starts again once reads work. The unhealthy
                # count is kept, not reset: should the reachability check be
                # wrong (the host "down" while the account is really dead),
                # failover goes on from where it was once a read says so.
                self._idle_hold_since = None
                self._idle_hold_warned = False
                self._emit(self._offline_event())
                return TickOutcome.NO_ACTION
            if usage.get(current) == USAGE_TOKEN_EXPIRED:
                # Expired and the refresh could not complete this pass (lock
                # contention, unattributable lineage, failed persist, or the
                # row's failure backoff gating the fetch). The locked-refresh
                # path retries on later passes — no quota burn, nothing to
                # switch for yet; crawl slowly instead of burning failover
                # ticks (Finding 2 of the usage-lapse investigation).
                now = self.clock()
                if self._idle_hold_since is None:
                    self._idle_hold_since = now
                    self._idle_hold_warned = False
                if now - self._idle_hold_since <= IDLE_HOLD_MAX_S:
                    self._unhealthy_ticks = 0
                    self._idle_hold_slow = True
                    self._emit(
                        NoSwitchEvent(
                            reason="active-idle",
                            detail=(
                                f"token expired while {self._display_name()} "
                                "is idle; resumes on next use"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # Held far longer than any idle nap should need, with the
                # network up (checked above): likely a dead refresh token
                # with an *active* user. Fall through to normal unhealthy
                # counting so failover can still happen. Said once per hold.
                if not self._idle_hold_warned:
                    self._idle_hold_warned = True
                    _logger.warning(
                        "Active token of account %s expired and owned for over "
                        "%.0f minutes while the usage host answers; resuming "
                        "unhealthy counting (dead refresh token?)",
                        current, IDLE_HOLD_MAX_S / 60,
                    )
            else:
                self._idle_hold_since = None
                self._idle_hold_warned = False
            self._unhealthy_ticks += 1
            if self._unhealthy_ticks < settings.unhealthy_ticks:
                self._emit(
                    NoSwitchEvent(
                        reason="active-usage-unknown",
                        detail=(
                            f"{self._unhealthy_ticks}/{settings.unhealthy_ticks} "
                            "before failover"
                        ),
                    )
                )
                return TickOutcome.NO_ACTION
            trigger = "failover"

        # What a switch this tick would quote as its reason (human text only).
        self._tick_cause = {
            "binding": active_binding,
            "over_budget": active_over_budget,
            "policies": policies,
            "limit_reason": active_limit,
            "limit_source": self._spend_source(current, entries),
            "scan_failure": self._scan_failure_of(current, active_limit, entries),
            "login_ends_at": (
                _number(getattr(entries.get(current), "login_expires_at", None))
                if trigger == "login-expiry" else None
            ),
            "login_left_s": login_left.get(current) if trigger == "login-expiry" else None,
        }

        def fall_back() -> TickOutcome | None:
            """login-expiry has nowhere to land: what usage alone would have
            done. A stay ends the check as NO_ACTION, saying why (the login,
            not the line); a move by usage carries on as that trigger, on the
            readings already in hand. Never a read of its own."""
            nonlocal trigger
            if usage_trigger is None:
                return self._login_ending_hold(current, entries)
            trigger = usage_trigger
            self._tick_cause.update(login_ends_at=None, login_left_s=None)
            return None

        # login-expiry waits out the cooldown too: LOGIN_LEAVE_S leaves room
        # for one, and it is what bounds a move by choice.
        if trigger in (
            "proactive", "consume-first", "priority", "login-expiry",
        ) and self._in_cooldown(state):
            self._emit(NoSwitchEvent(reason="cooldown", wait_s=self._cooldown_left(state)))
            return TickOutcome.NO_ACTION

        # -- candidate selection ------------------------------------------
        switchable = self.switcher.switchable_account_numbers()
        # The no-return bar itself lives in `_rank` below: it is a statement
        # about the CHOICE, so it belongs where the choice is made rather than
        # in this census of what exists. See `_no_return_account` for the
        # incident, the scoping, and the release.
        picked = rotation_candidates(
            switchable,
            current,
            set_aside=quarantined,
            kind_of=self.switcher.account_kind_for,
            include_api_key_accounts=settings.include_api_key_accounts,
            entries=entries,  # an API-key account at its budget is not a target
        )
        candidates = list(picked.considered)
        oauth_candidates = list(picked.oauth)
        # Never from one key to another, in any branch (a key made active
        # the older way included): from a key the way out is a subscription.
        api_key_candidates = (
            [] if self.switcher.account_kind_for(current) == "api_key" else list(picked.api_key)
        )
        if trigger == "login-expiry" and not oauth_candidates:
            held = fall_back()
            if held is not None:
                return held
        if (
            trigger in ("consume-first", "priority")
            and not oauth_candidates
            and active_headroom is not None
        ):
            # Healthy below-threshold account with no OAuth peer to compare
            # against — the same state `best` reports as below-threshold
            # NO_ACTION before ever reaching candidate selection. API-key
            # candidates don't change the outcome: they have no weekly window
            # to consume, so a consume-first nudge never targets them. Keep
            # the exit-code contract identical across strategies: cron
            # wrappers keying on BLOCKED must not see false "blocked" from
            # the flag alone.
            self._emit(
                NoSwitchEvent(
                    reason="below-threshold",
                    detail=_below_line_detail(
                        active_binding, active_headroom, thresholds[current]
                    ),
                    binding=active_binding,
                )
            )
            return TickOutcome.NO_ACTION
        if not oauth_candidates and not api_key_candidates:
            # Won't change until the user adds/recovers an account — no point
            # re-polling at full cadence.
            self._blocked_wait_long = True
            self._emit(NoSwitchEvent(reason="no-candidates"))
            return TickOutcome.BLOCKED

        consume_first = settings.strategy == "consume-first"

        def _rank(**kw):
            """Rank with the no-return bar, and WITHOUT it if that empties AND
            the barred account is a different proposition from the one we left.

            Emptiness alone cannot be the release. On two accounts there is
            exactly one candidate, so barring it ALWAYS empties the list —
            measured, sweeping active x barred headroom x both reset shapes,
            `n=2 barred-rank EMPTY=320 NONEMPTY=0`. An emptiness-only release
            therefore fires every tick and the bar is inert at the fleet size
            the flap was reported on: pcts 92/92, resets 500h/400h, 60 ticks
            gave `[1, 2, 1, 2]` with the bar on and the identical `[1, 2, 1, 2]`
            with `lastSwitchFrom` popped every tick.

            "BARRING LEAVES NOTHING" AND "WE ARE FLAPPING" ARE DIFFERENT
            STATES, and at n=2 they are always the same state — which is how
            one swallowed the other. The ranking cannot separate them: it sees
            only the present, and both look like an empty list. What separates
            them is WHY the ranking flipped. Traced at each leg of that walk:

                t8   1->2   left 1 holding 4.0 pts, 500h out
                t20  2->1   account 1 still 4.0 pts, still 500h out
                t22  1->2   account 2 still 2.0 pts, still 400h out

            Every return won because the ACTIVE burned down, never because the
            target recovered. So the release asks the one question the ranking
            cannot: is the account we left better than when we left it?

            ON BOTH AXES AN ACCOUNT CAN IMPROVE ON, each with its own margin —
            ``SPENT_HEADROOM_PCT`` of headroom (below that an edge is under two
            poll intervals of work) or a binding reset ``RECOVERY_HYSTERESIS_S``
            sooner. An account's headroom rises only when a window rolls over
            and its binding reset only moves nearer when a nearer window
            starts binding, so both are real events rather than the boundary
            crossings burn manufactures for free.

            Emptiness still decides whether to ASK. Where the bar leaves a
            real alternative it simply applies, so a fleet with somewhere else
            to go is untouched by any of this.

            Cheap: the retry runs only when the barred list came back empty,
            which is the tick that was about to do nothing anyway.
            """
            if priority_mode:
                # Strict landing and a stable priority/reset ordering make the
                # legacy escape/no-return heuristics unnecessary. A recovered
                # higher tier must be able to reclaim work immediately after
                # the configured cooldown, even when it is the account we left.
                return self._rank_priority_candidates(
                    oauth_candidates=kw["oauth_candidates"],
                    usage=kw["usage"], headroom=kw["headroom"],
                    current=current, active_enabled=current in switchable,
                    settings=settings, now=kw["now"], thresholds=thresholds,
                    policies=policies, trigger=kw["trigger"],
                    login_left=kw.get("login_left"),
                )
            # Recomputed per snapshot, never once per tick: the consume-first
            # two-phase commit replaces `headroom` and `active_headroom` and
            # re-ranks, and the ratio release consumes exactly those two
            # values. Computed once, the bar answered from a snapshot the
            # ranking had already thrown away — `left=20 active=30` bars,
            # `left=90 active=10` releases, and phase 2 is where that flips.
            recovered = self._left_account_recovered(
                state,
                kw["usage"],
                kw["headroom"],
                kw["active_headroom"],
                kw["settings"],
                kw["now"],
                kw["current"],
                thresholds=kw["thresholds"],
            )
            no_return = self._no_return_account(
                kw["trigger"],
                state,
                kw["headroom"],
                kw["active_headroom"],
                recovered,
                kw["settings"],
                kw["current"],
                thresholds=kw["thresholds"],
                usage=kw["usage"],
            )
            ranked = self._rank_candidates(no_return=no_return, **kw)
            if no_return is not None and not ranked[0] and recovered:
                unbarred = self._rank_candidates(no_return=None, **kw)
                if unbarred[0]:
                    return unbarred
            return ranked

        def rank_now():
            return _rank(
                trigger=trigger,
                consume_first=consume_first,
                oauth_candidates=oauth_candidates,
                usage=usage,
                headroom=headroom,
                current=current,
                active_headroom=active_headroom,
                settings=settings,
                now=decided_now,
                thresholds=thresholds,
                login_left=login_left,
            )

        decided_now = self.clock()
        ordered, any_known, active_reset_ts = rank_now()
        if trigger == "login-expiry" and not ordered:
            # Nowhere to land on what is in hand: no re-read on its account.
            held = fall_back()
            if held is not None:
                return held
            ordered, any_known, active_reset_ts = rank_now()

        # login-expiry decides below the escalation band too, on readings up
        # to a candidate interval old: re-read before a move it would make.
        if (trigger in ("consume-first", "login-expiry") or priority_mode) and ordered:
            # Two-phase commit: the provisional pick may have ridden a
            # snapshot up to CANDIDATE_MAX_INTERVAL_S stale — consume-first
            # decides below the threshold, where the collector only escalates
            # inside the ESCALATION_MARGIN_PCT band (flat-traffic invariant).
            # A switch is imminent, so spend the fetches now and re-decide on
            # fresh data.
            # reserve() serves just-fetched accounts from the store, so this
            # is cheap in-tick and plan-bounded across ticks. The trigger is
            # deliberately NOT re-classified if the fresh active crossed the
            # threshold: a still-qualifying sooner target switches anyway,
            # and otherwise the next tick escalates normally and escapes.
            entries = self.switcher.usage_entries_by_account(
                fetch={current, *candidates}
            )
            usage = {num: entry.decision_value() for num, entry in entries.items()}
            headroom = _headroom_by_account(usage, self._models)
            active_headroom = headroom.get(current)
            decided_now = self.clock()
            ordered, any_known, active_reset_ts = rank_now()
            if trigger == "login-expiry" and not ordered:
                # The re-read took its targets away: usage decides on the
                # readings just taken, with no second re-read.
                held = fall_back()
                if held is not None:
                    return held
                ordered, any_known, active_reset_ts = rank_now()

        priority_active_ready = priority_mode and current in switchable and self._priority_ready(
            usage.get(current), headroom.get(current), settings, thresholds[current]
        )
        held_for_sessions = False
        key_branch = bool(
            not ordered and api_key_candidates
            and trigger == "at-limit"
            and not priority_active_ready
        )
        takers = (
            self._session_takers(oauth_candidates, headroom, login_left) if key_branch else []
        )
        if takers:
            # No key while a subscription could take the sessions (decision
            # EM9): readable, with RETURN_ROOM_PCT points of room in every
            # watched window. It is the target instead, over its own switch
            # line too and in any strategy, said so on the switch line.
            ordered = takers
            self._tick_cause["before_key"] = True
            self._tick_cause["target_bindings"] = {
                n: self._binding(usage.get(n), settings, thresholds[n]) for n in takers
            }
        elif key_branch:
            # Last resort when we must move: metered API-key accounts
            # (unmeasurable headroom). Only at the limit: the active
            # subscription has no room left. Never on the proactive trigger
            # (its last points come first) or on unreadable usage (no
            # evidence any subscription is out), and never for a consume-first
            # nudge — API-key accounts have no weekly window to consume.
            # Through the key helper, running sessions follow the move, so
            # they do not hold it. Where the helper cannot be installed the
            # engine does not take the saved-key path by itself, and a
            # provider without a helper never moves onto a key while sessions
            # run on the shared login: a running session cannot move to a
            # saved key and would stop with "Not logged in"
            # (docs/design/api-key-sessions.md).
            self._wanted_key = True
            wanted_since = self._key_wanted_since(state, self.clock())
            helper = self._key_helper_ready()
            if self._reset_claimed or self._reset_in_flight(state, entries):
                # Free before paid: a reset claimed this tick, or one whose
                # answer is still out, may give a subscription room.
                self._emit(NoSwitchEvent(
                    reason="reset-pending",
                    detail="a usage reset was claimed; its refill comes before an API key",
                ))
                held_for_sessions = True
            elif self._reset_deferred_hold(settings, wanted_since):
                held_for_sessions = True
            elif self._unreadable_hold(oauth_candidates, usage, headroom, settings, wanted_since):
                held_for_sessions = True
            elif helper is False:
                self._emit(NoSwitchEvent(
                    reason="key-helper-unavailable",
                    detail=(
                        f"account {api_key_candidates[0]} is an API-key account and "
                        "qswap cannot add its key line to Claude Code's settings"
                    ),
                    account=api_key_candidates[0],
                ))
                held_for_sessions = True
            elif helper is None and (running := self._shared_session_count()):
                self._emit(_api_key_sessions_event(
                    api_key_candidates[0], running, self._unreadable_session_records(),
                ))
                held_for_sessions = True
            elif (off := self._keys_off_elsewhere(state, settings)) is not None:
                # Another engine left a key because keys are off for it, and
                # still runs (#15): the side that spends no money wins.
                self._warn_keys_off(off)
                held_for_sessions = True
            else:
                # After one key's brake only that key may come back (A10).
                left = self._key_left(state)
                keys = [
                    n for n in api_key_candidates if left is None or n == left[0]
                ]
                ordered, entries = self._enterable_keys(
                    state, entries, keys, quiet=left is not None,
                )
                held_for_sessions = not ordered
                if left is not None and not ordered:
                    self._emit_key_left(left, api_key_candidates)
                if ordered:
                    # A dry run judges the stored figure: on the ledger's, a
                    # real run scans first and may not move (EM6).
                    from ai_quota_swap.api_spend import SOURCE_ADMIN

                    self._tick_cause["ledger_keys"] = {
                        n for n in ordered if self._spend_source(n, entries) != SOURCE_ADMIN
                    }
                    # A reset the user's settings keep stays banked, and is
                    # named with the command that spends it (decision EM4).
                    kept = self._kept_resets(state, entries, usage, thresholds, quarantined, current)
                    self._tick_cause["reset_notes"] = tuple(
                        k.note(self._label_of(k.account)) for k in kept
                    )
                    self._tick_cause["resets_kept"] = tuple(k.to_json() for k in kept)

        if held_for_sessions:
            # The way out was a key the engine cannot move to now. When every
            # subscription is at its limit that is still the all-exhausted
            # case (its event, its sleep until the first reset, its
            # notification); any other wait keeps the normal cadence. No
            # second no-switch event: it would end the hold's notification
            # episode every tick.
            candidate_headrooms = [headroom.get(n) for n in oauth_candidates]
            truly_exhausted = bool(candidate_headrooms) and all(
                h is not None and h <= 0 for h in candidate_headrooms
            )
            if not truly_exhausted:
                return TickOutcome.BLOCKED
            return self._all_exhausted(usage)

        if not ordered:
            if priority_active_ready:
                self._emit(NoSwitchEvent(
                    reason="already-consuming-priority",
                    detail="no usable account has higher priority or an earlier weekly reset in this tier",
                ))
                return TickOutcome.NO_ACTION
            if priority_mode:
                self._emit(NoSwitchEvent(
                    reason="no-qualifying-candidate",
                    detail="no candidate is below every switch line with readable usage; waiting for recovery",
                ))
                return TickOutcome.BLOCKED
            if not any_known:
                # No candidate readable this tick — true for every strategy,
                # and must not be dressed up as a consume-first hold.
                self._emit(
                    NoSwitchEvent(
                        reason="no-comparison",
                        detail="no candidate has readable usage",
                    )
                )
                return TickOutcome.BLOCKED
            if trigger == "consume-first":
                # Below the threshold and healthy: staying put is a correct
                # outcome, never a block. Distinguish *why* nothing qualified
                # so an opted-in user can see the strategy working (or inert).
                if active_reset_ts is None:
                    # The strictly-sooner filter skips every candidate when the
                    # active account's weekly reset is unknown — without this
                    # reason the strategy would look enabled while doing
                    # nothing, with no way to tell.
                    self._emit(
                        NoSwitchEvent(
                            reason="reset-unknown",
                            detail=(
                                "active account's weekly reset time is "
                                "unknown; consume-first is idle until it "
                                "is reported"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # Covers both "everyone resets later" and "sooner ones have no
                # room" — don't claim the active account resets first when the
                # real story may be exhausted candidates.
                self._emit(
                    NoSwitchEvent(
                        reason="already-consuming-soonest",
                        detail="no sooner-resetting account with room to spare",
                    )
                )
                return TickOutcome.NO_ACTION
            # "All exhausted" (and its bounded reset-aware sleep) only when it's
            # literally true: every candidate's usage is known and at its
            # limit. A candidate that merely failed the proactive hysteresis
            # gate, or one whose usage is unreadable this tick, can become
            # viable at any moment — and the active account can hit 100% and
            # need the at-limit escape — so those keep the normal cadence.
            candidate_headrooms = [headroom.get(n) for n in oauth_candidates]
            truly_exhausted = all(
                h is not None and h <= 0 for h in candidate_headrooms
            )
            if not truly_exhausted:
                self._emit(
                    NoSwitchEvent(
                        reason="no-qualifying-candidate",
                        detail=(
                            "no candidate is below its switch lines and better "
                            "than the active account by the hysteresis "
                            "margin, or usage is unreadable this tick"
                        ),
                    )
                )
                return TickOutcome.BLOCKED
            return self._all_exhausted(usage)

        # A login that needs re-login fails over to its backup token first.
        ordered = self._backup_first(
            current, ordered, usage, headroom, quarantined, thresholds, settings,
        )

        # -- freshen + switch ----------------------------------------------
        # The departure snapshot of the account we are leaving, taken from the
        # SAME `usage`/`headroom` the ranking just decided on — for
        # consume-first that is the phase-2 refetch, not the stale one.
        left_snapshot = (
            active_headroom,
            _binding_recovery_ts(
                usage.get(current),
                self._models,
                decided_now,
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                scale=settings.threshold,
            ),
        )
        # Wait-vs-switch (M5): when the active account's binding window resets
        # soon and the best alternate is tight, hold and wait for the reset
        # rather than jumping into a nearly exhausted account.
        if (
            settings.wait_minutes > 0
            and trigger in ("proactive", "at-limit")
            and ordered
            and left_snapshot[1] is not None
        ):
            reset_in = left_snapshot[1] - decided_now
            best_hr = headroom.get(ordered[0])
            if (
                0 < reset_in <= settings.wait_minutes * 60.0
                and best_hr is not None
                and best_hr < settings.wait_min_headroom_pct
            ):
                mins = max(1, int(round(reset_in / 60.0)))
                self._emit(
                    NoSwitchEvent(
                        reason="wait-for-reset",
                        wait_s=reset_in,
                        detail=(
                            f"active account resets in {mins}m and best alternate "
                            f"has only {best_hr:.0f}% headroom; waiting"
                        ),
                    )
                )
                return TickOutcome.NO_ACTION
        transient_failure = False
        skipped_keys = False
        systemic = ""
        for num in ordered:
            email = self.switcher.account_email(num)
            if trigger in ("consume-first", "login-expiry") or (
                priority_mode and num in oauth_candidates
            ):
                # The phase-2 refetch is best-effort: the collector refuses
                # accounts in failure backoff or claimed by a concurrent
                # poller, which then serve their stored entries. Consume-first
                # is opportunistic, not an escape — never act on stale data
                # or slide to a worse-ranked target; hold and retry next tick.
                # Priority rotation also requires fresh target data for escapes,
                # but an unusable active account must not be stranded by one
                # stale candidate when a lower-ranked fresh target can take over.
                entry = entries.get(num)
                if entry is None or not entry.fresh(self.clock()):
                    self._emit(
                        NoSwitchEvent(
                            reason="stale-usage",
                            detail=(
                                f"account {num} usage could not be refreshed "
                                "this tick (backoff or a concurrent poller); "
                                "retrying"
                            ),
                            account=num,
                        )
                    )
                    if trigger == "login-expiry" or (priority_mode and not priority_active_ready):
                        continue
                    return TickOutcome.NO_ACTION
            if self.dry_run:
                # Dry-run stops at the decision: no token refresh, no
                # quarantine writes — freshening is a mutation. A key slot is
                # checked read-only, as a real switch would refuse it (A12,
                # decision EM6).
                problem = (
                    self._dry_key_problem(num)
                    if self.switcher.account_kind_for(num) == "api_key" else None
                )
                if problem is not None:
                    self._emit(NoSwitchEvent(
                        reason="key-unusable", detail=problem, account=str(num),
                    ))
                    skipped_keys = True
                    continue
                return self._perform(num, email, trigger, left_snapshot)
            status = self._freshen_target(num, email)
            if status == "identity-conflict":
                # The slot's credential is alive but belongs to a different
                # account — switching onto it would silently run the wrong
                # account. Quarantine (auto-released once a re-add replaces
                # the credential).
                self._quarantine(num, email, "identity-conflict")
                continue
            if status == "invalid_grant":
                self._quarantine(num, email, "invalid_grant")
                continue
            if status == "transient":
                transient_failure = True
                continue
            if status in _SYSTEMIC_STATUSES:
                # ONE cause is reported, so it must be the one worth acting
                # on. Assigning unconditionally made it the LAST candidate's,
                # and `consume-busy` clears itself on the next pass while the
                # other two need a human — unset an env var, chase a rejected
                # client_id. So a busy slot sorting after an unmirrored one
                # named the harmless cause and hid the real one: exactly the
                # "reads as intermittent, nothing names it" trap these kinds
                # were split out of "transient" to escape.
                if not systemic or _SYSTEMIC_STATUSES.index(
                    status
                ) < _SYSTEMIC_STATUSES.index(systemic):
                    systemic = status
                continue
            if status == "skip-live-session":
                continue
            outcome = self._perform(num, email, trigger, left_snapshot)
            if outcome is _SKIPPED:
                skipped_keys = True
                continue
            return outcome

        if trigger == "login-expiry":
            # Targets it could not land on (stale after the re-read, or not
            # freshened): stay, said why, and try again next check.
            if systemic or transient_failure:
                _logger.debug(
                    "login-expiry could not freshen a target: %s", systemic or "transient"
                )
            return self._login_ending_hold(current, entries)
        if skipped_keys and not (systemic or transient_failure):
            # Every key left was turned down: the same hold as no key at all
            # (said by the refusal above, once per episode), not an error.
            candidate_headrooms = [headroom.get(n) for n in oauth_candidates]
            if bool(candidate_headrooms) and all(
                h is not None and h <= 0 for h in candidate_headrooms
            ):
                return self._all_exhausted(usage)
            return TickOutcome.BLOCKED
        if systemic or transient_failure:
            self._emit(
                ErrorEvent(
                    message="could not freshen: " + _SYSTEMIC_MESSAGES[systemic]
                    if systemic
                    else "could not freshen any candidate (network?)",
                    transient=True,
                )
            )
            return TickOutcome.ERROR
        self._emit(NoSwitchEvent(reason="no-viable-target"))
        return TickOutcome.BLOCKED

    def _no_return_account(
        self,
        trigger: str,
        state: dict,
        headroom: dict[str, float | None],
        active_headroom: float | None,
        recovered: bool,
        settings: AutoSwitchSettings,
        current: str | None = None,
        *,
        usage: dict[str, dict | str | None],
        # Optional so a caller with no per-account context (and every
        # pre-existing test that exercises this helper directly) keeps
        # today's exact semantics: one global line for every account. The
        # engine's own tick always passes the resolved map explicitly.
        thresholds: Mapping[str, float] | None = None,
    ) -> str | None:
        """The account this engine most recently left, while it is still barred.

        NEVER UNDO THE PREVIOUS MOVE. Each anti-flap margin is measured against
        the ACTIVE, and burn changes the active, so a burning pair can clear the
        margin in both directions. Measured, only the active burning:
        `[1, 2, 1, 2]` where one move was due.

        SCOPED like every sibling gate — `at-limit` and `failover` skip the
        anti-flap gates by design. Unscoped this stranded a 2-account fleet on
        an exhausted active with the peer at 0%.

        AND SCOPED TO THE ENGINE'S OWN LANDING (`lastSwitchTo == current`).
        The bar refuses to undo THIS ENGINE'S last move; once the user
        switches by hand the engine is no longer sitting where it put itself
        and that move is already undone, so the bar protects nothing and
        merely withholds the fleet's best account. Reproduced: engine 1 -> 2,
        user 2 -> 3 by hand, account 1 on 4 pts still barred against an
        active on 2, every reset far out, no release leg reachable — the
        `not recovered` return below fires before the ratio leg is read, and
        `recovered` is False because account 1 was 4 pts at departure too.
        The engine then holds the worse account until the at-limit escape.
        Both sides are `str`-normalised: `lastSwitchTo` is a `str` from
        `_perform` and `lastSwitchFrom` an `int` from `account_ref`. A state
        record written before `lastSwitchTo` existed has no such key and
        cannot prove the engine moved away, so it KEEPS the bar — the same
        conservative reading this module gives every other missing field, and
        the only one that does not silently drop the anti-flap bound for an
        upgrade cycle.

        RELEASED when the account we left now beats us by the margin the
        all-above ranking uses (`_all_above_margin_met`): that is not the flip
        this bars, it is a move the outbound leg would have made on its own
        merits — BUT ONLY IF IT HAS ACTUALLY RECOVERED. The ratio compares
        against the ACTIVE, and the active burns, so ungated it comes true on
        a target that has done nothing. Measured on the cited walk, the barred
        account held 4.0 pts at departure and 4.0 pts at every return; the
        ratio fired purely because the active fell to 2.0, which is the flap
        arriving through the release instead of through the ranking.
        `recovered` is that gate, computed once per snapshot by
        `_left_account_recovered` and shared with the leaves-nothing retry in
        `_rank` so the two cannot disagree.

        THE LEAVES-NOTHING RELEASE IS NOT HERE. It used to be, and it was
        rewritten twice for the same reason both times: this function cannot
        see the gates that decide. `lastSwitchFrom` is rewritten only by a
        successful switch — the one thing the bar prevents — so a bar that
        empties the ranking is permanent, and each attempt to predict emptiness
        landed one gate short of the ranking loop:

            all(n == barred ...)              "does another account EXIST"
            (headroom.get(n) or 0.0) > 0.0    "is another account not at its limit"

        The loop also applies each candidate's own lines and the all-above
        margin (`_all_above_margin_met`). A third account on ONE point clears
        both predicates above and neither of those, so the n=2 stall came back
        at n>=3.

        `_rank` now ASKS the ranking instead: it ranks with the bar, and
        re-ranks without it when the result is empty. That is exact by
        construction, and cannot be one gate behind because it is not a
        separate copy of the gates.

        EMPTINESS ALONE IS NOT THE RELEASE, though — see `_rank`. At n=2 the
        barred ranking is always empty, so an emptiness-only retry is a no-op
        at exactly the fleet size the flap was reported on. Both the retry and
        the ratio above are gated on `recovered`, which is the one question the
        ranking cannot answer: is this a different account from the one we
        left, or only a different active?
        """
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        came_from = state.get("lastSwitchFrom")
        if trigger not in ("proactive", "consume-first") or came_from is None:
            return None
        # Only while we are still standing where that switch put us. A manual
        # switch away already undid the move, so there is nothing left to
        # refuse to undo. `str` on both sides: `lastSwitchTo` is written from
        # `_perform`'s `number: str`, `lastSwitchFrom` from `account_ref`'s
        # `number: int`, and an int/str mismatch here would disarm the bar
        # everywhere rather than only after a hand switch.
        landed_on = state.get("lastSwitchTo")
        if landed_on is not None and current is not None:
            if str(landed_on) != str(current):
                return None
        # No membership check on `oauth_candidates`: the loop compares
        # `num == no_return` while iterating that same list, so naming an
        # account that is not in it bars nothing. The check was a no-op and
        # nothing killed it under mutation.
        barred = str(came_from)
        if not recovered:
            return barred        # the ratio below burns true on its own; see above
        left_headroom = headroom.get(barred)
        if left_headroom is not None:
            if active_headroom is not None:
                if _all_above_margin_met(left_headroom, active_headroom):
                    return None               # beats us outright; not a flip
            elif settings is not None:
                # An unreadable active must not be silently scored as "the
                # peer does not beat it" -- same landing-eligible fallback
                # `_left_account_recovered` uses when it, too, has no active
                # to compare against: would the ranking accept the peer as a
                # landing spot, i.e. is it under every one of its own lines?
                left = self._binding(usage.get(barred), settings, thresholds[barred])
                if left is not None and not left.over:
                    return None
        return barred

    def _left_account_recovered(
        self,
        state: dict,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
        current: str | None = None,
        *,
        # Optional so a caller with no per-account context (and every
        # pre-existing test that exercises this helper directly) keeps
        # today's exact semantics: one global line for every account. The
        # engine's own tick always passes the resolved map explicitly.
        thresholds: Mapping[str, float] | None = None,
    ) -> bool:
        """Is the account we left a better proposition than when we left it?

        This is the release the bar needs and the ranking cannot supply. A bar
        that leaves nothing is a stall, but "leaves nothing" is also what every
        flap looks like on two accounts, so lifting on emptiness alone lifts
        always. The distinction is not in the present state — it is between the
        present and the moment of departure, which is why `_perform` records
        that moment (`leftHeadroom` / `leftRecoveryAt`) alongside
        `lastSwitchFrom`.

        Measured on the walk this guard exists for, the barred account was
        IDENTICAL at every return — same headroom, same reset — and only the
        active had changed. That is the flap: the ranking flipped underneath a
        target that did nothing.

        FAILOVER FIRST, before any leg reads the active — checked ahead of
        dominance, because dominance-first starves this branch:
        `test_a_failover_departure_does_not_disarm_the_bar` broke on its
        FIRST tick the instant the active fell far enough for `4.0 > active
        x 2` to go true (measured at active=1.8, one fifth of a point past
        the boundary this branch's own sibling test already sits on).
        A `(None, None)` snapshot means severity was genuinely unmeasured at
        departure — there is no `leftHeadroom` to diff against and never was
        — so the two signals that do not depend on the active's LIVE state
        are (1) whether the peer, right now, would itself be a healthy place
        to land: under every one of its own switch lines (`not
        binding.over`), the same "would the ranking accept this as a landing
        spot" test the landing gate in `_rank_candidates` already runs on
        every candidate, reused rather than inventing a fresh
        constant; and (2), when the landing floor cannot answer, whether the
        peer's own binding reset is meaningfully sooner than the active's.
        The landing floor is the exact complement of
        `_every_account_above_threshold`, so it is UNSATISFIABLE whenever
        the
        fleet is all-spent — the recovery leg is what keeps the hold from
        becoming unconditional in exactly that regime. Neither leg can tell
        "genuinely recovered" from "was already this good" — there is
        nothing recorded to tell them apart. Measured which side the landing
        floor should land on: sweeping mutations of this same leg for the
        ordinary path showed an absolute floor is silently reintroducible
        with a green suite, so this is not free of that risk either — the
        difference is this constant is the user's own switch lines (the
        peer's effective threshold — its per-account override, else
        `settings.threshold` — and `settings.weekly_threshold`), not a
        hardcoded number, so a
        user's OWN policy decides how conservative the hold is, and it moves
        when they change it (pinned directly, below). Deliberately MORE
        conservative than the ordinary path below: a peer sitting at 4 points
        held through the whole walk that broke a bare dominance leg, with no
        upper bound short of the peer crossing the threshold itself OR its
        binding reset pulling meaningfully ahead of the active's. Bounded,
        not permanent — at-limit still escapes untouched
        (`_no_return_account` scopes this trigger out entirely), and the
        recovery leg means the bound is no longer just "the active reaches
        its own hard limit": a peer that resets first releases the hold on
        its own schedule, without the active ever needing to burn down to it.

        THE ORDINARY PATH HAS A REAL BASELINE (`leftHeadroom` is a number,
        not null), so it gets three legs, checked in this order, each with
        the margin its axis already uses. Burn cannot manufacture any of
        them: headroom rises only when a window rolls over, the ratio needs
        the active to lose more than half its remaining headroom AND clear
        an extra `SPENT_HEADROOM_PCT` on top, and the binding reset moves
        nearer only when a nearer window starts binding.

          dominance   `> active x HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT`
                      against the ACTIVE. A peer moved AWAY from for a reason
                      other than headroom (e.g. consume-first's reset
                      ordering) can dominate the active from the moment it
                      was left, and self-improvement against its own
                      departure baseline never fires for an account that had
                      nothing to improve on. The `+SPENT_HEADROOM_PCT` on top
                      of the bare ratio is what the bare ratio misses:
                      measured on this branch's own flap fleet (peer frozen
                      4.0 pts, active burning 98.0% -> 98.4%), it flips
                      true at active=1.8 pts purely because the active kept
                      burning; the same walk with the margin added stays
                      false through active=1.6 and only opens once the active
                      is down to a genuine sliver (`x < 0.5`), which is the
                      at-limit escape's territory, not a return worth calling
                      anti-flap. `test_a_burn_walk_never_returns_to_what_it_
                      left` still settles with the margin in place — it makes
                      the boundary harder to cross, not impossible.
          headroom    `+SPENT_HEADROOM_PCT` against the DEPARTURE baseline
                      — below that an edge is under two poll intervals.
          recovery    `-RECOVERY_HYSTERESIS_S` against the DEPARTURE
                      baseline — longer than one poll cycle, so jitter on a
                      reset timestamp is not a recovery.

        NO SNAPSHOT MEANS RELEASE. State written before this field existed, or
        by a switch that never recorded one, carries no evidence either way —
        and of the two failure modes the permanent proactive lockout is the
        worse one, because it is persisted and survives a restart and a week of
        wall clock. Absence of evidence releases. This only gates the
        proactive/consume-first return; `_no_return_account` scopes at-limit
        and failover out of the bar by design, so either trigger still
        escapes the account untouched, and the next successful switch
        overwrites the snapshot outright.
        """
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        came_from = state.get("lastSwitchFrom")
        if came_from is None:
            # Unreachable through `_no_return_account`, the only caller: it
            # returns `None` at its own `came_from is None` check before
            # `recovered` is ever read. Kept `True` (not load-bearing) so a
            # future direct caller gets "no evidence, release" rather than a
            # silent hold.
            return True
        barred = str(came_from)
        if "leftHeadroom" not in state:
            return True          # pre-upgrade record: genuinely no evidence
        h = headroom.get(barred)
        left_headroom = state.get("leftHeadroom")
        left_recovery = state.get("leftRecoveryAt")
        # A `consume-first` departure can ALSO write (None, None) -- the
        # same shape a real failover writes -- whenever the phase-2 refetch's
        # active row is unmeasurable for headroom but still has a known
        # weekly reset (the split shape `oauth.
        # build_usage_result` emits for `utilization: null` plus a
        # `resets_at`). Inferring "failover" from the two nulls then ran the
        # more permissive failover legs (landing floor + recovery-only) on
        # what was really an ordinary departure -- reachable on 32%+ of
        # swept fleets, both directions. `leftTrigger` records the actual
        # trigger so this never has to guess again; a record written before
        # this field existed has no such key, so fall back to the old
        # two-null inference for it (unchanged behaviour for pre-upgrade
        # state).
        left_trigger = state.get("leftTrigger")
        is_failover_snapshot = (
            left_trigger == "failover"
            if left_trigger is not None
            else (left_headroom is None and left_recovery is None)
        )
        if is_failover_snapshot:
            # Failover: real departure, severity unmeasured at the time --
            # not absence of evidence, and there is no baseline to diff
            # against (that is exactly what "unmeasured" means), so this
            # cannot use the active's HEADROOM at all -- see docstring for
            # why reading the active's headroom here is wrong, and the walk
            # that proved it. Two legs, both read-only against CURRENT state
            # (no departure baseline exists to diff against):
            #
            #   landing   `not peer.over` -- under every one of its own
            #             lines: would the ranking accept this peer as a
            #             landing spot right now (the landing gate in
            #             `_rank_candidates`)?
            #   recovery  the peer's binding reset is meaningfully sooner
            #             than the ACTIVE's binding reset. Needed because
            #             `landing` is the exact complement of `_every_
            #             account_above_threshold`: whenever the fleet is
            #             all-spent, `landing` is unsatisfiable by
            #             construction, so without this leg the bar would
            #             hold until the active hit its limit. Releasing the
            #             bar does not choose the peer; the room ranking and
            #             its margin still decide.
            #
            # Burn cannot fake the recovery leg: a reset moves nearer only
            # when a nearer window starts binding, never as a side effect
            # of the active spending down -- the failure mode a bare
            # dominance leg has, guarded directly in the mutation table.
            peer = self._binding(usage.get(barred), settings, thresholds[barred])
            if peer is not None and not peer.over:
                return True
            peer_recovery_ts = _binding_recovery_ts(
                usage.get(barred),
                self._models,
                now,
                threshold=thresholds[barred],
                weekly_threshold=settings.weekly_threshold,
                scale=settings.threshold,
            )
            active_recovery_ts = _binding_recovery_ts(
                usage.get(current),
                self._models,
                now,
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                scale=settings.threshold,
            )
            # The active's recovery must be a REAL measurement, not merely
            # "larger" -- `_binding_recovery_ts` returns `inf` for both
            # "never resets" and "we do not know" (no windows, no
            # `resets_at`, or a stale/past `resets_at`). Reading `inf` as
            # "never" here made `peer < inf - HYST` true for ANY finite
            # peer reset, releasing onto a peer arbitrarily far out on no
            # evidence. `math.isfinite` requires the active to have a
            # genuine, known reset before the comparison even runs --
            # unknown holds, exactly like unreadable already does on the
            # headroom axis.
            #
            # But two of the five `inf` states are ordinary shapes for an
            # active that is plainly alive and burning -- a `pct` reported
            # with no `resets_at`, or a `resets_at` already elapsed -- not
            # unknowns. Reading all five as "unknown, hold" pins the engine
            # on a near-spent active for up to a full window even when the
            # peer is back within `RECOVERY_HORIZON_S`. Requiring EITHER a known
            # active reset OR a peer inside that horizon keeps `isfinite`'s
            # intended release (a known active vs. an arbitrarily-far peer
            # still needs `isfinite`) while letting a near peer through
            # regardless of why the active's own reset reads `inf`.
            return (
                (
                    math.isfinite(active_recovery_ts)
                    or peer_recovery_ts - now <= RECOVERY_HORIZON_S
                )
                and peer_recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S
            )
        # Dominance over the ACTIVE, only reached once a real baseline is
        # confirmed to exist above -- a peer that was already miles ahead of
        # the active at departure (moved for a DIFFERENT reason -- e.g.
        # consume-first's reset ordering, not headroom) never "improves" on
        # its own baseline and would stall on self-improvement alone despite
        # dominating throughout.
        #
        # `active_headroom is None` means "we could not read the active this
        # tick" -- reachable through the consume-first two-phase commit,
        # which reassigns `active_headroom` from a fresh
        # refetch without re-classifying the trigger. That is a DIFFERENT
        # state from "readable, but does not dominate" and must not answer
        # the same way: fall back to the landing-eligible test the failover
        # branch above uses when IT has no baseline to compare against
        # either, rather than silently treating "unreadable" as "no
        # dominance".
        #
        # DEFENSIVE, not currently outcome-changing: measured exhaustively,
        # `active_headroom=None` on this path closes
        # BOTH of `_rank_candidates`'s gates before this leg is ever asked
        # (`_every_account_above_threshold` is False on a None active, and
        # the consume-first `active_reset_ts` gate is None too), so no
        # fleet shape has been found where this branch changes a `tick()`
        # outcome. Kept because the call IS reachable (confirmed via the
        # phase-2 refetch) and a future change to those gates could make it
        # live without anyone revisiting this function -- silently reading
        # None as "no dominance" would then be exactly the bug the
        # unreadable-active fallback was added for.
        if h is not None:
            if active_headroom is not None:
                if h > active_headroom * HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT:
                    return True
            else:
                peer = self._binding(
                    usage.get(barred), settings, thresholds[barred]
                )
                if peer is not None and not peer.over:
                    return True
        if (
            isinstance(left_headroom, (int, float))
            and h is not None
            and h >= min(left_headroom + SPENT_HEADROOM_PCT, 100.0)
        ):
            return True
        # `None` is the JSON-safe spelling of "unknown or already past", which
        # `_binding_recovery_ts` returns as `inf`: an account nobody can
        # schedule around. Moving off it onto a real reset IS the improvement.
        was = left_recovery if isinstance(left_recovery, (int, float)) else float("inf")
        return (
            _binding_recovery_ts(
                usage.get(barred),
                self._models,
                now,
                threshold=thresholds[barred],
                weekly_threshold=settings.weekly_threshold,
                scale=settings.threshold,
            )
            < was - RECOVERY_HYSTERESIS_S
        )

    def _priority_ready(
        self, value: dict | str | None, headroom: float | None,
        settings: AutoSwitchSettings, threshold: float,
    ) -> bool:
        """Priority rotation never lands at or above any configured line."""
        binding = self._binding(value, settings, threshold)
        return (
            headroom is not None and headroom > 0
            and binding is not None and not binding.over
        )

    def _rank_priority_candidates(
        self, *, oauth_candidates: list[str],
        usage: dict[str, dict | str | None], headroom: dict[str, float | None],
        current: str, active_enabled: bool, settings: AutoSwitchSettings,
        now: float, thresholds: Mapping[str, float],
        policies: Mapping[str, AccountPolicy],
        trigger: str = "priority",
        login_left: Mapping[str, float] | None = None,
    ) -> tuple[list[str], bool, float | None]:
        """Highest usable tier, then earliest weekly reset, with stable ties.

        Pure snapshot ranking, also used after the pre-switch refresh. Unknown
        reset times sort last within a tier; an eligible active account wins
        equal keys, so changing usage alone cannot cause ping-pong. Unlike the
        existing strategies, even at-limit/failover never selects an account
        at its switch line. Priorities do not bypass eligibility checks.

        A login about to end ranks behind every other (``LOGIN_ENDING_S``),
        a layer above the tiers. Leaving the active account for its login
        (``login-expiry``) takes any ready account whose login is not ending,
        whatever its tier; a move by choice never lands on a login within
        ``LOGIN_LEAVE_S`` of its end.
        """
        def key(num: str) -> tuple[int, float]:
            reset = _seven_day_reset_ts(usage.get(num), now)
            return (-policies.get(num, AccountPolicy()).priority,
                    reset if reset is not None else float("inf"))

        active_key = (
            key(current)
            if trigger != "login-expiry" and active_enabled and self._priority_ready(
                usage.get(current), headroom.get(current), settings, thresholds[current]
            ) else None
        )
        ordered = [
            num for num in oauth_candidates
            if self._priority_ready(usage.get(num), headroom.get(num), settings, thresholds[num])
            and (active_key is None or key(num) < active_key)
            and not (trigger == "login-expiry" and _login_ending(login_left, num))
            and not (trigger in _CHOSEN_MOVES and _login_leaving(login_left, num))
        ]
        # Sequence order breaks candidate ties.
        ordered.sort(key=lambda num: (_login_ending(login_left, num), *key(num)))
        return (
            ordered,
            any(headroom.get(num) is not None for num in oauth_candidates),
            _seven_day_reset_ts(usage.get(current), now),
        )

    def _rank_candidates(
        self,
        *,
        trigger: str,
        consume_first: bool,
        oauth_candidates: list[str],
        no_return: str | None,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        current: str,
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
        # See `_no_return_account`: optional, defaulting to the global line
        # for every account, so a caller without per-account context behaves
        # exactly as this function did before per-account thresholds existed.
        thresholds: Mapping[str, float] | None = None,
        # Seconds until each account's saved login ends (negative once past;
        # absent without an end date, or with autoswitch.watchLoginExpiry
        # off). Optional for the same reason as ``thresholds``.
        login_left: Mapping[str, float] | None = None,
    ) -> tuple[list[str], bool, float | None]:
        """Filter and rank OAuth candidates for this tick's trigger.

        Returns ``(ordered, any_known, active_reset_ts)``. Pure — no emits,
        no state writes — so the consume-first two-phase commit can run it
        twice per tick: on the stored snapshot to decide provisionally, then
        on the escalated refetch to re-verify before switching.

        A candidate whose login ends within ``LOGIN_ENDING_S``, or whose date
        has passed, sorts behind every other, whatever the strategy; a move
        by choice never lands on one inside ``LOGIN_LEAVE_S`` of its date;
        and ``login-expiry`` takes only candidates whose login is not ending.
        """
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        # weekly-first is `best` with consume-first's ranking: the same
        # departure line, landing gates, hysteresis and escapes as `best`, but
        # a proactive move picks the eligible account whose weekly window
        # resets soonest, since its unused weekly quota is lost first.
        weekly_first = settings.strategy == "weekly-first"
        # consume-first ranks by soonest weekly reset; a proactive (below-
        # threshold) target must reset strictly sooner than where we are.
        active_reset_ts = (
            _seven_day_reset_ts(usage.get(current), now) if consume_first else None
        )
        # One binding window per account under THIS snapshot's lines — the
        # consume-first phase-2 refetch hands in fresh `usage`, so nothing the
        # trigger computed is reused here.
        bindings = {
            num: self._binding(usage.get(num), settings, thresholds[num])
            for num in (*oauth_candidates, current)
        }
        active_binding = bindings[current]
        # Policy headroom against the active's own lines, for the hysteresis
        # gate and the sort keys below; raw when it reports no window.
        active_lh = (
            active_binding.line_headroom
            if active_binding is not None
            else active_headroom
        )
        # When NOTHING is under its lines — the active account and every
        # candidate each at or over its own switch lines — "land somewhere
        # healthy" has no answer, and holding out for one costs the user the
        # session. Sitting still means burning the active account to 100% and
        # taking a hard limit with a peer that still has room never tried. So
        # in that state the landing rule is dropped and every strategy ranks
        # by the most room left before a limit: RAW headroom, `100 - max pct`
        # over the 5h, 7d and configured per-model windows, whatever lines
        # they carry.
        #
        # Not by soonest reset. Ranking a nearly spent account ahead of one
        # with room because its window rolls over first lands on it at 98-99%,
        # where it hits its limit within a poll or two, and holds the active
        # there too while a peer that resets sooner is preferred to one with
        # real room. Measured over 32h of a 28-account fleet: every one of 18
        # switches onto a target already at 95% or more came through that
        # ranking. A reset only breaks an exact room tie. When every
        # candidate is exhausted nothing qualifies, and the all-exhausted
        # sleep wakes at the earliest reset, where that account has the most
        # room.
        #
        # Not by line headroom either. Past its lines an account's line
        # headroom is its room rescaled by how much room its line reserved,
        # so with per-account lines (global 90) a 96% account on a 95 line
        # scores 8 against an 85% account on an 80 line's 7.5, and the
        # ranking lands on the one four points from a hard limit: the failure
        # above, through a different door. Every account here has crossed the
        # lines that make line headroom meaningful, and the anti-flap margin
        # is raw (`_all_above_margin_met`), so the key is raw too, keeping
        # the filter and the sort on one axis. The cost is that a weekly point
        # counts the same as a five-hour one, though it is more work; the
        # engine has no exchange rate between windows, and a line is a policy
        # on when to leave, not a measure of capacity.
        #
        # Deliberately narrow. It engages only when every measured OAuth
        # candidate is at/over its own lines, so a single peer still under
        # them wins the normal way. A proactive move needs the active over
        # its lines too; the escapes leave whatever the active reads, and
        # failover cannot read it at all, so for them the candidates alone
        # decide.
        over_by_account = {
            num: (b.over if b is not None else None) for num, b in bindings.items()
        }
        if trigger in ("at-limit", "failover"):
            all_above = _every_candidate_above_threshold(
                oauth_candidates, over_by_account
            )
        else:
            all_above = _every_account_above_threshold(
                oauth_candidates,
                over_by_account,
                active_binding.over if active_binding is not None else None,
            )

        qualifying: list[tuple[tuple, str]] = []
        any_known = False
        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None:
                continue
            any_known = True          # it EXISTS and is readable either way
            if h <= 0:
                continue  # itself at its limit — never a target
            if num == no_return:
                continue  # the account we just left; see _no_return_account
            if trigger == "login-expiry" and _login_ending(login_left, num):
                continue  # leaving one login about to end for another is no move
            if trigger in _CHOSEN_MOVES and _login_leaving(login_left, num):
                continue  # the next check would leave it again (ping-pong)
            binding = bindings[num]
            # Policy headroom against the candidate's own lines, and whether
            # any of them is reached; raw `h` / the single line when it
            # reports no window (a readable headroom rules that out).
            lh = binding.line_headroom if binding is not None else h
            over = (
                binding.over
                if binding is not None
                else (100.0 - h) >= thresholds[num]
            )
            reset_ts = (
                _seven_day_reset_ts(usage.get(num), now)
                if consume_first or weekly_first
                else None
            )
            if trigger in ("proactive", "consume-first", "login-expiry"):
                # Landing must be healthy: an account at/over any of its own
                # lines would re-trigger on the very next tick. At-limit and
                # failover are escapes that skip this whole block — any account
                # with real headroom beats a blocked or dead one.
                if over and not all_above:
                    continue
                if all_above:
                    # Checked before the strategies, because with nothing under
                    # its lines the strategy question is moot: consume-first
                    # exists to spend perishable WEEKLY quota, and every account
                    # here is about to be blocked on a window. Both strategies
                    # want the account with the most room, so both take this
                    # gate and the matching key below. (Ordering matters: `if
                    # consume_first` catching first filtered on weekly ordering
                    # while the key sorted on room, two different axes, and
                    # left consume-first users with no anti-flap guard at all.)
                    if not _all_above_margin_met(h, active_headroom or 0.0):
                        continue
                elif trigger == "login-expiry":
                    # The login, not usage, is why: any healthy landing will
                    # do, with no hysteresis against the active account and no
                    # sooner-reset rule.
                    pass
                elif consume_first:
                    # Purely proactive on reset ordering: below the threshold,
                    # only move to accounts whose weekly window resets sooner
                    # than the active one (above the threshold we must move, so
                    # any healthy account qualifies and the sort picks soonest).
                    if trigger == "consume-first" and (
                        reset_ts is None
                        or active_reset_ts is None
                        or reset_ts >= active_reset_ts
                    ):
                        continue
                elif active_headroom is not None:
                    # best: the candidate must beat the active account by the
                    # full hysteresis margin (a one-way move like 99%→89%
                    # qualifies; near-line pairs can't flap back). Measured in
                    # policy headroom, so a 7d 93% candidate under a 97 line
                    # beats a 5h 95% active under 85 — raw headroom (7 vs 5)
                    # would park on the account about to hit its limit.
                    if lh - active_lh < settings.hysteresis_pct:
                        continue
            if all_above:
                # Every trigger, escapes included: at-limit and failover skip
                # the gate above, but an escape sorting by consume-first's
                # weekly key here lands on whichever spent account resets
                # first, and one sorting by line headroom on whichever sits on
                # the highest line. The reset breaks an exact room tie, where
                # sooner is plainly better than a lower slot number. It is the
                # reset of the window the room is measured on, the fullest one
                # (no lines passed), since its rollover is what gives the
                # account room again.
                key: tuple = (
                    -h,
                    _binding_recovery_ts(usage.get(num), self._models, now),
                )
            elif consume_first or (weekly_first and trigger in ("proactive", "login-expiry")):
                # Soonest weekly reset first (unknown resets sort last), most
                # policy headroom breaks ties, then sequence order. weekly-first
                # keeps `best`'s headroom order for the at-limit and failover
                # escapes, which may land on accounts over their lines.
                key = (reset_ts if reset_ts is not None else float("inf"), -lh)
            else:
                key = (-lh,)
            # A login about to end sorts behind every other: a layer above
            # the strategy's own order.
            qualifying.append(((_login_ending(login_left, num), *key), num))
        # Ascending by the strategy's key; list order (sequence order) breaks ties.
        qualifying.sort(key=lambda t: t[0])
        return [num for _, num in qualifying], any_known, active_reset_ts

    # -- adaptive usage scheduling ---------------------------------------------

    def _collect_scheduled_usage(
        self,
        current: str,
        quarantined: set[str] = frozenset(),
        *,
        threshold: float | None = None,
        weekly_threshold: float | None = None,
    ) -> tuple[dict, dict[str, dict | str | None], dict[str, float | None]]:
        """Two-phase usage collection with an O(1) baseline.

        Phase A fetches the active account (when its persisted poll plan says
        it is due — poll_policy's urgent mode is what tightens that cadence
        near the band) plus ONE due candidate (the one with the stalest data
        — never-fetched first, then oldest fetch); everyone else is served
        from the usage store. Phase B refetches ALL candidates and recomputes
        before any switch decision when a switch could be near: one of the
        active account's windows within ``ESCALATION_MARGIN_PCT`` of its own
        switch line, or active usage unknown (failover must not run on stale
        candidate data).
        At-limit, proactive, and ordinary unknown-usage failover selection
        never runs on the pre-escalation snapshot — those triggers imply the
        escalation condition (the deliberate exception: an owned-and-expired
        active is excluded above, so a post-idle-hold failover can run
        without escalating). The consume-first trigger can fire outside the
        escalation band, so it instead decides *provisionally* on the stored
        snapshot and, only when a switch would fire, re-runs an escalated
        collection and re-verifies the choice in ``_tick_inner`` (two-phase
        commit), plus a per-target ``UsageEntry.fresh`` gate before
        performing.

        Stalest-first needs no rotation cursor: it reads the persisted store,
        so the loop and cron-driven ``--once`` runs schedule identically.
        Backoff (``backoffUntil``) is enforced by the collector even for the
        active account — a Retry-After must never be defeated — and during an
        idle-hold no candidate is polled at all (slow crawl for everything).
        Adapted cadences are persisted by the collector itself after each
        fetch (shared with every other surface), not by the engine.

        Returns ``(entries, usage, headroom)`` where ``usage`` carries
        decision values and ``headroom`` the derived headroom per account.
        """
        now = self.clock()
        # Reads stamped from here on are this check's (``_observe_reads``).
        self._collect_started = now
        self._pass_answered = False
        self._pass_failed = {}
        # Quarantined accounts can never be switch targets, so spending the
        # single alternate poll slot (or an escalation fetch) on one is wasted.
        candidates = [
            n
            for n in self.switcher.switchable_account_numbers()
            if n != current and n not in quarantined
        ]

        pre = self.switcher.usage_entries_by_account(fetch=set())
        plan: set[str] = set()
        active_pre = pre.get(current)
        # The active account is nominated when never fetched, poll-due per its
        # persisted plan, or (no plan yet) past the normal cadence floor. The
        # collector's reserve() honors due-ness even inside the serve TTL, so
        # an urgent plan (60s while burning near the band) actually fetches.
        # A candidate-style plan (slower than any active plan can be) left
        # over from a role change the switcher never saw (e.g. a manual
        # login) is overridden past the active age cap. Exhausted accounts
        # carry their own bounded plan and become due normally.
        stale_candidate_plan = (
            active_pre is not None
            and active_pre.age_s is not None
            and active_pre.age_s >= poll_policy.ACTIVE_MAX_INTERVAL_S
            and (active_pre.poll_interval_s or 0.0)
            > poll_policy.ACTIVE_MAX_INTERVAL_S
            and (binding_pct(active_pre.last_good, self._models) or 0.0) < 100.0
        )
        overslept_plan = (
            active_pre is not None
            and plan_oversleeps_interval(active_pre, now)
        )
        if (
            active_pre is None
            or active_pre.age_s is None
            or stale_candidate_plan
            or overslept_plan
            or (
                active_pre.next_poll_at is not None
                and now >= active_pre.next_poll_at
            )
            or (
                active_pre.next_poll_at is None
                and active_pre.age_s >= poll_policy.MIN_INTERVAL_S
            )
        ):
            plan.add(current)
        if self._idle_hold_since is None:
            pick = due_candidate(candidates, pre, now)
            if pick is None:
                disabled = [
                    n
                    for n in self.switcher.disabled_account_numbers()
                    if n != current and n not in quarantined
                ]
                pick = due_candidate(disabled, pre, now)
            if pick is not None:
                plan.add(pick)
        entries = self.switcher.usage_entries_by_account(
            fetch=plan,
            # A candidate-style plan on the active slot is deliberately
            # overridden after the active age cap; every other baseline
            # nomination preserves a valid future plan under the store lock.
            scheduled=not stale_candidate_plan,
        )
        self._observe_reads(entries)
        usage = {num: entry.decision_value() for num, entry in entries.items()}

        active_value = usage.get(current)
        active_headroom = oauth.account_headroom(
            active_value if isinstance(active_value, dict) else None, self._models
        )
        # The caller's tick-snapshotted lines, so one tick fetches and decides
        # on the same values even if apply_threshold() lands mid-tick. No
        # threshold means "the engine's own" for BOTH lines: None is a legal
        # weekly value, so it cannot mean "not passed".
        if threshold is None:
            threshold = self.settings.threshold
            weekly_threshold = self.settings.weekly_threshold
        # Any window of the active within the margin of ITS OWN line: a 5h
        # window closing on its line under a flat, higher weekly window is a
        # switch that is near, whatever the binding max says. With one line
        # this is exactly "binding utilization within the margin".
        near_a_line = any(
            pct >= window_line(label, threshold, weekly_threshold) - ESCALATION_MARGIN_PCT
            for label, pct, _ in oauth.relevant_windows(
                active_value if isinstance(active_value, dict) else None, self._models
            )
        )
        escalate = bool(candidates) and (
            (active_headroom is None and active_value != USAGE_TOKEN_EXPIRED)
            or (active_headroom is not None and near_a_line)
        )
        if escalate:
            escalation_fetch = {current, *candidates}
            # Escalation may beat ordinary candidate plans to obtain a fresh
            # switch decision, but a decision-trusted exhausted row cannot be
            # a target. Preserve any wider post-429 plan instead of refetching
            # that token at the bounded all-exhausted wake cadence.
            for num in tuple(escalation_fetch):
                entry = entries.get(num)
                value = usage.get(num)
                planned_headroom = oauth.account_headroom(
                    value if isinstance(value, dict) else None, self._models
                )
                if (
                    entry is not None
                    and entry.next_poll_at is not None
                    and now < entry.next_poll_at
                    and (entry.poll_interval_s or 0.0)
                    > poll_policy.EXHAUSTED_INTERVAL_S
                    and planned_headroom is not None
                    and planned_headroom <= 0
                ):
                    escalation_fetch.remove(num)
            entries = self.switcher.usage_entries_by_account(
                fetch=escalation_fetch
            )
            self._observe_reads(entries)
            usage = {num: entry.decision_value() for num, entry in entries.items()}

        headroom = _headroom_by_account(usage, self._models)
        return entries, usage, headroom

    def _perform(
        self,
        number: str,
        email: str,
        trigger: str,
        left: tuple[float | None, float],
        *,
        skip_failed: bool = False,
    ) -> TickOutcome:
        """Switch to ``number`` and record it. ``skip_failed`` (leaving a
        key): a switch to a subscription that fails, rolled back, answers
        ``_SKIPPED`` with a ``switch-failed`` hold instead of raising, so
        the caller tries the next account (decision A9)."""
        cause = self._switch_cause(number)
        if self.dry_run:
            current = self.switcher.current_account_number()
            current_email = self.switcher.account_email(current) if current else ""
            self._emit(
                SwitchEvent(
                    trigger=trigger,
                    from_ref=_ref(current, current_email) if current else None,
                    to_ref=_ref(number, email),
                    dry_run=True,
                    **cause,
                )
            )
            return TickOutcome.SWITCHED

        # Hold the state lock across the whole recheck -> switch -> record
        # sequence so two concurrent engines (loop + cron --once) make one
        # serialized decision: the loser re-reads the winner's lastSwitchAt
        # and backs off instead of double-switching. No deadlock cycle: the
        # switch path (qswap FileLock + Claude Code locks) never takes the
        # state lock.
        with self._state_lock():
            state = self._read_state()
            if trigger in (
                "proactive", "consume-first", "priority", "key-return", "login-expiry",
            ) and self._in_cooldown(state):
                self._emit(
                    NoSwitchEvent(reason="cooldown", wait_s=self._cooldown_left(state))
                )
                return TickOutcome.NO_ACTION

            try:
                extra = {}
                if (
                    self._key_helper_ready() is not None
                    and self.switcher.account_kind_for(number) == "api_key"
                ):
                    extra["entered_by"] = "engine"
                result = self.switcher.switch_to(number, json_output=True, **extra)
            except KeyHelperUnavailableError as e:
                self._emit(NoSwitchEvent(
                    reason="key-helper-unavailable",
                    detail=f"qswap cannot add the key line: {e.reason}",
                    account=number,
                ))
                return TickOutcome.BLOCKED
            except SessionsRunningError as e:
                # Sessions started between the decision and the switch: the
                # same refusal the decision makes, and nothing changed.
                from ai_quota_swap import display

                self._emit(_api_key_sessions_event(
                    number, display.blocking_sessions(e.sessions, e.unreadable),
                    getattr(e, "records", ()),
                ))
                return TickOutcome.BLOCKED
            except RetryableSwitchError as e:
                # Nothing changed, and the provider says a later try is safe
                # (Codex: a running Codex may be renewing the live token right
                # now). Not an error, and nothing against the target: hold,
                # and the next tick asks again. Claude Code never raises it.
                self._emit(NoSwitchEvent(reason="switch-deferred", detail=str(e)))
                return TickOutcome.NO_ACTION
            except ProviderError as e:
                if self.switcher.account_kind_for(number) == "api_key" and isinstance(
                    e, SwitchError
                ):
                    # A slot that cannot give a key (its saved credential is
                    # not a key, or none is saved): nothing changed. Like any
                    # unavailable candidate, the next one is tried; said
                    # once per episode.
                    self._emit(NoSwitchEvent(
                        reason="key-unusable", detail=str(e), account=str(number),
                    ))
                    return _SKIPPED
                if not skip_failed:
                    raise
                # Leaving a key: the switch to this subscription failed and
                # was rolled back (the line is back in). The next account is
                # tried, the account underneath last, so the engine never
                # stays on a key past its limit over one broken backup.
                _logger.warning("Switch to account %s failed: %s", number, e)
                self._emit(NoSwitchEvent(
                    reason="switch-failed", detail=str(e), account=str(number),
                ))
                return _SKIPPED
            if not result or not result.get("switched"):
                self._emit(
                    NoSwitchEvent(
                        reason="already-active",
                        detail=(result or {}).get("reason", ""),
                    )
                )
                return TickOutcome.NO_ACTION

            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = number
            # WHERE we came from, so the next tick can refuse to undo this,
            # and WHAT IT LOOKED LIKE, so that refusal has a release that burn
            # cannot fake. See `_left_account_recovered` for why the present
            # state alone cannot supply one. `inf` is stored as null: it is not
            # portable JSON, and every other reader of this file would have to
            # learn about it.
            state["lastSwitchFrom"] = (result.get("from") or {}).get("number")
            state["leftHeadroom"], recovery = left
            state["leftRecoveryAt"] = None if recovery == float("inf") else recovery
            # A `consume-first` phase-2 refetch can write the SAME (None,
            # None) shape a `failover` departure writes, whenever the
            # refetched active row has a `pct` but is otherwise unmeasurable
            # in the same tick its weekly reset is known --
            # `account_headroom` needs a numeric `pct`, `_seven_day_reset_ts`
            # needs only `resets_at`. Inferring the trigger from the two
            # nulls then runs the wrong legs. Record it directly so the
            # reader never has to guess.
            state["leftTrigger"] = trigger
            left_key = self._key_left_record(result, trigger, cause)
            if left_key is not None:
                state[KEY_LEFT] = left_key
            source = (result.get("from") or {}).get("number")
            if trigger == "at-limit" and cause.get("limit_reason") == KEYS_OFF and source:
                state[KEYS_OFF_LEFT] = self._keys_off_record(str(source))
            atomic_write_json(self.state_path, state)

        self._emit(
            SwitchEvent(
                trigger=trigger,
                from_ref=result.get("from"),
                to_ref=result.get("to"),
                warnings=result.get("warnings", []),
                **cause,
            )
        )
        return TickOutcome.SWITCHED

    def _key_left_record(self, result: Mapping, trigger: str, cause: Mapping) -> dict | None:
        """``keyLeft`` for a switch that left an API key at its limit (its
        budget, its credit, no spend figure, no limit at all): until a
        subscription has room the engine enters no other key, so a key's
        brake is never the way to another key through a full subscription
        (A10). API keys turned off need no record: no key is entered then."""
        reason = cause.get("limit_reason")
        source = (result.get("from") or {}).get("number")
        if trigger != "at-limit" or not reason or reason == KEYS_OFF or source is None:
            return None
        if self.switcher.account_kind_for(str(source)) != "api_key":
            return None
        return {"account": str(source), "reason": str(reason), "at": self.clock()}

    # -- helpers --------------------------------------------------------------

    def _binding(
        self, value: dict | str | None, settings: AutoSwitchSettings, line: float
    ) -> BindingWindow | None:
        """The window binding this account under the tick's lines (see
        ``lines.binding_window``), or None when it reports no window. ``line``
        is the account's effective threshold from the tick's map. Reads
        only ``self._models`` and the ``settings`` it is handed, never
        ``self.settings``: a tick snapshots its settings once, and the ranking
        helpers are exercised directly on bare engines."""
        return binding_window(
            oauth.relevant_windows(
                value if isinstance(value, dict) else None, self._models
            ),
            line,
            settings.weekly_threshold,
            scale=settings.threshold,
        )

    def _display_name(self) -> str:
        """The provider's product name, for event text shown for every provider."""
        return getattr(self.switcher, "display_name", None) or "Claude Code"

    def _add_command(self) -> str:
        """The qswap command that captures the live login, for event text.
        A provider may name its own (``add_command``); Claude Code's is the
        default."""
        return getattr(self.switcher, "add_command", None) or "qswap --add-account"

    def _in_cooldown(self, state: dict) -> bool:
        last = state.get("lastSwitchAt")
        if not isinstance(last, (int, float)):
            return False
        return (self.clock() - last) < self.settings.cooldown_seconds

    def _cooldown_left(self, state: dict) -> float | None:
        """Seconds of cooldown still to run, for the no-switch text."""
        last = state.get("lastSwitchAt")
        if not isinstance(last, (int, float)):
            return None
        return max(0.0, self.settings.cooldown_seconds - (self.clock() - last))

    # -- human text ----------------------------------------------------------
    #
    # What the events' words need beyond their JSON: aliases, the provider,
    # and how each account stood this tick. Best-effort and read-only: a
    # failure here costs a label, never a tick, and no decision reads it.

    def _provider_id(self) -> str:
        provider = getattr(self.switcher, "provider_id", None)
        return provider if isinstance(provider, str) and provider else "claude"

    def _alias_names(self) -> dict[str, str]:
        """Account number -> alias, read once per tick."""
        lister = getattr(self.switcher, "list_aliases", None)
        if lister is None:
            return {}
        try:
            return {
                str(row[0]): str(row[1])
                for row in lister()
                if isinstance(row, (tuple, list)) and len(row) >= 2 and row[1]
            }
        except Exception as e:  # labels only; never cost the tick
            _logger.debug("could not read aliases for the auto log: %r", e)
            return {}

    def _switch_cause(self, number: str) -> dict:
        """The human-only facts a ``SwitchEvent`` quotes as its reason."""
        cause = self._tick_cause
        priority_up = None
        policies = cause.get("policies")
        current = self._context.active if self._context is not None else None
        if isinstance(policies, Mapping) and current is not None:
            mine = policies.get(current, AccountPolicy()).priority
            theirs = policies.get(number, AccountPolicy()).priority
            priority_up = theirs > mine
        return {
            "binding": cause.get("binding"),
            "over_budget": bool(cause.get("over_budget")),
            "priority_up": priority_up,
            "limit_reason": cause.get("limit_reason"),
            "back_underneath": bool(cause.get("back_underneath")),
            "reset_notes": tuple(cause.get("reset_notes") or ()),
            "resets_kept": tuple(cause.get("resets_kept") or ()),
            "limit_source": cause.get("limit_source"),
            "before_key": bool(cause.get("before_key")),
            "target_binding": (cause.get("target_bindings") or {}).get(number),
            "scan_failure": cause.get("scan_failure"),
            "measures_first": self.dry_run and number in (cause.get("ledger_keys") or ()),
            "login_ends_at": cause.get("login_ends_at"),
            "login_left_s": cause.get("login_left_s"),
        }

    def _account_views(
        self,
        entries: Mapping[str, object],
        usage: Mapping[str, dict | str | None],
        state: dict,
        current: str,
        thresholds: Mapping[str, float],
        settings: AutoSwitchSettings,
    ) -> tuple[AccountView, ...]:
        """How every managed account stands on this tick, for human text:
        what the per-account comparison and a blocked tick's reasons say."""
        try:
            quarantine = state.get("quarantine")
            quarantine = quarantine if isinstance(quarantine, dict) else {}
            switchable = set(self.switcher.switchable_account_numbers())
            lister = getattr(self.switcher, "disabled_account_numbers", None)
            disabled = set(lister()) if lister is not None else set()
            names = self._context.names if self._context is not None else {}
            numbers = sorted(
                {str(n) for n in (*entries, *switchable, *disabled)},
                key=lambda n: (0, int(n)) if n.isdigit() else (1, n),
            )
            views = tuple(
                self._account_view(
                    num, entries.get(num), usage.get(num), quarantine,
                    switchable, disabled, current, thresholds, settings, names,
                )
                for num in numbers
            )
            return self._with_backup_labels(views)
        except Exception as e:  # labels only; never cost the tick
            _logger.debug("could not describe accounts for the auto log: %r", e)
            return ()

    def _account_view(
        self,
        num: str,
        entry: object,
        value: dict | str | None,
        quarantine: Mapping,
        switchable: set[str],
        disabled: set[str],
        current: str,
        thresholds: Mapping[str, float],
        settings: AutoSwitchSettings,
        names: Mapping[str, str],
    ) -> AccountView:
        base = AccountView(
            number=num,
            email=self.switcher.account_email(num) or "",
            alias=names.get(num, ""),
            line=thresholds[num],
            weekly_line=settings.weekly_threshold,
        )
        if num in quarantine:
            reason = quarantine[num].get("reason") if isinstance(quarantine[num], dict) else None
            return replace(base, state="needs-relogin", set_aside=str(reason) if reason else None)
        if value == USAGE_RELOGIN_REQUIRED:
            return replace(base, state="needs-relogin")
        from ai_quota_swap.json_output import USAGE_STANDING_BY

        if value == USAGE_STANDING_BY:
            return replace(base, state="standing-by")
        if num != current:
            if num in disabled:
                return replace(base, state="disabled")
            if num not in switchable:
                return replace(base, state="no-login")
        if self.switcher.account_kind_for(num) == "api_key":
            used = bool(settings.include_api_key_accounts)
            return replace(
                base, state="api-key", used=used,
                key_hold=self._view_key_hold(num, entry) if used else None,
            )
        age = getattr(entry, "age_s", None)
        if isinstance(value, dict):
            return replace(
                base,
                windows=tuple(_window_pcts(value, self._models).items()),
                age_s=age if isinstance(age, (int, float)) and age > STALE_OK_S else None,
            )
        if isinstance(value, str):
            return replace(base, state="sentinel", sentinel=value)
        error = getattr(entry, "last_error", None)
        last_good = getattr(entry, "last_good", None)
        if isinstance(last_good, dict):
            return replace(
                base,
                state="stale",
                windows=tuple(_window_pcts(last_good, self._models).items()),
                age_s=age if isinstance(age, (int, float)) else None,
                error=error,
            )
        if error:
            return replace(base, state="unavailable", error=error)
        return replace(base, state="not-read")

    # -- backup tokens (docs/design/backup-token.md) ------------------------------
    #
    # A setup-token kept as a login's backup (``qswap add-token --backup-for``).
    # The switcher keeps it out of rotation while its login works and reads it
    # only once the login needs re-login; the engine adds two moves: a login
    # that ends while active fails over to its token first, and a token that is
    # active while its login works again goes back to the login (trigger
    # ``backup-return``, which no cooldown holds). Inert for a provider
    # without ``backup_links`` and for anyone with no backup token.

    def _backup_links(self) -> dict[str, str]:
        """Backup token -> its login, as the switcher has them."""
        getter = getattr(self.switcher, "backup_links", None)
        if not callable(getter):
            return {}
        try:
            return dict(getter())
        except Exception as e:  # a link that cannot be read is no link
            _logger.debug("could not read the backup tokens: %r", e)
            return {}

    def _backup_first(
        self, current: str, ordered: list[str],
        usage: Mapping[str, object], headroom: Mapping[str, float | None],
        quarantined: Collection[str], thresholds: Mapping[str, float],
        settings: AutoSwitchSettings,
    ) -> list[str]:
        """The targets with the active account's backup token first, when
        the active login needs re-login and the token is among them under
        its own lines: the same subscription and quota, so the failover goes
        there first. Over a line, it keeps its place in the ranking."""
        if not ordered:
            return ordered
        if current not in quarantined and usage.get(current) != USAGE_RELOGIN_REQUIRED:
            return ordered
        from ai_quota_swap.backup_token import backups_by_parent

        backup = backups_by_parent(self._backup_links()).get(str(current))
        if backup is None or backup not in ordered or not self._under_lines(
            backup, usage, headroom, thresholds, settings,
        ):
            return ordered
        return [backup, *(n for n in ordered if n != backup)]

    def _under_lines(
        self, num: str, usage: Mapping[str, object], headroom: Mapping[str, float | None],
        thresholds: Mapping[str, float], settings: AutoSwitchSettings,
    ) -> bool:
        """Whether ``num`` reads under every one of its switch lines."""
        room = headroom.get(num)
        if room is None or room <= 0:
            return False
        binding = self._binding(usage.get(num), settings, thresholds[num])
        return not (binding.over if binding is not None else (100.0 - room) >= thresholds[num])

    def _return_from_backup(
        self,
        current: str,
        entries: Mapping[str, object],
        usage: Mapping[str, object],
        headroom: Mapping[str, float | None],
        thresholds: Mapping[str, float],
        settings: AutoSwitchSettings,
        quarantined: Collection[str],
        state: Mapping,
    ) -> TickOutcome | None:
        """The active account is a backup token whose login works again (a
        renewal by ``qswap login N``): back to the login now, whatever the
        cooldown (trigger ``backup-return``).

        On a read, never on a missing flag: the login must have been read
        successfully since the move onto the token (``lastSwitchAt``; this
        check, when the engine did not make that move). Without such a read
        it is read now. Then it must read under every switch line; otherwise
        (over a line, unread, disabled, set aside) the normal rules decide,
        and None is returned."""
        parent = self._backup_links().get(str(current))
        if parent is None:
            return None
        if parent in quarantined or usage.get(parent) == USAGE_RELOGIN_REQUIRED:
            return None
        if parent not in self.switcher.switchable_account_numbers():
            return None
        moved = (
            _number(state.get("lastSwitchAt"))
            if str(state.get("lastSwitchTo")) == str(current) else None
        )
        fetched = _number(getattr(entries.get(parent), "fetched_at", None))
        read_since = fetched is not None and (
            fetched > moved if moved is not None
            else self._collect_started is not None and fetched >= self._collect_started
        )
        if not read_since:
            reader = getattr(self.switcher, "refresh_usage", None)
            if not callable(reader):
                return None
            started = self.clock()
            try:
                entry = reader({parent}).get(parent)
            except Exception as e:  # the next check reads again
                _logger.debug("could not read account %s before going back: %r", parent, e)
                return None
            fetched = _number(getattr(entry, "fetched_at", None))
            if entry is None or fetched is None or fetched < started:
                return None  # no read now: the normal rules decide
            value = entry.decision_value()
            if value == USAGE_RELOGIN_REQUIRED or not isinstance(value, dict):
                return None
            usage = {**usage, parent: value}
            headroom = {**headroom, parent: oauth.account_headroom(value, self._models)}
        if not self._under_lines(parent, usage, headroom, thresholds, settings):
            return None
        email = self.switcher.account_email(parent)
        if not self.dry_run:
            status = self._freshen_target(parent, email)
            if status in ("invalid_grant", "identity-conflict"):
                self._quarantine(parent, email, status)
                return None
            if status != "ok":
                return None  # tried again next check
        left = (
            headroom.get(current),
            _binding_recovery_ts(
                usage.get(current), self._models, self.clock(),
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                scale=settings.threshold,
            ),
        )
        return self._perform(parent, email, "backup-return", left)

    def _with_backup_labels(self, views: tuple[AccountView, ...]) -> tuple[AccountView, ...]:
        """The views with each backup token's login, and each login's token,
        named for the auto log's words."""
        links = self._backup_links()
        if not links:
            return views
        from ai_quota_swap.backup_token import backups_by_parent

        covers = backups_by_parent(links)
        return tuple(
            replace(
                v,
                backup_for=self._label_of(links[v.number]) if v.number in links else "",
                covered_by=self._label_of(covers[v.number]) if v.number in covers else "",
            ) if v.number in links or v.number in covers else v
            for v in views
        )

    def _view_key_hold(self, num: str, entry: object) -> str | None:
        """Why the engine would not use the API key ``num`` this tick, for
        the auto log's row (no side effects): ``key-no-limit``, a limit its
        figures reach (``budget``, ``credit-spent``, ``credit-expired``), a
        latched one (``latched-budget``), or ``spend-unknown``. A tick that
        scans the ledger before it decides (not a dry run) judges the figure
        after the scan, so a stale ledger figure is not called unknown here."""
        from ai_quota_swap import api_spend

        reading = getattr(entry, "api_spend", None)
        if not api_spend.has_limit(reading, self._account_record(num)):
            return "key-no-limit"
        reason = api_spend.limit_reason(reading, latched=False)
        if reason is not None:
            return reason
        latched = api_spend.latch_of(reading)
        if latched is None:
            latched = next(iter(self._holding_latches(num, reading)), None)
        if latched is not None:
            return f"latched-{latched}"
        left = self._key_left(self._tick_state)
        if left is not None and left[0] != str(num):
            return "key-left"  # another key was left at its limit (A10)
        if self._ledger_unsure_for(num, {num: entry}):
            return "spend-unknown"  # the last scan could not cover the period (EM3)
        scans = (
            not self.dry_run and self._scans_ledger()
            and self._spend_source(num, {num: entry}) != api_spend.SOURCE_ADMIN
            and not api_spend.machine_only(reading)  # a scan never makes it fresh
        )
        if not scans and api_spend.engine_limit_reason(
            reading, now=self.clock(), limited=True
        ) == api_spend.SPEND_UNKNOWN:
            return "spend-unknown"
        return None

    def _warn_budgets(self, state: dict, entries: Mapping[str, object]) -> None:
        """One ``budget-warning`` per API-key account per UTC month, once its
        spend reaches ``BUDGET_WARN_FRACTION`` of its budget. Remembered in
        the state file (``budgetWarnings``: account number -> month) so a
        cron ``--once`` tick does not repeat it; dry-run writes nothing and
        remembers in memory only."""
        from ai_quota_swap.api_spend import BUDGET_WARN_FRACTION

        stored = state.get("budgetWarnings")
        stored = stored if isinstance(stored, dict) else {}
        due: list[tuple[str, float, float, str, str | None]] = []
        for num, entry in entries.items():
            budget = _api_budget(entry)
            if budget is None:
                continue
            used, limit, month, source = budget
            if not month or used < BUDGET_WARN_FRACTION * limit:
                continue
            if stored.get(num) == month or (num, month) in self._budget_warned:
                continue
            due.append((num, used, limit, month, source))
        if not due:
            return
        for num, used, limit, month, source in due:
            self._budget_warned.add((num, month))
            self._emit(
                BudgetWarningEvent(
                    account=_ref(num, self.switcher.account_email(num)),
                    used=used, limit=limit, month=month, source=source,
                )
            )
        if self.dry_run:
            return

        def remember(s: dict) -> None:
            warned = s.get("budgetWarnings")
            if not isinstance(warned, dict):
                warned = s["budgetWarnings"] = {}
            for num, _used, _limit, month, _source in due:
                warned[num] = month

        try:
            self._mutate_state(remember)
        except Exception as e:  # a warning must never cost the tick
            _logger.debug("Could not record a budget warning: %s", e)

    def _check_model_names(
        self, quarantined: set[str], usage: dict[str, dict | str | None]
    ) -> None:
        """One-shot ``autoswitch.model`` typo guard.

        A configured name that no account reports means the filter looks
        active while gating nothing. That's only provable once every
        relevant oauth account has readable usage this tick — adaptive
        polling legitimately leaves gaps before that — and never worth a
        forced refresh of its own.
        """
        wanted = {m.lower(): m for m in self._models if m.lower() != "all"}
        if not wanted:
            self._model_check_done = True  # bare "all" needs no name match
            return
        relevant = [
            n
            for n in self.switcher.switchable_account_numbers()
            if n not in quarantined
            and self.switcher.account_kind_for(n) != "api_key"
        ]
        values = [usage.get(n) for n in relevant]
        readable = [v for v in values if isinstance(v, dict)]
        if not readable or len(readable) != len(values):
            return  # not every account observed yet — re-check next tick
        seen = {
            s["name"].lower()
            for v in readable
            for s in (v.get("scoped") or [])
            if isinstance(s, dict) and isinstance(s.get("name"), str)
        }
        self._model_check_done = True
        missing = [name for low, name in wanted.items() if low not in seen]
        if missing:
            self._emit(
                ConfigWarningEvent(
                    message=(
                        f"autoswitch.model: {', '.join(missing)} matches no "
                        "account's usage windows — only the 5h/7d limits are "
                        "being watched for it (typo?)"
                    )
                )
            )

    def _earliest_recovery(
        self, usage: dict[str, dict | str | None]
    ) -> datetime | None:
        """Earliest moment any account becomes usable again (UTC), or None
        when that moment can't be proven.

        Per account that's the *latest* reset among its ≥100% relevant
        windows — an account blocked on both 5h and a scoped weekly limit
        isn't usable when the 5h rolls over — then the minimum across
        accounts, the active one included (its recovery also ends the
        blocked state). A blocked account whose exhausted windows carry no
        reset time at all could recover at any moment, so it makes the whole
        answer unprovable: return None and let the bounded blocked-cadence
        fallback re-check, rather than sleeping toward another account's
        later known reset."""
        earliest: float | None = None
        now = self.clock()
        for value in usage.values():
            if not isinstance(value, dict):
                continue
            blocked = [
                resets_at
                for _, pct, resets_at in oauth.relevant_windows(value, self._models)
                if pct >= 100.0
            ]
            if not blocked:
                continue  # not exhausted — doesn't gate the blocked state
            usable_at = _limiting_reset_ts(value, self._models)
            if usable_at is None or usable_at <= now:
                return None  # blocked with unprovable recovery — don't oversleep
            if earliest is None or usable_at < earliest:
                earliest = usable_at
        if earliest is None:
            return None
        return datetime.fromtimestamp(earliest, tz=timezone.utc)

    # -- API keys: the spend brake ---------------------------------------------
    #
    # docs/api-accounts.md: the engine holds an API key to its budget or
    # credit. It enters a key only when the key has one (a key with neither
    # is the user's to use by hand), with a spend figure no older than
    # api_spend.SPEND_FRESH_S; without one the key counts as at its limit
    # (spend-unknown). It scans the ledger itself before entering a key and
    # every SPEND_SCAN_INTERVAL_S while a key with a limit is active, so the
    # figure stays fresh when no menu bar or dashboard runs.

    def _account_record(self, num: str) -> dict | None:
        """The account record of ``num`` as this tick read it."""
        records = self._tick_records
        record = records.get(str(num)) if isinstance(records, dict) else None
        return record if isinstance(record, dict) else None

    def _read_account_records(self) -> dict:
        reader = getattr(self.switcher, "_get_sequence_data", None)
        if not callable(reader):
            return {}
        try:
            data = reader() or {}
        except Exception:
            return {}
        accounts = data.get("accounts") if isinstance(data, dict) else None
        return accounts if isinstance(accounts, dict) else {}

    def _key_limited(self, num: str, entries: Mapping[str, object]) -> bool:
        """Whether the API key ``num`` has a budget or a credit."""
        from ai_quota_swap import api_spend

        reading = getattr(entries.get(num), "api_spend", None)
        return api_spend.has_limit(reading, self._account_record(num))

    def _ledger_unsure_for(self, num: str, entries: Mapping[str, object]) -> bool:
        """Whether the key ``num``'s figure is the ledger's and the last scan
        could not cover the period (this tick's, or the stored record's for
        a tick that does not scan, a dry run included): no figure (EM3)."""
        from ai_quota_swap import api_spend

        if self._spend_source(num, entries) == api_spend.SOURCE_ADMIN:
            return False
        return num in self._ledger_unsure or self._scan_failure is not None

    def _scan_failure_of(
        self, num: str, reason: str | None, entries: Mapping[str, object],
    ) -> dict | None:
        """The failed scan behind ``num``'s ``spend-unknown``, for its words;
        None for any other reason, or one the scan does not explain."""
        from ai_quota_swap import api_spend

        if reason != api_spend.SPEND_UNKNOWN or not self._ledger_unsure_for(num, entries):
            return None
        return self._scan_failure or {"ok": False}

    def _key_brake(self, num: str, entries: Mapping[str, object]) -> str | None:
        """Why the engine treats the API key ``num`` as at its limit, or None:
        its budget or credit reached (now, or earlier and still latched), or
        ``spend-unknown`` (a budget or credit with no fresh figure)."""
        from ai_quota_swap import api_spend

        reading = getattr(entries.get(num), "api_spend", None)
        reason = api_spend.limit_reason(reading, latched=False)
        for reached in api_spend.reached_latches(reading):
            self._remember_latch(num, reached, reading)
        if reason is None:
            reason = self._latched_reason(num, reading)
        if reason is not None:
            return reason
        limited = self._key_limited(num, entries)
        if limited and self._ledger_unsure_for(num, entries):
            # This tick's scan could not cover the period the limit is
            # measured over: the ledger's figure may miss usage (EM3).
            return api_spend.SPEND_UNKNOWN
        return api_spend.engine_limit_reason(reading, now=self.clock(), limited=limited)

    # A limit that was reached stays reached: a later reading under it whose
    # source got worse (the Admin API's figure replaced by the ledger's lower
    # estimate, a rescan that attributes less) does not let the key back in.
    # ``limitLatch`` in the state file: account number -> one latch per kind
    # (``budget``: the month and amount; ``credit``: the credit's identity),
    # decision EM8. The budget latch lapses when the month rolls over or the
    # budget changes, the credit latch when another credit is recorded;
    # ``qswap budget`` clears the budget latch and ``qswap credit`` the
    # credit latch. The key stays out while either holds.

    def _latch_identity(self, num: str, reason: str, reading: object) -> dict | None:
        from ai_quota_swap import api_spend

        return api_spend.latch_identity(
            reason, reading, self._account_record(num), self.clock()
        )

    def _read_latches(self, state: dict) -> dict:
        """``{account: {kind: latch}}`` from the state file (either shape),
        with a dry run's own on top."""
        from ai_quota_swap.api_spend import latch_entries

        stored = state.get("limitLatch")
        out = {
            str(num): latch_entries(entry)
            for num, entry in (stored.items() if isinstance(stored, dict) else ())
        }
        for num, kinds in self._dry_latches.items():
            out[num] = {**out.get(num, {}), **kinds}
        return {num: kinds for num, kinds in out.items() if kinds}

    def _holding_latches(self, num: str, reading: object) -> list[str]:
        """The latched limits of ``num`` that still apply to ``reading``
        (credit first), with no side effects. With no reading to judge them
        by, every latch stands."""
        kinds = self._latches.get(num) or {}
        return [
            latch["reason"] for latch in kinds.values()
            if not isinstance(reading, dict)
            or self._latch_identity(num, latch["reason"], reading) == latch
        ]

    def _note_reached_limits(self, entries: Mapping[str, object]) -> None:
        """Latch every API key this tick's readings show at its budget or
        credit, candidates included (the census drops those unasked)."""
        from ai_quota_swap import api_spend

        for num, entry in entries.items():
            reading = getattr(entry, "api_spend", None)
            for reason in api_spend.reached_latches(reading):
                self._remember_latch(str(num), reason, reading)

    def _remember_latch(self, num: str, reason: str, reading: object) -> None:
        from ai_quota_swap.api_spend import LATCH_KINDS, latch_entries

        kind = LATCH_KINDS.get(reason)
        ident = self._latch_identity(num, reason, reading)
        if kind is None or ident is None or (self._latches.get(num) or {}).get(kind) == ident:
            return
        self._latches.setdefault(num, {})[kind] = ident
        if self.dry_run:
            self._dry_latches.setdefault(num, {})[kind] = ident
            return

        def store(state: dict) -> None:
            latches = state.get("limitLatch")
            if not isinstance(latches, dict):
                latches = state["limitLatch"] = {}
            kinds = latch_entries(latches.get(num))
            kinds[kind] = ident
            latches[num] = kinds

        try:
            self._mutate_state(store)
        except Exception as e:  # held in memory for this engine all the same
            _logger.warning("Could not record that account %s reached its limit: %r", num, e)

    def _latched_reason(self, num: str, reading: object) -> str | None:
        """The first latched limit of ``num`` that still applies (credit
        first); a latch that no longer applies (another month, another
        budget, another credit) is dropped, that kind only."""
        kinds = self._latches.get(num) or {}
        holding = self._holding_latches(num, reading)
        for kind, latch in list(kinds.items()):
            if latch["reason"] in holding:
                continue
            kinds.pop(kind, None)
            (self._dry_latches.get(num) or {}).pop(kind, None)
            if not self.dry_run:
                try:
                    clear_limit_latch(
                        Path(self.switcher.backup_dir), num, kind=kind,
                        state_path=self.state_path,
                    )
                except Exception as e:
                    _logger.debug("Could not clear a lapsed limit latch: %r", e)
        return holding[0] if holding else None

    # -- no key while a subscription could take the sessions (decision EM9) ----
    #
    # The engine never enters an API key while a subscription in the rotation
    # passes the return rule's room test: readable, at least RETURN_ROOM_PCT
    # points of room in every watched window, not needing re-login (set
    # aside) and not disabled (out of the rotation). That subscription is the
    # target instead, over its own switch line too. While another
    # subscription's usage cannot be read this check, key entry waits at most
    # one cooldown from the first check that wanted the key, then goes ahead.

    def _session_takers(
        self, candidates: Sequence[str], headroom: Mapping[str, float | None],
        login_left: Mapping[str, float] | None = None,
    ) -> list[str]:
        """The subscriptions among ``candidates`` that could take the
        sessions instead of a key, the most room first (rotation order breaks
        ties), a login about to end last."""
        room = {
            n: h for n in candidates
            if (h := headroom.get(n)) is not None and h >= RETURN_ROOM_PCT
        }
        return sorted(room, key=lambda n: (_login_ending(login_left, n), -room[n]))

    def _unreadable_hold(
        self, candidates: Sequence[str], usage: Mapping[str, object],
        headroom: Mapping[str, float | None], settings: AutoSwitchSettings,
        since: float,
    ) -> bool:
        """Whether key entry waits for a subscription whose usage cannot be
        read this check (``usage-unreadable-hold``, said once per episode by
        the notifier). At most one cooldown from ``since``, the first check
        that wanted the key; afterwards the key goes ahead."""
        unreadable = [
            n for n in candidates
            if headroom.get(n) is None and usage.get(n) in _UNREADABLE_NOW
        ]
        now = self.clock()
        left = settings.cooldown_seconds - (now - since)
        if not unreadable or left <= 0:
            return False
        self._emit(NoSwitchEvent(
            reason="usage-unreadable-hold",
            detail=(
                f"account {unreadable[0]}'s usage could not be read this check; an API "
                "key waits for it"
            ),
            account=unreadable[0],
            wait_s=left,
        ))
        return True

    # -- one key's brake is not the way to another key (A10) --------------------
    #
    # Leaving an API key at its limit for a subscription that is itself full
    # (the account underneath), the next check would want a key again. The
    # engine then enters no other key until a check reads a subscription in
    # the rotation with room: the record (``keyLeft``) is cleared there. The
    # key it left may come back once its own figure allows it (a fresh spend
    # figure after spend-unknown); a budget or a credit reached stays latched.

    def _key_left(self, state: dict) -> tuple[str, str | None] | None:
        """``(account, reason)`` of the key last left at its limit while no
        subscription has had room since (``keyLeft``), or None."""
        left = state.get(KEY_LEFT)
        if not isinstance(left, dict) or left.get("account") is None:
            return None
        reason = left.get("reason")
        return str(left["account"]), (str(reason) if reason else None)

    def _emit_key_left(
        self, left: tuple[str, str | None], candidates: Sequence[str],
    ) -> None:
        """The hold after a key's brake (``key-left``), said once per episode
        by the notifier, with another key the user may move to by hand."""
        number, reason = left
        self._emit(NoSwitchEvent(
            reason="key-left",
            detail=(
                f"account {number} was left at its limit ({reason}); no other API key "
                "until a subscription has room"
            ),
            account=number,
            limit_reason=reason,
            way_off=next((n for n in candidates if n != number), None),
        ))

    def _end_key_brake(
        self, state: dict, usage: Mapping[str, object],
        headroom: Mapping[str, float | None], quarantined: set[str],
    ) -> None:
        """A check that reads a subscription in the rotation with room ends
        the hold after a key's brake (``keyLeft``). Never in a dry run."""
        if self.dry_run or KEY_LEFT not in state:
            return
        roomy = any(
            (room := headroom.get(n)) is not None and room > 0
            for n in self.switcher.switchable_account_numbers()
            if n not in quarantined and self.switcher.account_kind_for(n) != "api_key"
        )
        if not roomy:
            return
        state.pop(KEY_LEFT, None)

        def drop(s: dict) -> None:
            s.pop(KEY_LEFT, None)

        try:
            self._mutate_state(drop)
        except Exception as e:
            _logger.debug("Could not clear the record of a key left at its limit: %r", e)

    # -- two engines that disagree about API keys (issue #15) -------------------
    #
    # A command-line flag pins autoswitch.includeApiKeyAccounts for its engine,
    # so two engines on one data directory can disagree: one enters a key, the
    # other leaves it (keys-off), and round again. The leave is recorded
    # (``keysOffLeft``) with the engine that made it, which marks it seen while
    # it runs with keys off. An engine that may use keys and finds such a
    # record from another engine still running enters no key, and says why
    # once. A single engine is never held by its own record, and the leave
    # itself never waits.

    def _engine_identity(self) -> dict:
        """What tells this engine from another: its heartbeat's ``pid``,
        ``startedAt`` and ``host``."""
        import os

        return {"pid": os.getpid(), "startedAt": self._started_at, "host": self.host_label}

    @staticmethod
    def _keys_pinned(settings: AutoSwitchSettings) -> bool:
        """Whether ``settings`` hold autoswitch.includeApiKeyAccounts apart
        from the settings file: a flag set it, or there is no file to follow
        (``_follow_settings_file``)."""
        return not settings.settings_root or "include_api_key_accounts" in settings.pinned

    def _keys_off_record(self, account: str) -> dict:
        """``keysOffLeft`` for the key ``account`` this engine just left
        because API keys are off for it."""
        now = self.clock()
        return {
            "account": account, "at": now, "seenAt": now,
            "engine": self._engine_identity(),
            "interval": self.settings.interval_seconds, "loop": self._looping,
            "pinned": self._keys_pinned(self.settings),
        }

    def _keep_keys_off_record(self, state: dict, settings: AutoSwitchSettings) -> None:
        """Keep ``keysOffLeft`` true to what this engine can tell, once per
        check: with keys off it marks the record seen (every KEYS_OFF_SEEN_S,
        taking it over from an engine before it, such as the last cron
        ``--once``); the engine named in it drops it once keys are on for it
        again; any engine drops one older than KEYS_OFF_HOLD_S. Never in a
        dry run, and never costs the tick."""
        record = state.get(KEYS_OFF_LEFT)
        if self.dry_run or not isinstance(record, dict):
            return
        now = self.clock()
        me = self._engine_identity()
        at, seen = _number(record.get("at")), _number(record.get("seenAt"))
        fresh: dict | None
        if at is None or not -KEYS_OFF_SKEW_S <= now - at <= KEYS_OFF_HOLD_S:
            fresh = None
        elif settings.include_api_key_accounts:
            if record.get("engine") != me:
                return
            fresh = None
        elif (
            record.get("engine") == me and seen is not None
            and 0 <= now - seen < KEYS_OFF_SEEN_S
            and record.get("pinned") == self._keys_pinned(settings)
        ):
            return
        else:
            fresh = {
                **record, "seenAt": now, "engine": me,
                "interval": settings.interval_seconds, "loop": self._looping,
                "pinned": self._keys_pinned(settings),
            }

        def store(s: dict) -> None:
            if s.get(KEYS_OFF_LEFT) != record:
                return  # another engine changed it since this check read it
            if fresh is None:
                s.pop(KEYS_OFF_LEFT, None)
            else:
                s[KEYS_OFF_LEFT] = fresh

        try:
            self._mutate_state(store)
        except Exception as e:
            _logger.debug("Could not keep the record of a key left with keys off: %r", e)

    def _keys_off_elsewhere(self, state: dict, settings: AutoSwitchSettings) -> dict | None:
        """``keysOffLeft`` when it holds this engine off API keys: made by
        another engine (``_engine_identity``), at most KEYS_OFF_HOLD_S ago,
        with a flag on either side (two engines that follow the settings file
        agree), and that engine still running with keys off: seen within the
        gap an engine that stopped leaves (the larger of ONCE_WATCH_S and two
        of its check intervals), and, for a loop, its process alive. None
        otherwise. Reads only."""
        record = state.get(KEYS_OFF_LEFT)
        if not isinstance(record, dict):
            return None
        engine = record.get("engine")
        me = self._engine_identity()
        if not isinstance(engine, dict) or engine == me:
            return None
        if not (record.get("pinned") or self._keys_pinned(settings)):
            return None
        now = self.clock()
        at, seen = _number(record.get("at")), _number(record.get("seenAt"))
        if at is None or seen is None or not -KEYS_OFF_SKEW_S <= now - at <= KEYS_OFF_HOLD_S:
            return None
        interval = _number(record.get("interval")) or 0.0
        if now - seen > max(ONCE_WATCH_S, 2 * interval):
            return None
        pid = engine.get("pid")
        if (
            record.get("loop") is True and isinstance(pid, int) and not isinstance(pid, bool)
            and pid != me["pid"]
        ):
            from ai_quota_swap.process_detection import is_pid_alive

            try:
                if not is_pid_alive(pid):
                    return None
            except Exception:
                pass  # cannot tell: it may still run
        return record

    def _warn_keys_off(self, record: dict) -> None:
        """Say once per record why this engine does not enter an API key:
        another engine left one because keys are off for it (a config
        warning, with both ways out)."""
        at = _number(record.get("at"))
        if at is None or at == self._keys_off_warned:
            return
        self._keys_off_warned = at
        engine = record.get("engine") if isinstance(record.get("engine"), dict) else {}
        host = engine.get("host") if isinstance(engine.get("host"), str) else "qswap auto"
        pid = engine.get("pid")
        who = f"{host}, pid {pid}" if isinstance(pid, int) and not isinstance(pid, bool) else host
        account = record.get("account")
        key = self._label_of(str(account)) if account is not None else "an API key"
        self._emit(ConfigWarningEvent(message=(
            f"another auto-switch engine ({who}) left {key} because API keys are off "
            "for it, so this one does not move to an API key while that one runs. "
            "Start both with the same --include-api-key-accounts flag, or set "
            "autoswitch.includeApiKeyAccounts in the settings file and drop the flags"
        )))

    def _reset_deferred_hold(self, settings: AutoSwitchSettings, since: float) -> bool:
        """Whether key entry waits for a usage reset the planner wanted this
        check and put off because its account could not be read again
        (``reset-pending``, with the account and the wait). At most one
        cooldown from ``since``, the first check that wanted the key, as
        the unreadable hold; afterwards the key goes ahead."""
        target = self._reset_deferred
        left = settings.cooldown_seconds - (self.clock() - since)
        if target is None or left <= 0:
            return False
        self._emit(NoSwitchEvent(
            reason="reset-pending",
            detail=(
                f"a usage reset on account {target} is planned and waits for a fresh "
                "reading; it comes before an API key"
            ),
            account=str(target),
            wait_s=left,
        ))
        return True

    def _key_wanted_since(self, state: dict, now: float) -> float:
        """When the checks that want a key began: ``keyWanted`` in the state
        file (``{"since", "at"}``: the first and the last such check; a dry
        run keeps it in memory). It carries on while the last one is no older
        than the larger of :data:`ONCE_WATCH_S` and two check intervals. A
        longer gap is another episode (an engine that stopped), unless the
        episode before it was a single check no older than
        :data:`KEY_WAIT_STALE_S`: checks that far apart (a cron ``--once``
        every 30 minutes) then go ahead on the second one, so the wait is
        never longer than one check after its cooldown."""
        stored = self._dry_key_wanted if self.dry_run else state.get("keyWanted")
        since = _number(stored.get("since")) if isinstance(stored, dict) else None
        last = _number(stored.get("at")) if isinstance(stored, dict) else None
        gap_ok = max(ONCE_WATCH_S, 2 * self.settings.interval_seconds)
        if (
            since is None or last is None or now < last or since > last
            or now - last > KEY_WAIT_STALE_S
        ):
            since = now
        elif now - last > gap_ok and since != last:
            since = now
        record = {"since": since, "at": now}
        if self.dry_run:
            self._dry_key_wanted = record
            return since
        state["keyWanted"] = record
        self._key_wait_recorded = True

        def store(s: dict) -> None:
            s["keyWanted"] = record

        try:
            self._mutate_state(store)
        except Exception as e:
            _logger.debug("Could not record that an API key is wanted: %r", e)
        return since

    def _end_key_wait(self) -> None:
        """A check that did not want a key ends the episode."""
        self._dry_key_wanted = None
        if self.dry_run or not self._key_wait_recorded:
            return
        self._key_wait_recorded = False

        def drop(s: dict) -> None:
            s.pop("keyWanted", None)

        try:
            self._mutate_state(drop)
        except Exception as e:
            _logger.debug("Could not clear that an API key was wanted: %r", e)

    def _enterable_keys(
        self, state: dict, entries: Mapping[str, object], candidates: Sequence[str],
        *, quiet: bool = False,
    ) -> tuple[list[str], Mapping[str, object]]:
        """The API keys the engine may enter now, in rotation order, with the
        entries read again after a ledger scan. A key needs a budget or a
        credit and a fresh figure under it. When none qualifies the first
        candidate's reason is said (once per episode, by the notifier; not
        when ``quiet``, whose caller says why) and the list is empty."""
        entries = self._keep_spend_fresh(
            state, dict(entries), set(candidates), every=SPEND_SCAN_MIN_GAP_S
        )
        from ai_quota_swap import api_spend

        ok: list[str] = []
        first: tuple[str, str, str | None] | None = None
        for num in candidates:
            brake = self._key_brake(num, entries)
            if not self._key_limited(num, entries):
                why = "key-no-limit"
            elif brake == api_spend.SPEND_UNKNOWN:
                why = "spend-unknown"
            elif brake in LATCHED_REASONS:
                # Reached earlier and latched while this figure reads under
                # it (the census, which reads the figure, kept it): say so,
                # with the command that clears it.
                why = "limit-latched"
            elif brake is not None:
                continue  # at its limit, as one the census already left out
            else:
                ok.append(num)
                continue
            if first is None:
                first = (num, why, brake)
        if not ok and first is not None and not quiet:
            num, why, brake = first
            detail = {
                "key-no-limit": f"account {num} has no budget or credit",
                "spend-unknown": f"account {num}'s spend has no figure from the last 20 minutes",
            }.get(why, f"account {num}'s {brake} was reached earlier and still counts")
            self._emit(NoSwitchEvent(
                reason=why, detail=detail, account=num,
                limit_reason=brake if why == "limit-latched" else None,
                dry_run=self.dry_run,
                scan_failure=self._scan_failure_of(num, brake, entries),
            ))
        return ok, entries

    def _dry_key_problem(self, num: str) -> str | None:
        """Why the slot ``num`` cannot give a key, in the words a real switch
        refuses it with, or None (decision EM6: a dry run asks, reading
        only). A slot whose key is in its previous copy is usable: a real
        switch puts it back first. Never raises."""
        reader = getattr(self.switcher, "_read_account_credentials_ex", None)
        if not callable(reader):
            return None
        try:
            from ai_quota_swap.key_helper import is_key

            email = self.switcher.account_email(num) or ""
            stored, unreadable = reader(num, email)
            if is_key(stored):
                return None
            if stored:
                previous = self.switcher._store._read_previous_backup(num, email)
                if is_key(previous):
                    return None
            who = self.switcher.label(num, long=False)
            if stored:
                return (
                    f"{who}'s saved credential is not an API key. Save the key again "
                    f"with: qswap add-token KEY --slot {num}"
                )
            if unreadable:
                return (
                    f"{who}'s saved key is in the macOS Keychain but it is unreadable "
                    "right now (locked or no GUI session). Unlock it and retry."
                )
            return f"{who} has no saved key. Save one with: qswap add-token KEY --slot {num}"
        except Exception:
            return None

    @staticmethod
    def _spend_source(num: str, entries: Mapping[str, object]) -> str | None:
        reading = getattr(entries.get(num), "api_spend", None)
        return reading.get("source") if isinstance(reading, dict) else None

    def _scans_ledger(self) -> bool:
        """Only Claude Code's API keys are counted from the local ledger."""
        return self._provider_id() == "claude" and hasattr(self.switcher, "backup_dir")

    def _scan_start(self, nums: Collection[str], now: float) -> float:
        """Where the ledger scan for the keys ``nums`` starts: the earlier of
        the start of the UTC month (as a budget is measured) and the start
        of a credit recorded before it (decision EM3)."""
        from ai_quota_swap import admin_api, api_spend

        start = admin_api.utc_month_bounds(now)[0].timestamp()
        for num in nums:
            credit = api_spend.credit_from_record(self._account_record(num))
            if credit is not None and credit["since"] < start:
                start = float(credit["since"])
        return start

    def _keep_spend_fresh(
        self,
        state: dict,
        entries: dict,
        nums: Collection[str],
        *,
        every: float,
    ) -> dict:
        """Scan the ledger over the whole period the limits of the API keys
        ``nums`` are measured over (:meth:`_scan_start`), at most once per
        ``every`` seconds across engines and processes, then read those keys
        again. Returns ``entries`` with theirs replaced. ``spendScan`` in the
        state file says when the last scan ran, from when, and whether it
        covered that period; a scan that raised, or that found session files
        it could not read (they may hold usage of the period), covers
        nothing, and until a scan does the keys' ledger figures count as no
        figure (``spend-unknown``, decision EM3). The scan is incremental, so
        the wide window costs once. Never raises; a dry run never scans (the
        scan writes the ledger)."""
        if self.dry_run or not nums or not self._scans_ledger():
            return entries
        now = self.clock()
        start = self._scan_start(nums, now)
        last = state.get("spendScan")
        if isinstance(last, dict) and _number(last.get("at")) is not None and (
            0 <= now - last["at"] < every
            and _number(last.get("from")) is not None and last["from"] <= start
        ):
            if not last.get("ok"):
                self._ledger_unsure.update(nums)
                self._scan_failure = self._scan_failure or last
            return entries
        from ai_quota_swap.ledger import usage as ledger_usage

        ok = False
        record: dict = {"at": now, "from": start, "ok": False}
        try:
            stats = ledger_usage.scan_recent(
                Path(self.switcher.backup_dir),
                registry=self.switcher._get_sequence_data(),
                start=start,
            )
            unreadable = getattr(stats, "missing", 0)
            ok = not (isinstance(unreadable, int) and unreadable > 0)
            if not ok:
                _logger.warning(
                    "The usage ledger scan could not read %s session files; API-key "
                    "spend counts as unknown", unreadable,
                )
                record["unreadable"] = unreadable
                dirs = getattr(stats, "missing_dirs", 0)
                if isinstance(dirs, int) and dirs > 0:
                    record["dirs"] = dirs  # of them, directories it could not list (#18)
                paths = getattr(stats, "missing_paths", None)
                if isinstance(paths, (list, tuple)):
                    record["paths"] = [str(p) for p in paths[:3]]
        except Exception as e:  # no figure until a scan covers the period
            _logger.warning("Could not scan the usage ledger for API-key spend: %r", e)
            record["error"] = type(e).__name__
        record["ok"] = ok
        if ok:
            self._scan_failure = None
            self._ledger_unsure.difference_update(nums)
        else:
            self._ledger_unsure.update(nums)
            self._scan_failure = record
        state["spendScan"] = record

        def remember(s: dict) -> None:
            s["spendScan"] = record
            s.pop("spendScanAt", None)  # the round-2 record, which knew no period

        try:
            self._mutate_state(remember)
        except Exception as e:
            _logger.debug("Could not record the ledger scan: %r", e)
        from ai_quota_swap import api_spend

        try:
            # A key linked to an organization is held to Anthropic's figure
            # only (EM2): ask for it again here, whatever the cache time of
            # the other readers, so a healthy Admin API never ages into
            # spend-unknown.
            with api_spend.admin_max_age(ADMIN_REFRESH_S):
                fresh = self.switcher.usage_entries_by_account(fetch=set(nums))
        except Exception as e:
            _logger.debug("Could not re-read API-key spend after a scan: %r", e)
            self._refresh_key_views(entries)
            return entries
        entries = {**entries, **{n: fresh[n] for n in nums if n in fresh}}
        self._refresh_key_views(entries)
        return entries

    def _refresh_key_views(self, entries: Mapping[str, object]) -> None:
        """The API-key rows of this tick's text, judged again after a scan
        (A4: a row agrees with what the engine then does). Never raises."""
        context = self._context
        if context is None or not context.accounts:
            return
        try:
            self._context = replace(context, accounts=tuple(
                replace(v, key_hold=self._view_key_hold(v.number, entries.get(v.number)))
                if v.state == "api-key" and v.used else v
                for v in context.accounts
            ))
        except Exception as e:  # labels only
            _logger.debug("could not describe the API keys again: %r", e)

    # -- the key line and the one reconcile (decision B5) ----------------------
    #
    # Every tick reads what switch, list, status and doctor read
    # (key_activation.KeyFindings): while the user settings cannot be parsed
    # and qswap's record names a key, nobody can tell which account sessions
    # use or what a switch would do to the line, so the engine holds and says
    # what every surface says. Otherwise it runs the repair every switch runs
    # first (a run profile linked under the line gets its copy, a record whose
    # line is gone becomes a tombstone, ...), never in a dry run.

    def _key_line_unreadable_hold(self, settings: AutoSwitchSettings) -> TickOutcome | None:
        reader = getattr(self.switcher, "key_line_unreadable", None)
        if not callable(reader):
            return None
        try:
            lines = reader()
        except Exception:
            return None
        if not lines:
            return None
        self._emit(PollEvent(
            active=None, headroom={}, threshold=settings.threshold,
            weekly_threshold=settings.weekly_threshold,
        ))
        self._emit(NoSwitchEvent(reason="settings-unreadable", detail=" ".join(lines)))
        return TickOutcome.BLOCKED

    def _reconcile_key_line(self) -> None:
        repair = getattr(self.switcher, "reconcile_key_helper", None)
        if self.dry_run or not callable(repair) or not self._line_is_this_data_dirs():
            return
        try:
            done = repair()
        except Exception as e:  # it never raises; a tick never breaks on it
            _logger.warning("Could not repair the key line: %r", e)
            return
        for what in done:
            _logger.info("Key line repaired: %s", what)

    def _line_is_this_data_dirs(self) -> bool:
        """Whether qswap's line (if any) is for this engine's data directory:
        a line naming another one (``--data-dir``, Linux) belongs to another
        qswap, whose accounts these are not, so it is not judged here."""
        from ai_quota_swap import claude_settings

        try:
            state = self.switcher.key_helper_state()
            line = claude_settings.read_line(state.command) if state.ours else None
            if line is None or not line.data_dir:
                return True
            return Path(line.data_dir).resolve() == Path(self.switcher.backup_dir).resolve()
        except Exception:
            return False

    def _key_helper_ready(self) -> bool | None:
        """Whether the provider can move onto an API key through the key
        helper now: True, False (another helper is set, or the settings file
        cannot be parsed), or None for a provider without one (Codex, and
        hosts that do not offer it)."""
        reader = getattr(self.switcher, "key_helper_available", None)
        if not callable(reader):
            return None
        try:
            return bool(reader())
        except Exception:
            return False

    def _helper_key_mode(self, current: str | None) -> str | None:
        """``user`` or ``engine`` when ``current`` is an API key active
        through the helper line; None otherwise."""
        reader = getattr(self.switcher, "key_entered_by", None)
        helper = getattr(self.switcher, "helper_account", None)
        if not callable(reader) or not callable(helper) or current is None:
            return None
        try:
            if helper() != str(current):
                return None
            mode = reader()
        except Exception:
            return None
        return mode if mode in ("user", "engine") else None

    def _leave_key_tick(
        self,
        current: str,
        key_mode: str,
        entries: Mapping[str, object],
        usage: Mapping[str, dict | str | None],
        headroom: Mapping[str, float | None],
        thresholds: Mapping[str, float],
        settings: AutoSwitchSettings,
        quarantined: set[str],
        policies,
        *,
        state: dict | None = None,
    ) -> TickOutcome:
        """One tick while an API key is active through the helper line.

        At its budget, with its credit spent or expired, or with no fresh
        spend figure for either (``spend-unknown``), the key is left at once
        for the subscription with the most room, else for the account
        underneath (said once, by the switch). A key the engine entered that
        has neither a budget nor a credit is left the same way: the engine
        would not have entered it. Otherwise a key the user entered is kept,
        and one the engine entered is left as soon as a subscription has
        room: below its switch lines, with readable usage.
        """
        from ai_quota_swap import api_spend

        reason = self._key_brake(current, entries)
        if reason is None and key_mode == "engine" and not self._key_limited(current, entries):
            reason = api_spend.NO_LIMIT
        if reason is None and key_mode == "engine" and not settings.include_api_key_accounts:
            # API keys turned off since the engine entered this one: it would
            # not enter it now, so it does not keep sessions on it (EM11).
            reason = KEYS_OFF
        if reason is None and key_mode == "user":
            self._emit(NoSwitchEvent(
                reason="active-api-key",
                detail=(
                    "you chose this API key; auto-switch leaves it at its budget, "
                    "when its credit is spent or expires, or when its spend cannot be "
                    "measured for 20 minutes"
                ),
            ))
            return TickOutcome.NO_ACTION
        source = self._spend_source(current, entries)
        scan_failure = self._scan_failure_of(current, reason, entries)
        self._tick_cause = {
            "binding": None, "over_budget": reason is not None, "policies": policies,
            "limit_reason": reason, "back_underneath": False, "limit_source": source,
            "scan_failure": scan_failure,
        }
        if self._unmanaged_login_underneath():
            # A live login qswap does not manage is under the key (a /login
            # not yet added): a login switch would overwrite it. At the
            # key's limit only the line comes out; otherwise the engine
            # stays, as it does on such a login without a key.
            if reason is not None:
                left_for_login = self._leave_key_for_unmanaged_login(current, reason)
                if left_for_login is not None:
                    return left_for_login
                return self._stuck_on_key(current, reason)
            self._emit(NoSwitchEvent(
                reason="unmanaged-active-account",
                detail=f"run '{self._add_command()}' to include it in rotation",
            ))
            return TickOutcome.NO_ACTION
        switchable = self.switcher.switchable_account_numbers()
        picked = rotation_candidates(
            switchable, current, set_aside=quarantined,
            kind_of=self.switcher.account_kind_for,
            include_api_key_accounts=False, entries=entries,
        )
        # At the limit any subscription with room will do; the way back
        # needs RETURN_ROOM_PCT of it in every window.
        floor = 0.0 if reason is not None else RETURN_ROOM_PCT
        roomy = []
        for num in picked.oauth:
            room = headroom.get(num)
            if room is None or room <= 0 or room < floor:
                continue
            binding = self._binding(usage.get(num), settings, thresholds[num])
            if binding is not None and binding.over:
                continue
            roomy.append((room, num))
        # A login about to end last (autoswitch.watchLoginExpiry).
        login_left = self._login_left(entries, settings)
        roomy.sort(key=lambda r: (
            _login_ending(login_left, r[1]), -r[0], int(r[1]) if r[1].isdigit() else 0,
        ))
        ordered = [num for _room, num in roomy]
        if ordered and reason is None:
            # A minimum stay: not back before the cooldown has run since the
            # engine entered the key (its last switch).
            state = self._read_state() if state is None else state
            if self._in_cooldown(state):
                self._emit(NoSwitchEvent(reason="cooldown", wait_s=self._cooldown_left(state)))
                return TickOutcome.NO_ACTION
        underneath_of = getattr(self.switcher, "underneath_account_number", None)
        under = underneath_of() if callable(underneath_of) else None
        if not ordered and reason is None:
            self._emit(NoSwitchEvent(
                reason="no-subscription-room",
                detail="staying on the API key until a subscription has room",
            ))
            return TickOutcome.NO_ACTION
        trigger = "at-limit" if reason is not None else "key-return"
        left = (None, float("inf"))

        def cause(back: bool) -> dict:
            return {
                "binding": None,
                "over_budget": reason is not None,
                "policies": policies,
                "limit_reason": reason,
                "back_underneath": back,
                "limit_source": source,
                "scan_failure": scan_failure,
            }

        self._tick_cause = cause(False)
        for num in ordered:
            email = self.switcher.account_email(num)
            if self.dry_run or num == under:
                # The account underneath is the live login: leaving for it
                # only removes the line, and nothing copies a freshened
                # backup into the live login, so its refresh token is never
                # spent here. Claude Code refreshes it with its own.
                return self._perform(num, email, trigger, left)
            status = self._freshen_target(num, email)
            if status == "identity-conflict":
                self._quarantine(num, email, "identity-conflict")
                continue
            if status == "invalid_grant":
                self._quarantine(num, email, "invalid_grant")
                continue
            if status in ("transient", "skip-live-session") or status in _SYSTEMIC_STATUSES:
                continue
            # A switch that fails (a damaged config backup, say) is rolled
            # back with the line in: try the next account (decision A9).
            outcome = self._perform(num, email, trigger, left, skip_failed=True)
            if outcome is _SKIPPED:
                continue
            return outcome
        if reason is None:
            self._emit(NoSwitchEvent(reason="no-viable-target"))
            return TickOutcome.BLOCKED
        # At its limit the engine never stays on the key while a login is
        # underneath: no subscription has room, or none could be activated,
        # so back to the account underneath (the line only).
        if under is not None:
            self._tick_cause = cause(True)
            return self._perform(under, self.switcher.account_email(under), trigger, left)
        left_for_login = self._leave_key_for_unmanaged_login(current, reason)
        if left_for_login is not None:
            return left_for_login
        return self._stuck_on_key(current, reason)

    def _unmanaged_login_underneath(self) -> bool:
        """Whether the live login under the active key is one qswap does not
        manage (``login_account_number`` None while a login is live)."""
        login_of = getattr(self.switcher, "login_account_number", None)
        live = getattr(self.switcher, "has_live_login", None)
        if not callable(login_of) or not callable(live):
            return False
        try:
            return login_of() is None and bool(live())
        except Exception:
            return False

    def _stuck_on_key(self, current: str, reason: str) -> TickOutcome:
        """At its limit with no login at all to go back to: removing the line
        would leave every session with nothing, so the engine stays, and
        says so once per episode (the notifier) with the way off."""
        way_off = next(
            (
                n for n in self.switcher.switchable_account_numbers()
                if self.switcher.account_kind_for(n) != "api_key"
            ),
            None,
        )
        self._emit(NoSwitchEvent(
            reason="stuck-on-key",
            detail=f"account {current} is at its limit ({reason}) with no login underneath",
            account=str(current),
            limit_reason=reason,
            way_off=way_off,
        ))
        return TickOutcome.BLOCKED

    def _leave_key_for_unmanaged_login(
        self, current: str, reason: str,
    ) -> TickOutcome | None:
        """Leave the key ``current`` at its limit for an unmanaged login
        underneath (``leave_key_for_unmanaged_login``); None when the provider
        has no such path or there is no such login."""
        leave = getattr(self.switcher, "leave_key_for_unmanaged_login", None)
        if not callable(leave):
            return None
        cause = {
            "binding": None, "over_budget": True, "priority_up": None,
            "limit_reason": reason, "back_underneath": True,
            "limit_source": self._tick_cause.get("limit_source"),
            "scan_failure": self._tick_cause.get("scan_failure"),
        }
        if self.dry_run:
            # Nothing is changed in a dry run: say what a real run would do
            # (the line out, sessions back on the login underneath).
            email_of = getattr(self.switcher, "live_login_email", None)
            email = email_of() if callable(email_of) else None
            if not email:
                return None
            self._emit(SwitchEvent(
                trigger="at-limit",
                from_ref=_ref(current, self.switcher.account_email(current) or ""),
                to_ref={"number": None, "email": email},
                dry_run=True, **cause,
            ))
            return TickOutcome.SWITCHED
        with self._state_lock():
            state = self._read_state()
            try:
                result = leave()
            except Exception as e:
                self._emit(NoSwitchEvent(reason="no-candidates", detail=str(e)))
                return TickOutcome.BLOCKED
            if not result:
                return None
            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = None
            state["lastSwitchFrom"] = current
            state["leftHeadroom"], state["leftRecoveryAt"] = None, None
            state["leftTrigger"] = "at-limit"
            if reason == KEYS_OFF:
                state[KEYS_OFF_LEFT] = self._keys_off_record(str(current))
            atomic_write_json(self.state_path, state)
        self._emit(SwitchEvent(
            trigger="at-limit", from_ref=result.get("from"), to_ref=result.get("to"),
            warnings=result.get("warnings", []), **cause,
        ))
        return TickOutcome.SWITCHED

    def _shared_session_count(self) -> int:
        """How many Claude Code sessions run on the provider's shared login:
        ``display.SESSIONS_UNKNOWN`` (truthy) when they could not be counted,
        because "could not tell" is never "nobody there"; 0 for a provider
        with no shared-login sessions (Codex)."""
        from ai_quota_swap import display

        reader = getattr(self.switcher, "shared_login_blocking", None)
        if not callable(reader):
            return 0
        try:
            return int(reader())
        except Exception:
            return display.SESSIONS_UNKNOWN

    def _unreadable_session_records(self) -> tuple[str, ...]:
        """The session records on the shared login that could not be read,
        for the hold's sentence; ``()`` when there are none or the provider
        has no such records. Never raises."""
        reader = getattr(self.switcher, "shared_login_unreadable", None)
        if not callable(reader):
            return ()
        try:
            return tuple(str(path) for path in reader())
        except Exception:
            return ()

    def _all_exhausted(self, usage: dict) -> TickOutcome:
        """Every candidate is at its limit: say so once, with the earliest
        reset, and sleep until it rather than poll at the normal cadence."""
        self._blocked_wait_long = True
        earliest = self._earliest_recovery(usage)
        if earliest is not None:
            self._sleep_until_ts = earliest.timestamp() + RESET_SLACK_S
        self._emit(
            AllExhaustedEvent(
                earliest_reset_at=(
                    earliest.isoformat().replace("+00:00", "Z")
                    if earliest
                    else None
                )
            )
        )
        return TickOutcome.BLOCKED

    def _dispatch_hook(self, event: AutoSwitchEvent) -> None:
        if self.dry_run:
            return
        if not isinstance(event, (SwitchEvent, AllExhaustedEvent, ResetEvent)):
            return
        root_str = self.settings.settings_root
        root = Path(root_str) if root_str else getattr(self.switcher, "data_root", None) or self.switcher.backup_dir
        try:
            hooks = load_hook_settings(root)
        except Exception:
            return
        from ai_quota_swap.hooks import (
            HOOK_ON_LIMIT,
            HOOK_ON_RESET,
            HOOK_ON_SWITCH,
            fire_hook_async,
        )

        provider = getattr(self.switcher, "provider_id", "claude")
        sync = bool(getattr(self, "_sync_hooks", False))
        if isinstance(event, SwitchEvent) and hooks.on_switch and not event.dry_run:
            fire_hook_async(
                hooks.on_switch,
                HOOK_ON_SWITCH,
                {
                    "provider": provider,
                    "trigger": event.trigger,
                    "from_account": (event.from_ref or {}).get("number"),
                    "to_account": (event.to_ref or {}).get("number"),
                },
                sync=sync,
            )
        elif isinstance(event, AllExhaustedEvent) and hooks.on_limit:
            fire_hook_async(
                hooks.on_limit,
                HOOK_ON_LIMIT,
                {
                    "provider": provider,
                    "earliest_reset_at": event.earliest_reset_at,
                },
                sync=sync,
            )
        elif isinstance(event, ResetEvent) and hooks.on_reset and not event.dry_run:
            fire_hook_async(
                hooks.on_reset,
                HOOK_ON_RESET,
                {
                    "provider": provider,
                    "account": (event.account or {}).get("number"),
                    "grant": (event.plan or {}).get("kind"),
                },
                sync=sync,
            )

    def _emit(self, event: AutoSwitchEvent) -> None:
        # Every event carries this tick's context for its human text (an
        # event that brought its own keeps it). Human-only: to_json() and
        # equality never see it.
        if self._context is not None and getattr(event, "context", True) is None:
            event = replace(event, context=self._context)
        self.on_event(event)
        self._dispatch_hook(event)

    # -- loop -------------------------------------------------------------------

    def stop(self) -> None:
        """Ask ``run_loop`` to exit; wakes it from any sleep. Safe to call
        before the loop starts — the stop is never cleared, so the loop
        exits immediately (engines are single-use). Lines an offline episode
        held back are written again from here on."""
        self._stop.set()
        self._wake.set()
        self._release_quiet()

    def wake(self) -> None:
        """Cut the current inter-tick sleep short and tick now."""
        self._wake.set()

    def apply_threshold(self, threshold: float) -> None:
        """Session override from the TUI: retarget the trigger and poll
        cadence mid-run. Threshold only — the model axes (and their derived
        state) are fixed at construction. The frozen-settings swap is atomic
        and each tick snapshots ``self.settings`` once, so no locking."""
        self.settings = replace(self.settings, threshold=threshold)
        # Recomputed, not passed through: a per-account override may still be
        # lower than the new session global, and cadence follows the minimum.
        self.switcher.set_poll_policy_inputs(
            self._min_effective_threshold(),
            self.settings.weekly_threshold,
            self._models,
        )

    def _next_delay(self, outcome: TickOutcome) -> float:
        interval = self.settings.interval_seconds
        if outcome is TickOutcome.BLOCKED:
            if self._sleep_until_ts is not None:
                delay = self._sleep_until_ts - self.clock()
                return min(max(delay, interval), MAX_SLEEP_S)
            if self._blocked_wait_long:
                # Truly exhausted with no reset time known / no candidates.
                return max(interval, NO_RESET_FALLBACK_S)
            # Blocked on something that can resolve any tick (hysteresis,
            # unreadable usage) — keep the normal cadence so the at-limit
            # escape isn't missed.
        elif outcome is TickOutcome.NO_ACTION and self._idle_hold_slow:
            # Idle-hold: the CLI is idle on an expired token — nothing changes
            # until the user comes back, so crawl. Worst case protection
            # resumes one slow tick after they do.
            return max(interval, NO_RESET_FALLBACK_S)
        # ±10% jitter so multiple machines don't synchronize their API hits.
        return self._respect_poll_plan(interval * (0.9 + 0.2 * random.random()))

    def _respect_poll_plan(self, delay: float) -> float:
        """Shorten a normal-cadence sleep to the store's own next-poll time.

        The planner tightens the active row to URGENT_INTERVAL_S while it
        burns toward the threshold, but the loop always slept
        ``interval_seconds`` — so the plan ran late. Measured mid-episode: the
        row was due 112s ago while the engine still had minutes of sleep left.

        Only ever shortens, never below the planner's floor: the 429 budget
        lives in the plan, and this makes the loop obey it rather than
        override it. Best-effort — the unshortened delay is always safe.
        """
        try:
            current = self.switcher.current_account_number()
            if current is None:
                return delay
            entry = self.switcher.usage_entries_by_account(fetch=set()).get(current)
            if entry is None or entry.next_poll_at is None:
                return delay
            due_in = entry.next_poll_at - self.clock()
            # Clamp the DEADLINE, not the result. max(min(delay, due_in), U)
            # raises a delay that was ALREADY below U: at the configurable
            # floor of 15s it turns a 13.5s jittered sleep into 60s, and at
            # the 60s default it flattens the entire lower jitter half.
            # Bounding due_in instead keeps "only ever shortens" true at every
            # configured interval, and still refuses to poll faster than the
            # planner's own floor when the row is overdue.
            return min(delay, max(due_in, poll_policy.URGENT_INTERVAL_S))
        except Exception:
            return delay

    def run_loop(self) -> int:
        """Tick forever (until :meth:`stop`); a failing tick never kills it."""
        while True:
            # Clear at the top, not after the wait: a wake() racing a wait
            # timeout is then never lost — the tick right after this clear
            # already sees whatever settings that wake announced.
            self._wake.clear()
            if self._stop.is_set():
                return 0
            self._looping = True
            try:
                outcome = self.tick()
            except Exception as e:  # pragma: no cover - tick() already guards
                self._emit(
                    ErrorEvent(message=f"{type(e).__name__}: {e}", transient=True)
                )
                outcome = TickOutcome.ERROR
            delay = self._next_delay(outcome)
            now = self.clock()
            write_heartbeat(
                self.switcher.backup_dir,
                mode="loop",
                dry_run=self.dry_run,
                last_tick_at=now,
                next_tick_at=now + delay,
                started_at=self._started_at,
                host=self.host_label,
            )
            if delay > self.settings.interval_seconds * 1.5:
                until = datetime.now(timezone.utc) + timedelta(seconds=delay)
                self._emit(
                    SleepEvent(
                        seconds=delay,
                        until=until.isoformat(timespec="seconds").replace(
                            "+00:00", "Z"
                        ),
                    )
                )
            self._wake.wait(delay)
