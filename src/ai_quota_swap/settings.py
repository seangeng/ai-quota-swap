"""Tool settings persisted at ``<backup_root>/settings.json``.

One versioned JSON file for user-tunable ai-quota-swap preferences, written
atomically with the backup dir's 0600/0700 modes. v1 carries the
``autoswitch``, ``ui``, ``run``, ``updates``, ``usage``, ``resets`` and ``codex``
sections; other sections can be added additively.
Unknown keys (future fields, other tools' experiments) survive a round trip.

Reading is forgiving — a missing or corrupt file yields defaults with a logged
warning, never a crash — so a bad hand edit degrades to default behavior.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from ai_quota_swap.exceptions import ConfigError
from ai_quota_swap.fsutil import atomic_write_text, publish_target

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"
AUTOSWITCH_STRATEGIES = (
    "best", "weekly-first", "consume-first", "priority-consume-first",
)

_logger = logging.getLogger("ai-quota-swap")


@dataclass(frozen=True)
class AutoSwitchSettings:
    """Policy knobs for the auto-switch engine (``qswap auto``).

    ``threshold`` is the switch line for the 5-hour window and, while
    ``weekly_threshold`` is unset, for every window: each of an account's
    usage windows (5h, 7d, and any per-model window named by ``model``) is
    judged against its own line, and the engine looks for a better account
    once any of them is at or over it. 90 rather than 95 leaves margin for the
    macOS ~30s Keychain pickup tail and for heavy subagent turns burning past
    the mark before a swap lands. ``weekly_threshold`` gives the 7-day window
    and the per-model windows (they all reset weekly) their own line: the
    weekly window is the budget, so it is worth running closer to its ceiling
    than the 5-hour window, which recycles in hours. A proactive candidate
    must itself sit below each of its lines (never land somewhere that
    re-triggers next tick) and beat the active account by at least
    ``hysteresis_pct`` points of headroom measured against those lines, so two
    accounts hovering at the line never ping-pong while a strictly better
    account is always taken.
    """

    threshold: float = 90.0
    # Switch line for the 7-day window and every per-model scoped window.
    # None = ``threshold`` governs every window (the default, today's policy).
    weekly_threshold: float | None = None
    interval_seconds: float = 60.0
    cooldown_seconds: float = 300.0
    hysteresis_pct: float = 10.0
    strategy: str = "best"  # Opt-in alternatives are in AUTOSWITCH_STRATEGIES.
    include_api_key_accounts: bool = False
    unhealthy_ticks: int = 3
    # Each saved login's end date (``refreshTokenExpiresAt``) counts: an
    # account whose login ends within autoswitch.LOGIN_ENDING_S ranks behind
    # every other, and the active account is left LOGIN_LEAVE_S before its
    # login ends when another has room. Preferences only, never an exclusion.
    watch_login_expiry: bool = True
    # Comma-separated model display name(s) (e.g. "Fable" or "Fable,Opus"),
    # or "all" for every scoped window an account reports. Each named model's
    # per-model weekly limit is folded into the binding window, so the engine
    # switches off an account whose model quota is exhausted even while its
    # 5h/7d windows still have headroom. None = account-wide 5h/7d only
    # (default).
    model: str | None = None
    # Wait-vs-switch (M5): when the active account's binding window resets
    # within ``wait_minutes`` AND the best alternate has less than
    # ``wait_min_headroom_pct`` headroom, stay and wait for the reset instead
    # of jumping to a tight alternate. 0 disables the wait check (default).
    wait_minutes: float = 0.0
    wait_min_headroom_pct: float = 15.0
    # Where these settings were read from (``load_engine_settings``), so a
    # running engine follows the file for what it re-reads every check
    # (``autoswitch.includeApiKeyAccounts``, decision EM11), and the fields
    # a command-line flag set (``merged_with_cli``), which the file never
    # overrides. Neither is a setting: not compared, not saved.
    settings_root: str | None = dataclasses.field(default=None, compare=False, repr=False)
    pinned: frozenset = dataclasses.field(default=frozenset(), compare=False, repr=False)


@dataclass(frozen=True)
class UiSettings:
    """Appearance preferences (``ui`` section). ``theme`` selects the TUI/CLI
    color theme; ``auto`` follows terminal-background detection."""

    theme: str = "auto"


@dataclass(frozen=True)
class RunSettings:
    """Defaults for ``qswap run`` (``run`` section); its flags override them.

    ``share_history``: sessions of every account read and write the one chat
    history in ``~/.claude``, so the account only decides whose quota is
    used. Off gives each account a history of its own.
    """

    share_history: bool = True


@dataclass(frozen=True)
class UpdateSettings:
    """Update notification (``updates`` section). ``check`` turns the daily
    PyPI lookup behind the "newer version available" hint on or off;
    ``qswap upgrade`` works either way."""

    check: bool = True


@dataclass(frozen=True)
class UsageSettings:
    """Usage collection preferences (``usage`` section).

    ``header_probe``: the usage endpoint never answers a setup-token account
    (``qswap add-token``), so read its 5h/7d utilization from the rate-limit
    headers of a 1-output-token Haiku request instead. Each probe is a real,
    if tiny, request against that account's quota, sent at the normal poll
    cadence, so it is opt-in; off leaves such accounts at "usage unavailable".
    """

    header_probe: bool = False


RESET_AUTO_MODES = ("off", "active", "last-resort", "on-limit")
#: The ``resets.auto`` modes under which ``resets.beforeSwitch`` holds a switch.
RESET_BEFORE_SWITCH_MODES = ("active", "on-limit")


@dataclass(frozen=True)
class ResetSettings:
    """Usage resets (``resets`` section): banked refills of a usage window
    that Anthropic grants eligible plans (Claude Code's ``/limit-reset``).

    ``enabled``: read each account's reset grants along with its usage (the
    same request, with ``?cedar_ember=1`` and Claude Code's client agent), so
    ``qswap list``/``qswap reset`` show them and the engine can use them. Off
    sends the plain usage request.

    ``auto``: when the auto engine spends a reset by itself. ``last-resort``
    (default) only when the active account is at ``threshold`` on a window
    no account switch can relieve; ``on-limit`` whenever any rotation account
    reaches ``threshold`` on a window a grant clears; ``off`` never (``qswap
    reset`` still works); ``active`` whenever the account in use reaches
    ``threshold`` on a window its own grant clears, rather than switching
    away. Every auto mode also spends a grant about to
    expire (``expiry_days`` of runway per unused reset) once the window it
    clears reaches ``expiry_threshold``.

    ``min_hours_left``: skip a reset when the window it would refill resets
    on its own within this many hours anyway.

    ``weekly_for_model_limit``: resets are not interchangeable. A weekly (or
    full) reset clears all weekly usage, so by default automatic modes spend
    one only when an all-usage window (the all-models weekly or the 5-hour
    window) is the reason, never when only a per-model limit such as Fable's
    is reached. True lets them spend it on a per-model limit too.
    ``qswap reset N`` is never restricted by this.

    ``before_switch``: under ``active`` and ``on-limit``, while the active
    account is over its switch line on a window one of its own resets clears,
    and auto mode would spend that reset once the window reaches
    ``threshold`` (every guard applies), auto-switch stays and the reset is
    spent there, rather than moving at the line and keeping the reset. Off
    (the default), auto-switch moves at its line. It never changes what the
    planner spends. A reset usable only once a limit is reached holds the
    switch only with ``threshold`` 100, where auto mode spends it at the
    limit; an active account whose reading cannot be refreshed never does.
    Under ``off`` and ``last-resort`` it does nothing.
    """

    enabled: bool = True
    auto: str = "last-resort"
    threshold: float = 95.0
    min_hours_left: float = 24.0
    expiry_days: float = 7.0
    expiry_threshold: float = 50.0
    weekly_for_model_limit: bool = False
    before_switch: bool = False


@dataclass(frozen=True)
class CodexSettings:
    """Codex provider preferences (``codex`` section).

    ``restart_daemon``: after ``qswap codex switch`` changes the login, restart
    Codex's per-home background server (``codex app-server daemon restart``)
    when one is running, since new Codex sessions attach to it and it keeps
    the old login in memory. Restarting interrupts work in progress on it; off
    leaves it running and the switch reports that it still holds the old
    account.

    ``threshold``: the Codex engine's switch line (``qswap codex auto``) when
    ``--threshold`` is not given, in place of ``autoswitch.threshold``. A Codex
    switch restarts the background server and interrupts work, so by default
    the engine switches only once the active account is out. Every other
    ``autoswitch.*`` setting applies to both providers.
    """

    restart_daemon: bool = True
    threshold: float = 99.0


@dataclass(frozen=True)
class LoginSettings:
    """Saved logins (``login`` section).

    ``notify_days``: the menu bar posts a notification once a subscription
    login comes within this many days of the deadline its sign-in set
    (``refreshTokenExpiresAt``), and one more inside its last day, each
    naming ``qswap login N``. 0 turns both off.
    """

    notify_days: int = 3


@dataclass(frozen=True)
class HookSettings:
    """Lifecycle shell hooks for the auto-switch engine (``hooks`` section).

    Each hook is an optional shell command run asynchronously with ``QSWAP_*``
    environment variables (never tokens or credentials) when the matching event
    fires (skipped in ``--dry-run``).
    """

    on_switch: str | None = None
    on_limit: str | None = None
    on_reset: str | None = None


_SECTION_DEFAULT_SOURCES = {
    "autoswitch": AutoSwitchSettings,
    "ui": UiSettings,
    "run": RunSettings,
    "updates": UpdateSettings,
    "usage": UsageSettings,
    "resets": ResetSettings,
    "codex": CodexSettings,
    "login": LoginSettings,
    "hooks": HookSettings,
}


@dataclass(frozen=True)
class SettingSpec:
    """Metadata for one user-tunable settings.json key.

    Single source of truth for bounds/choices: both the lenient clamp on load
    (`_clamped`) and the strict validation in `qswap config set`
    (`parse_setting_value`) read from here, so the two can't drift.
    """

    section: str  # top-level JSON section ("autoswitch", "ui", "updates", "usage")
    json_key: str  # camelCase key inside the section
    field: str  # snake_case AutoSwitchSettings field
    kind: str  # "float" | "int" | "bool" | "choice"
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.json_key}"

    @property
    def default(self):
        return getattr(_SECTION_DEFAULT_SOURCES[self.section](), self.field)


# settings.json uses camelCase (matching the repo's other JSON artifacts);
# dataclass fields stay snake_case.
SETTING_SPECS: dict[str, SettingSpec] = {
    spec.dotted: spec
    for spec in (
        SettingSpec(
            "autoswitch", "threshold", "threshold", "float", 50.0, 99.9,
            help="Switch when the 5h window (or any window, if no weekly line) reaches this pct",
        ),
        SettingSpec(
            "autoswitch", "weeklyThreshold", "weekly_threshold", "float", 50.0, 99.9,
            help="Switch line for the 7d and per-model windows (unset: threshold)",
        ),
        SettingSpec(
            "autoswitch", "intervalSeconds", "interval_seconds", "float", 15.0, 3600.0,
            help="Poll interval for the qswap auto loop, in seconds",
        ),
        SettingSpec(
            "autoswitch", "cooldownSeconds", "cooldown_seconds", "float", 0.0, 86400.0,
            help="Minimum seconds between proactive switches",
        ),
        SettingSpec(
            "autoswitch", "hysteresisPct", "hysteresis_pct", "float", 0.0, 50.0,
            help="A target must beat the active account by this many pct of headroom",
        ),
        SettingSpec(
            "autoswitch", "strategy", "strategy", "choice",
            choices=AUTOSWITCH_STRATEGIES,
            help="How auto-switch picks the target account",
        ),
        SettingSpec(
            "autoswitch", "includeApiKeyAccounts", "include_api_key_accounts", "bool",
            help=(
                "Allow moving onto a managed API-key account (billed per token) "
                "when no subscription has room; left again once one has"
            ),
        ),
        SettingSpec(
            "autoswitch", "unhealthyTicks", "unhealthy_ticks", "int", 1, 100,
            help="Consecutive failed polls before an account is unhealthy",
        ),
        SettingSpec(
            "autoswitch", "watchLoginExpiry", "watch_login_expiry", "bool",
            help=(
                "Prefer accounts whose saved login is not about to end, and leave "
                "the active one 15 minutes before its login ends"
            ),
        ),
        SettingSpec(
            "autoswitch", "model", "model", "string",
            help="Also switch on these models' weekly limits (e.g. Fable, Fable,Opus, or all)",
        ),
        SettingSpec(
            "autoswitch", "waitMinutes", "wait_minutes", "float", 0.0, 120.0,
            help="Wait for the active reset when it is within this many minutes and the best alternate is tight (0: off)",
        ),
        SettingSpec(
            "autoswitch", "waitMinHeadroomPct", "wait_min_headroom_pct", "float", 0.0, 100.0,
            help="Best-alternate headroom threshold below which autoswitch.waitMinutes waits instead of switching",
        ),
        SettingSpec(
            "ui", "theme", "theme", "choice", choices=("dark", "light", "auto"),
            help="Color theme; auto follows the terminal background",
        ),
        SettingSpec(
            "run", "shareHistory", "share_history", "bool",
            help="qswap run shares one chat history across accounts",
        ),
        SettingSpec(
            "updates", "check", "check", "bool",
            help="Check once a day for a newer release and print a hint when there is one",
        ),
        SettingSpec(
            "usage", "headerProbe", "header_probe", "bool",
            help="Read setup-token usage from a 1-token Haiku request's rate-limit headers (opt-in: uses quota)",
        ),
        SettingSpec(
            "resets", "enabled", "enabled", "bool",
            help="Read each account's usage-reset grants with its usage (shown by list and reset)",
        ),
        SettingSpec(
            "resets", "auto", "auto", "choice", choices=RESET_AUTO_MODES,
            help="When auto-switch spends a reset: active, last-resort, on-limit, or off",
        ),
        SettingSpec(
            "resets", "threshold", "threshold", "float", 50.0, 100.0,
            help="Use a reset once a window it clears reaches this pct",
        ),
        SettingSpec(
            "resets", "minHoursLeft", "min_hours_left", "float", 0.0, 168.0,
            help="Skip a reset when that window refills on its own within this many hours",
        ),
        SettingSpec(
            "resets", "expiryDays", "expiry_days", "float", 0.0, 60.0,
            help="Days of runway per unused reset before its expiry (0: no expiry guard)",
        ),
        SettingSpec(
            "resets", "expiryThreshold", "expiry_threshold", "float", 0.0, 100.0,
            help="Inside that runway, use a reset once its window reaches this pct",
        ),
        SettingSpec(
            "resets", "weeklyForModelLimit", "weekly_for_model_limit", "bool",
            help="Let auto spend a weekly or full reset when only a per-model limit (e.g. Fable) is reached",
        ),
        SettingSpec(
            "resets", "beforeSwitch", "before_switch", "bool",
            help=(
                "Stay past the switch line to spend the active account's own reset "
                "at resets.threshold (auto active or on-limit)"
            ),
        ),
        SettingSpec(
            "codex", "restartDaemon", "restart_daemon", "bool",
            help="qswap codex switch restarts Codex's background server so new sessions use the new login",
        ),
        SettingSpec(
            "codex", "threshold", "threshold", "float", 50.0, 99.9,
            help="qswap codex auto's switch line (in place of autoswitch.threshold; a switch interrupts Codex)",
        ),
        SettingSpec(
            "login", "notifyDays", "notify_days", "int", 0, 30,
            help="The menu bar warns this many days before a login runs out, and again in its last day (0: never)",
        ),
        SettingSpec(
            "hooks", "onSwitch", "on_switch", "string",
            help="Shell command run after an automatic switch (QSWAP_PROVIDER, QSWAP_FROM_ACCOUNT, QSWAP_TO_ACCOUNT)",
        ),
        SettingSpec(
            "hooks", "onLimit", "on_limit", "string",
            help="Shell command run when all managed accounts are exhausted (QSWAP_PROVIDER, QSWAP_EARLIEST_RESET_AT)",
        ),
        SettingSpec(
            "hooks", "onReset", "on_reset", "string",
            help="Shell command run after auto-switch spends a usage reset (QSWAP_PROVIDER, QSWAP_ACCOUNT, QSWAP_GRANT)",
        ),
    )
}

_AUTOSWITCH_KEYS: dict[str, str] = {
    spec.field: spec.json_key
    for spec in SETTING_SPECS.values()
    if spec.section == "autoswitch"
}


def settings_path(backup_root: Path) -> Path:
    return backup_root / SETTINGS_FILENAME


def parse_model_names(value: str | None) -> tuple[str, ...]:
    """Split a comma-separated model list, trimmed and case-insensitively
    deduped (first spelling wins). Shared by the auto engine and the manual
    switch strategies so both read ``autoswitch.model`` identically."""
    if not value:
        return ()
    seen: dict[str, str] = {}
    for part in value.split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen[name.lower()] = name
    return tuple(seen.values())


def _clamped(settings: AutoSwitchSettings) -> AutoSwitchSettings:
    """Clamp values into the SETTING_SPECS ranges; bad types → the default."""

    def num(value, default: float | None, lo: float, hi: float) -> float | None:
        # json.loads accepts NaN/Infinity literals and min/max pass NaN
        # through unclamped, so a non-finite float is garbage too (a NaN line
        # would silently never be crossed). Floats only: an int is always
        # finite, and isfinite() would overflow on one too large for a float
        # — the clamp below handles that without ever converting it.
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            return default
        return float(min(max(value, lo), hi))

    kwargs = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "autoswitch":
            continue
        value = getattr(settings, spec.field)
        if spec.kind in ("float", "int"):
            clamped = num(value, spec.default, spec.lo, spec.hi)
            kwargs[spec.field] = int(clamped) if spec.kind == "int" else clamped
        elif spec.kind == "bool":
            if isinstance(value, str):
                # Never bool(str): bool("false") is True, so a hand-edited
                # quoted "false" would switch the flag on rather than off. A
                # quoted boolean is read by the same words `qswap config set`
                # accepts; anything else is a bad type and reverts to the
                # default like the other kinds do.
                parsed = _BOOL_WORDS.get(value.strip().lower())
                if parsed is None:
                    _logger.warning(
                        "settings.json: %s expects a boolean, got %r; using %r",
                        spec.dotted, value, spec.default,
                    )
                    parsed = spec.default
                kwargs[spec.field] = parsed
            else:
                kwargs[spec.field] = bool(value)
        elif spec.kind == "string":
            # A non-empty string keeps as-is; anything else reverts to default
            # (None) so a null/garbage settings.json value disables the filter.
            kwargs[spec.field] = value if isinstance(value, str) and value else spec.default
        else:  # choice
            if value not in spec.choices:
                _logger.warning(
                    "settings.json: unsupported %s %r; using %r",
                    spec.dotted, value, spec.default,
                )
                value = spec.default
            kwargs[spec.field] = value
    return dataclasses.replace(
        AutoSwitchSettings(**kwargs),
        settings_root=settings.settings_root, pinned=settings.pinned,
    )


def _read_raw(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        _logger.warning("Could not read %s (%s); using defaults", path, e)
        return {}
    if not isinstance(raw, dict):
        _logger.warning("%s is not a JSON object; using defaults", path)
        return {}
    return raw


def load_settings(backup_root: Path) -> AutoSwitchSettings:
    """Load the autoswitch section; missing/corrupt file or fields → defaults."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        return AutoSwitchSettings()
    kwargs = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        if json_key in section:
            kwargs[field] = section[json_key]
    try:
        settings = AutoSwitchSettings(**kwargs)
    except TypeError:
        settings = AutoSwitchSettings()
    return _clamped(settings)


def load_ui_settings(backup_root: Path) -> UiSettings:
    """Load the ui section; missing/corrupt file or unknown theme → default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("ui")
    default = UiSettings()
    if not isinstance(section, dict):
        return default
    theme = section.get("theme", default.theme)
    if theme not in SETTING_SPECS["ui.theme"].choices:
        _logger.warning(
            "settings.json: unsupported ui.theme %r; using %r",
            theme, default.theme,
        )
        return default
    return UiSettings(theme=theme)


def load_run_settings(backup_root: Path) -> RunSettings:
    """Load the run section; missing/corrupt file or non-bool value → default."""
    chosen = explicit_share_history(backup_root)
    return RunSettings() if chosen is None else RunSettings(share_history=chosen)


def explicit_share_history(backup_root: Path) -> bool | None:
    """``run.shareHistory`` as the user set it; None when they never did.

    ``load_run_settings`` answers "what applies"; this answers "who decided".
    The two differ where it matters: a default that cannot be honored (history
    sharing on Windows) is dropped silently while a setting someone wrote
    earns a warning, and only a user who never chose is told that sharing is
    the default. A value that is not a boolean counts as never set.
    """
    section = _read_raw(settings_path(backup_root)).get("run")
    value = section.get("shareHistory") if isinstance(section, dict) else None
    return value if isinstance(value, bool) else None


def load_update_settings(backup_root: Path) -> UpdateSettings:
    """Load the updates section; missing/corrupt file or non-boolean → default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("updates")
    default = UpdateSettings()
    if not isinstance(section, dict):
        return default
    check = section.get("check", default.check)
    if not isinstance(check, bool):
        _logger.warning(
            "settings.json: updates.check %r is not true or false; using %r",
            check, default.check,
        )
        return default
    return UpdateSettings(check=check)


def load_usage_settings(backup_root: Path) -> UsageSettings:
    """Load the usage section; missing/corrupt file or non-bool → default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("usage")
    default = UsageSettings()
    if not isinstance(section, dict):
        return default
    header_probe = section.get("headerProbe", default.header_probe)
    if not isinstance(header_probe, bool):
        _logger.warning(
            "settings.json: usage.headerProbe must be true or false, got %r; "
            "using %r", header_probe, default.header_probe,
        )
        return default
    return UsageSettings(header_probe=header_probe)


def load_reset_settings(backup_root: Path) -> ResetSettings:
    """Load the resets section; each bad field reverts to its default alone."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("resets")
    default = ResetSettings()
    if not isinstance(section, dict):
        return default
    kwargs = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "resets" or spec.json_key not in section:
            continue
        value = section[spec.json_key]
        if spec.kind == "bool":
            if isinstance(value, str):
                value = _BOOL_WORDS.get(value.strip().lower())
            if not isinstance(value, bool):
                _logger.warning(
                    "settings.json: %s expects a boolean, got %r; using %r",
                    spec.dotted, section[spec.json_key], spec.default,
                )
                continue
        elif spec.kind == "float":
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))
            ):
                _logger.warning(
                    "settings.json: %s expects a number, got %r; using %r",
                    spec.dotted, value, spec.default,
                )
                continue
            value = float(min(max(value, spec.lo), spec.hi))
        elif spec.kind == "choice" and value not in spec.choices:
            _logger.warning(
                "settings.json: unsupported %s %r; using %r",
                spec.dotted, value, spec.default,
            )
            continue
        kwargs[spec.field] = value
    return dataclasses.replace(default, **kwargs)


def load_codex_settings(backup_root: Path) -> CodexSettings:
    """Load the codex section; each bad field reverts to its default alone."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("codex")
    default = CodexSettings()
    if not isinstance(section, dict):
        return default
    kwargs = {}
    if "restartDaemon" in section:
        value = section["restartDaemon"]
        if isinstance(value, str):
            # Never bool(str): a hand-edited quoted "false" must read as false.
            value = _BOOL_WORDS.get(value.strip().lower())
        if isinstance(value, bool):
            kwargs["restart_daemon"] = value
        else:
            _logger.warning(
                "settings.json: codex.restartDaemon must be true or false, got %r; "
                "using %r", section.get("restartDaemon"), default.restart_daemon,
            )
    if "threshold" in section:
        value = section["threshold"]
        spec = SETTING_SPECS["codex.threshold"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            _logger.warning(
                "settings.json: codex.threshold expects a number, got %r; using %r",
                value, default.threshold,
            )
        else:
            kwargs["threshold"] = float(min(max(value, spec.lo), spec.hi))
    return dataclasses.replace(default, **kwargs)


def load_login_settings(backup_root: Path) -> LoginSettings:
    """Load the login section; a bad value reverts to its default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("login")
    default = LoginSettings()
    if not isinstance(section, dict) or "notifyDays" not in section:
        return default
    value = section["notifyDays"]
    spec = SETTING_SPECS["login.notifyDays"]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (isinstance(value, float) and not math.isfinite(value))
    ):
        _logger.warning(
            "settings.json: login.notifyDays expects a whole number, got %r; using %r",
            value, default.notify_days,
        )
        return default
    return LoginSettings(notify_days=int(min(max(value, spec.lo), spec.hi)))


def load_hook_settings(backup_root: Path) -> HookSettings:
    """Load the hooks section; missing/corrupt/blank values stay None."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("hooks")
    default = HookSettings()
    if not isinstance(section, dict):
        return default
    kwargs = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "hooks" or spec.json_key not in section:
            continue
        value = section[spec.json_key]
        if isinstance(value, str) and value.strip():
            kwargs[spec.field] = value.strip()
        elif value is not None:
            _logger.warning(
                "settings.json: %s expects a non-empty command string, got %r; ignoring",
                spec.dotted, value,
            )
    return dataclasses.replace(default, **kwargs)


def load_engine_settings(backup_root: Path, provider_id: str = "claude") -> AutoSwitchSettings:
    """The ``autoswitch`` settings one provider's engine runs on.

    ``backup_root`` is the data root that holds ``settings.json`` for every
    provider (a provider's own data may live below it, as Codex's does in
    ``<root>/codex``). Claude Code's engine reads the ``autoswitch`` section
    as it is; Codex's takes its threshold from ``codex.threshold`` instead.
    Command-line flags go on top (:func:`merged_with_cli`).
    """
    settings = dataclasses.replace(
        load_settings(backup_root), settings_root=str(backup_root)
    )
    if provider_id == "codex":
        settings = dataclasses.replace(
            settings, threshold=load_codex_settings(backup_root).threshold
        )
    return settings


def save_settings(backup_root: Path, settings: AutoSwitchSettings) -> None:
    """Write the autoswitch section, preserving unknown keys and sections."""
    path = settings_path(backup_root)
    raw = _read_raw(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        section = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        section[json_key] = getattr(settings, field)
    raw["autoswitch"] = section
    atomic_write_json(path, raw)


def setting_spec(dotted_key: str) -> SettingSpec:
    """Look up a spec by dotted key; unknown keys raise with the valid list."""
    spec = SETTING_SPECS.get(dotted_key)
    if spec is None:
        import difflib

        close = difflib.get_close_matches(dotted_key, list(SETTING_SPECS), n=1)
        hint = f"did you mean {close[0]}? " if close else ""
        raise ConfigError(
            f"unknown setting '{dotted_key}'; {hint}qswap config lists the settings"
        )
    return spec


_BOOL_WORDS = {
    "true": True, "1": True, "yes": True,
    "false": False, "0": False, "no": False,
}


def parse_setting_value(spec: SettingSpec, raw_value: str):
    """Strictly parse a CLI-provided string for `qswap config set`.

    Unlike the forgiving clamp on load, out-of-range or mistyped values raise
    ConfigError so the user learns about the problem when setting the value,
    not by silently degraded behavior at `qswap auto` time.
    """
    if spec.kind == "bool":
        # Never bool(str): bool("false") is True.
        parsed = _BOOL_WORDS.get(raw_value.strip().lower())
        if parsed is None:
            raise ConfigError(
                f"{spec.dotted} expects true or false (or 1/0, yes/no), "
                f"got '{raw_value}'"
            )
        return parsed
    if spec.kind == "choice":
        if raw_value not in spec.choices:
            raise ConfigError(
                f"{spec.dotted} must be one of: {', '.join(spec.choices)}"
            )
        return raw_value
    if spec.kind == "string":
        value = raw_value.strip()
        if not value:
            raise ConfigError(
                f"{spec.dotted} expects a non-empty value; use "
                f"'qswap config unset {spec.dotted}' to clear it"
            )
        return value
    try:
        value = int(raw_value) if spec.kind == "int" else float(raw_value)
    except ValueError:
        noun = "an integer" if spec.kind == "int" else "a number"
        # An optional number has no spelling for "unset" here; point at the
        # command that clears it instead of leaving "none" as a dead end.
        hint = (
            f"; use 'qswap config unset {spec.dotted}' to clear it"
            if spec.default is None
            else ""
        )
        raise ConfigError(
            f"{spec.dotted} expects {noun}, got '{raw_value}'{hint}"
        ) from None
    if not spec.lo <= value <= spec.hi:
        raise ConfigError(
            f"{spec.dotted} must be between {format_setting_value(spec.lo)} "
            f"and {format_setting_value(spec.hi)}"
        )
    return value


def format_setting_value(value) -> str:
    """Render a settings value the way settings.json writes it."""
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _read_raw_for_write(path: Path) -> dict:
    """Raw read for the config write path: a corrupt file errors, never {}.

    ``_read_raw``'s degrade-to-defaults is right for reads, but a
    read-modify-write starting from ``{}`` would replace a malformed (and
    maybe hand-recoverable) file with a near-empty one.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"could not read {path}: {e}") from e
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as e:
        raise ConfigError(
            f"{path} is not valid JSON ({e}); fix or delete it before "
            "changing settings"
        ) from e
    if not isinstance(raw, dict):
        raise ConfigError(
            f"{path} is not a JSON object; fix or delete it before "
            "changing settings"
        )
    return raw


def set_setting(backup_root: Path, dotted_key: str, raw_value: str):
    """Validate and persist one key for `qswap config set`; returns the value.

    Writes only the given key (plus schemaVersion) — deliberately not
    ``save_settings``, which writes every known key and would freeze the
    current defaults into the file, pinning users to them if a later version
    changes a default. Unknown keys and sections in the file survive.
    """
    spec = setting_spec(dotted_key)
    value = parse_setting_value(spec, raw_value)
    path = settings_path(backup_root)
    raw = _read_raw_for_write(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get(spec.section)
    if not isinstance(section, dict):
        section = {}
    section[spec.json_key] = value
    raw[spec.section] = section
    atomic_write_json(path, raw)
    return value


def unset_setting(backup_root: Path, dotted_key: str) -> bool:
    """Remove one key from settings.json; False if it wasn't set (no write)."""
    spec = setting_spec(dotted_key)
    path = settings_path(backup_root)
    raw = _read_raw_for_write(path)
    section = raw.get(spec.section)
    if not isinstance(section, dict) or spec.json_key not in section:
        return False
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    del section[spec.json_key]
    if not section:
        del raw[spec.section]
    atomic_write_json(path, raw)
    return True


def effective_settings(backup_root: Path) -> list[tuple[SettingSpec, object, bool]]:
    """(spec, effective value, explicitly set?) per key, in registry order.

    "Set" means the key is present in the raw file — an explicit value equal
    to the default still counts — so `qswap config`'s "(default)" marker
    reflects the file, not value equality.
    """
    raw = _read_raw(settings_path(backup_root))
    loaded = {
        "autoswitch": load_settings(backup_root),
        "ui": load_ui_settings(backup_root),
        "run": load_run_settings(backup_root),
        "updates": load_update_settings(backup_root),
        "usage": load_usage_settings(backup_root),
        "resets": load_reset_settings(backup_root),
        "codex": load_codex_settings(backup_root),
        "login": load_login_settings(backup_root),
        "hooks": load_hook_settings(backup_root),
    }
    rows = []
    for spec in SETTING_SPECS.values():
        section = raw.get(spec.section)
        is_set = isinstance(section, dict) and spec.json_key in section
        rows.append((spec, getattr(loaded[spec.section], spec.field), is_set))
    return rows


def merged_with_cli(settings: AutoSwitchSettings, args) -> AutoSwitchSettings:
    """Overlay non-None CLI overrides (argparse Namespace) onto settings."""
    overrides = {}
    for attr, field in (
        ("threshold", "threshold"),
        ("weekly_threshold", "weekly_threshold"),
        ("interval", "interval_seconds"),
        ("cooldown", "cooldown_seconds"),
        ("include_api_key_accounts", "include_api_key_accounts"),
        ("model", "model"),
        ("strategy", "strategy"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            overrides[field] = value
    if not overrides:
        return settings
    return _clamped(dataclasses.replace(
        settings, **overrides, pinned=settings.pinned | frozenset(overrides)
    ))


def atomic_write_json(path: Path, data: dict) -> None:
    """Atomically write JSON with the backup dir's 0600/0700 modes.

    Shared by settings.json and the autoswitch state file (and any future
    machine-local state files beside them).

    **Writes THROUGH a symlink, never over it.** A rename swaps a directory
    ENTRY and does not follow links, so renaming onto a symlinked path
    DETACHES the link: the write succeeds, the content is right, and the
    link target silently stops receiving updates — until something restores
    the link (a dotfiles deploy), taking every change written since with
    it. Same shape as #192/#193, which fixed ``session.py``'s own writer;
    this is the shared JSON writer. Three consequences, each deliberate:

    - A DANGLING link still writes where it points; linking a path is a
      request to write there.
    - The temp file is created beside the RESOLVED target, so the rename
      stays on one filesystem and remains atomic (beside the LINK it would
      hit EXDEV whenever the target lives on another mount).
    - The 0700 hardening stays on the directory qswap owns. Applying it to
      the resolved parent would narrow a directory belonging to something
      else, and raise ``PermissionError`` outright when that parent is not
      ours to chmod. The written file still gets 0600, and ``mkstemp``
      creates it 0600 to begin with, so the secret is never exposed.
    """
    target = publish_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        # `path.parent`, NOT the target's: see the docstring.
        os.chmod(path.parent, 0o700)
    atomic_write_text(target, json.dumps(data, indent=2))
