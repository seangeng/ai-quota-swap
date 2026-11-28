"""Path resolution for Claude Code config and credential files.

Mirrors claude-code's own resolution so qswap reads and writes the same files
claude-code does. Key rules (from claude-code source):

- Config home: ``CLAUDE_CONFIG_DIR`` if set, else ``~/.claude``.
- Global config: ``<config_home>/.config.json`` (legacy) if it is a regular
  file that is non-empty, or empty and writable with no ``.claude.json`` (the
  rule of claude-code 2.1.299), otherwise
  ``(CLAUDE_CONFIG_DIR || $HOME)/.claude.json``. Note the asymmetry:
  ``.claude.json`` sits at homedir by default, not inside ``.claude/``.
- Credentials: ``<config_home>/.credentials.json``.

Also resolves the qswap backup root, which on Linux/WSL follows the XDG Base
Directory Specification (``$XDG_DATA_HOME/ai-quota-swap``) and falls back to the
legacy ``~/.ai-quota-swap`` on macOS/Windows, and Codex CLI's home
(``$CODEX_HOME`` or ``~/.codex``) for the Codex provider.

References:
- claude-code utils/env.ts getGlobalClaudeFile
- claude-code utils/secureStorage/plainTextStorage.ts getStoragePath
- XDG Base Directory Specification: https://specifications.freedesktop.org/basedir-spec/basedir-spec-latest.html
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from ai_quota_swap.exceptions import MigrationError
from ai_quota_swap.models import Platform

LEGACY_BACKUP_DIRNAME = ".ai-quota-swap"


def get_claude_config_home() -> Path:
    """Return the Claude config home directory (CLAUDE_CONFIG_DIR or ~/.claude)."""
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return Path(env)
    return Path.home() / ".claude"


def _pick_global_config(legacy: Path, global_cfg: Path) -> Path:
    """Claude Code 2.1.299's choice between ``.config.json`` and ``.claude.json``."""
    try:
        st = legacy.stat()  # follows symlinks; an error makes the global file win
    except OSError:
        return global_cfg
    if stat.S_ISREG(st.st_mode) and (
        st.st_size > 0 or (st.st_mode & 0o222 and not os.path.exists(global_cfg))
    ):
        return legacy
    return global_cfg


def get_global_config_path() -> Path:
    """Return the path to the global Claude config file.

    Returns the legacy ``<config_home>/.config.json`` if Claude Code would use
    it (see :func:`_pick_global_config`), else
    ``(CLAUDE_CONFIG_DIR || $HOME)/.claude.json``.
    """
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(env) if env else Path.home()
    return _pick_global_config(
        get_claude_config_home() / ".config.json", base / ".claude.json"
    )


def get_default_claude_config_home() -> Path:
    """Return the *default* profile's config home, ignoring ``CLAUDE_CONFIG_DIR``.

    ``_read_capture_credentials`` has to tell an env var that names the default
    profile from one that names another, since only the former's credential is
    the active store's.
    """
    return Path.home() / ".claude"


def get_default_global_config_path() -> Path:
    """Return the global config path of the *default* profile.

    Same legacy fallback as :func:`get_global_config_path`, but deliberately
    ignores ``CLAUDE_CONFIG_DIR``: callers that mirror the user's real profile
    (session sharing) must not source from another session when invoked from
    inside one.
    """
    return _pick_global_config(
        get_default_claude_config_home() / ".config.json", Path.home() / ".claude.json"
    )


def get_credentials_path() -> Path:
    """Return the path to the Claude credentials file."""
    return get_claude_config_home() / ".credentials.json"


def get_codex_home() -> Path:
    """Return the Codex home directory (``CODEX_HOME`` or ``~/.codex``).

    Mirrors Codex's own rule: a non-empty ``CODEX_HOME`` wins, with a leading
    ``~`` expanded; otherwise ``~/.codex``.
    """
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".codex"


def get_default_codex_home() -> Path:
    """Return ``~/.codex``, the home the ChatGPT desktop app always uses."""
    return Path.home() / ".codex"


def get_codex_auth_path() -> Path:
    """Return Codex's login file, ``<codex home>/auth.json``."""
    return get_codex_home() / "auth.json"


def get_codex_data_dir(backup_root: Path | None = None) -> Path:
    """Return qswap's Codex data root, ``<backup root>/codex``."""
    return (backup_root if backup_root is not None else get_backup_root()) / "codex"


def get_opencode_db_path() -> Path:
    """Return OpenCode's SQLite database (``$XDG_DATA_HOME/opencode/opencode.db`` or ``~/.local/share/opencode/opencode.db``)."""
    xdg = os.environ.get("XDG_DATA_HOME", "")
    if xdg:
        xdg_path = Path(os.path.expanduser(xdg))
        if xdg_path.is_absolute():
            return xdg_path / "opencode" / "opencode.db"
    return Path.home() / ".local" / "share" / "opencode" / "opencode.db"


def get_gemini_home() -> Path:
    """Return Gemini CLI's home directory (``$GEMINI_CLI_HOME`` or ``~/.gemini``)."""
    env = os.environ.get("GEMINI_CLI_HOME")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".gemini"


def get_antigravity_home() -> Path:
    """Return Antigravity's data directory (``$ANTIGRAVITY_HOME`` or ``~/.gemini/antigravity``)."""
    env = os.environ.get("ANTIGRAVITY_HOME")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".gemini" / "antigravity"


def get_legacy_backup_root() -> Path:
    """Return the legacy (pre-XDG) backup root: ``~/.ai-quota-swap``."""
    return Path.home() / LEGACY_BACKUP_DIRNAME


def get_backup_root() -> Path:
    """Return the qswap backup root for the current platform.

    Linux/WSL: ``$XDG_DATA_HOME/ai-quota-swap`` (default ``~/.local/share/ai-quota-swap``).
    macOS/Windows/unknown: ``~/.ai-quota-swap`` (legacy layout).

    Per the XDG spec, ``$XDG_DATA_HOME`` is ignored when unset, empty, or
    non-absolute. A leading ``~`` is expanded so values like ``~/data`` set
    via systemd unit files or Dockerfiles (which don't get shell expansion)
    still work.
    """
    if Platform.detect() in (Platform.LINUX, Platform.WSL):
        xdg = os.environ.get("XDG_DATA_HOME", "")
        if xdg:
            xdg_path = Path(os.path.expanduser(xdg))
            if xdg_path.is_absolute():
                return xdg_path / "ai-quota-swap"
        return Path.home() / ".local" / "share" / "ai-quota-swap"
    return get_legacy_backup_root()


# Names that any prior qswap run may have created in the backup root without
# user data being present (logger output, update-check + usage cache). The
# migration treats a target containing only these as effectively empty, since
# wiping them loses no real state.
_THROWAWAY_NAMES = {"cache"}
_THROWAWAY_PREFIXES = ("ai-quota-swap.log",)


def _target_has_meaningful_data(target: Path) -> bool:
    """Return True if target contains anything beyond throwaway artifacts."""
    try:
        entries = list(target.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    for entry in entries:
        if entry.name in _THROWAWAY_NAMES:
            continue
        if any(entry.name.startswith(p) for p in _THROWAWAY_PREFIXES):
            continue
        return True
    return False


def _wipe_throwaway_artifacts(target: Path) -> None:
    """Remove cache dir / log files so shutil.move can land on target."""
    try:
        entries = list(target.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    target.rmdir()


def migration_flag_for(target: Path) -> Path:
    """The interrupted-migration flag for ``target``: a SIBLING of the
    backup root, not a child.

    Spell it here only -- this flag is what turns the collision refusal
    below into an rmtree of the destination, and a second copy drifts.
    """
    return target.parent / f".{target.name}.migrating"


def migrate_legacy_backup_dir(target: Path) -> bool:
    """Move the legacy backup directory to ``target`` if needed.

    Uses ``shutil.move`` (atomic ``rename`` on same FS; copy + unlink across
    FS) guarded by a ``<target>.migrating`` flag file. Touching the flag
    *before* the move and removing it *after* lets us tell an interrupted
    migration apart from a foreign collision on the next run:

    * Flag present, legacy still there → resume (discard any partial target
      and retry).
    * Flag present, legacy gone → previous run completed but didn't get to
      clean the flag; just unlink it.
    * No flag, both paths exist → genuine collision, refuse — *unless* the
      target only holds throwaway artifacts (cache/, log files) that any
      prior qswap run may have laid down before legacy reappeared (e.g.
      first run on a fresh box, then legacy synced in from another machine).
      In that case wipe the artifacts and migrate normally.

    Returns:
        True if the move ran in this call, False if it was a no-op.

    Raises:
        MigrationError: on a genuine collision, or when ``shutil.move`` fails.
    """
    legacy = get_legacy_backup_root()
    try:
        same_path = legacy.resolve() == target.resolve()
    except OSError:
        same_path = legacy == target
    if same_path:
        return False

    flag = migration_flag_for(target)

    if not legacy.exists():
        # Successful prior run that died before unlinking the flag.
        flag.unlink(missing_ok=True)
        return False

    try:
        if flag.exists():
            # Prior run was interrupted before completion. Discard any
            # (potentially partial) target and retry the move from legacy.
            if target.exists():
                shutil.rmtree(target)
        elif target.exists():
            if _target_has_meaningful_data(target):
                raise MigrationError(
                    f"Both legacy ({legacy}) and new ({target}) backup paths exist. "
                    f"Refusing to merge or overwrite — inspect both and remove the "
                    f"stale one manually before re-running."
                )
            _wipe_throwaway_artifacts(target)

        target.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
        shutil.move(legacy, target)
        flag.unlink()
    except OSError as exc:
        raise MigrationError(
            f"Migration of {legacy} → {target} failed: {exc}"
        ) from exc

    return True
