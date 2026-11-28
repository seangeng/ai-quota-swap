"""User-configured lifecycle hooks for the auto-switch engine (M5).

Hooks run user shell commands in response to engine transitions
(``hooks.onSwitch``, ``hooks.onLimit``, ``hooks.onReset``). Every call is
bounded by a short timeout, never raises into the engine, and receives only
sanitized ``QSWAP_*`` environment variables (never tokens or credentials).
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
from collections.abc import Mapping

_logger = logging.getLogger("ai-quota-swap")

DEFAULT_HOOK_TIMEOUT_S = 10.0

# Events the engine dispatches to user hooks.
HOOK_ON_SWITCH = "on_switch"
HOOK_ON_LIMIT = "on_limit"
HOOK_ON_RESET = "on_reset"


def build_hook_env(
    event: str,
    fields: Mapping[str, object] | None = None,
) -> dict[str, str]:
    """Build a sanitized environment dict for a hook subprocess."""
    env = dict(os.environ)
    env["QSWAP_HOOK_EVENT"] = event
    for key, val in (fields or {}).items():
        if val is None:
            continue
        env_key = key if key.startswith("QSWAP_") else f"QSWAP_{key.upper()}"
        env[env_key] = str(val)
    return env


def run_hook(
    command: str | None,
    event: str,
    fields: Mapping[str, object] | None = None,
    *,
    timeout: float = DEFAULT_HOOK_TIMEOUT_S,
) -> bool:
    """Run ``command`` synchronously with ``QSWAP_*`` env vars. Never raises."""
    if not command or not command.strip():
        return False
    env = build_hook_env(event, fields)
    try:
        proc = subprocess.run(
            command,
            shell=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _logger.warning("Hook %s timed out after %.1fs: %s", event, timeout, command)
        return False
    except OSError as exc:
        _logger.warning("Hook %s could not run (%s): %s", event, exc, command)
        return False
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        tail = f" ({detail[-1]})" if detail else ""
        _logger.warning("Hook %s exited %d%s", event, proc.returncode, tail)
        return False
    return True


def fire_hook_async(
    command: str | None,
    event: str,
    fields: Mapping[str, object] | None = None,
    *,
    timeout: float = DEFAULT_HOOK_TIMEOUT_S,
    sync: bool = False,
) -> threading.Thread | None:
    """Dispatch a hook on a daemon thread (or synchronously when ``sync=True``)."""
    if not command or not command.strip():
        return None
    if sync:
        run_hook(command, event, fields, timeout=timeout)
        return None
    worker = threading.Thread(
        target=run_hook,
        args=(command, event, dict(fields or {})),
        kwargs={"timeout": timeout},
        name=f"qswap-hook-{event}",
        daemon=True,
    )
    worker.start()
    return worker
