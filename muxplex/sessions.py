"""
tmux session enumeration and snapshot helpers for the tmux-web muxplex.

In-memory cache:
    _session_list  — most-recently-enumerated list of session names.
    _snapshots     — most-recently-captured pane text, keyed by session name.

Public API:
    get_session_list()                    → list[str]
    get_snapshots()                       → dict[str, str]
    update_session_cache(names, snapshots) → None
    run_tmux(*args)                       → str   (raises RuntimeError on nonzero exit)
    enumerate_sessions()                  → list[str]
    capture_pane(name, lines)             → str
    snapshot_all(names)                   → dict[str, str]
"""

import asyncio
import logging

_log = logging.getLogger("muxplex.diag")

# ---------------------------------------------------------------------------
# In-memory cache
# ---------------------------------------------------------------------------

_session_list: list[str] = []
_snapshots: dict[str, str] = {}


def get_session_list() -> list[str]:
    """Return a copy of the cached session name list."""
    return list(_session_list)


def get_snapshots() -> dict[str, str]:
    """Return a copy of the cached pane-snapshot dict."""
    return dict(_snapshots)


def update_session_cache(names: list[str], snapshots: dict[str, str]) -> None:
    """Replace the in-memory caches with fresh data.

    Sets _session_list to *names* and _snapshots to the provided *snapshots* dict.
    Callers must pass the return value of snapshot_all() as *snapshots*.
    """
    global _session_list, _snapshots
    _session_list = list(names)
    _snapshots = snapshots


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


async def run_tmux(*args: str) -> str:
    """Run `tmux <args>` in a subprocess and return stdout as a string.

    Raises:
        RuntimeError: If the process exits with a nonzero return code.
                      The error message contains the decoded stderr output.
    """
    cmd = ("tmux",) + args
    _log.warning("DIAG run_tmux: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        "tmux",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace")
        _log.warning("DIAG run_tmux FAILED (rc=%d): %s", proc.returncode, err[:200])
        raise RuntimeError(err)
    out = stdout_bytes.decode("utf-8", errors="replace")
    _log.warning("DIAG run_tmux OK: %d bytes stdout", len(out))
    return out


# ---------------------------------------------------------------------------
# Session enumeration
# ---------------------------------------------------------------------------


async def enumerate_sessions() -> list[str]:
    """Return the list of currently running tmux session names.

    Calls ``tmux list-sessions -F #{session_name}``, splits on newlines,
    and strips whitespace from each entry.

    Returns [] if tmux is not running (RuntimeError from run_tmux).
    """
    try:
        output = await run_tmux("list-sessions", "-F", "#{session_name}")
    except (RuntimeError, FileNotFoundError):
        return []

    names = [line.strip() for line in output.splitlines() if line.strip()]
    return names


# ---------------------------------------------------------------------------
# Pane capture
# ---------------------------------------------------------------------------


async def capture_pane(session_name: str, lines: int = 30) -> str:
    """Capture the last *lines* lines of output from *session_name*.

    Returns the captured text, or '' on any error.

    Note: the target uses ``session_name + ":"`` so that tmux interprets the
    value as a *session* name, not a window index.  When the muxplex server
    itself runs inside a tmux session (e.g. launched from window 10 of
    session 9), a bare numeric target like ``-t 1`` resolves to *window 1 of
    session 9*, not *session 1*.  The trailing colon forces session-level
    resolution regardless of the caller's tmux context.
    """
    try:
        return await run_tmux(
            "capture-pane",
            "-e",  # preserve ANSI escape sequences for color rendering
            "-p",
            "-t",
            f"{session_name}:",
            "-S",
            f"-{lines}",
        )
    except RuntimeError:
        return ""


async def snapshot_all(names: list[str]) -> dict[str, str]:
    """Capture all sessions concurrently and return a name→text mapping.

    Uses asyncio.gather with return_exceptions=True so that individual
    failures do not abort the whole batch.  Failed sessions map to ''.

    Note: this function does not mutate module state — it does not update the module cache.
    Callers are responsible for passing the result to update_session_cache.
    """
    if not names:
        return {}
    results = await asyncio.gather(
        *[capture_pane(name) for name in names],
        return_exceptions=True,
    )
    snapshots: dict[str, str] = {}
    for name, result in zip(names, results):
        if isinstance(result, BaseException):
            snapshots[name] = ""
        else:
            snapshots[name] = result
    return snapshots


# ---------------------------------------------------------------------------
# Window enumeration (for tile_mode="window")
# ---------------------------------------------------------------------------


async def enumerate_windows() -> list[dict]:
    """Return all windows across all sessions.

    Each entry is a dict with:
        session  — the tmux session name (e.g. "9")
        window   — the window index as a string (e.g. "7")
        name     — a display-friendly name (e.g. "9/bookexp1")
        key      — the unique tile key used for snapshot caching ("9:7")
        windowName — the raw tmux window name (e.g. "bookexp1")

    Returns [] if tmux is not running.
    """
    try:
        output = await run_tmux(
            "list-windows",
            "-a",
            "-F",
            "#{session_name}\t#{window_index}\t#{window_name}",
        )
    except (RuntimeError, FileNotFoundError):
        return []

    windows: list[dict] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        session, window_idx, window_name = parts
        windows.append(
            {
                "session": session,
                "window": window_idx,
                "name": f"{session}/{window_name}",
                "key": f"{session}:{window_idx}",
                "windowName": window_name,
            }
        )
    return windows


async def capture_window_pane(session: str, window: str, lines: int = 30) -> str:
    """Capture the active pane of a specific window in a specific session.

    Uses ``-t session:window`` which is unambiguous regardless of the caller's
    tmux context.

    Returns the captured text, or '' on any error.
    """
    try:
        return await run_tmux(
            "capture-pane",
            "-e",
            "-p",
            "-t",
            f"{session}:{window}",
            "-S",
            f"-{lines}",
        )
    except RuntimeError:
        return ""


async def snapshot_all_windows(windows: list[dict]) -> dict[str, str]:
    """Capture all windows concurrently and return a key→text mapping.

    Keys are ``session:window`` strings (e.g. "9:7").
    """
    if not windows:
        return {}
    results = await asyncio.gather(
        *[capture_window_pane(w["session"], w["window"]) for w in windows],
        return_exceptions=True,
    )
    snapshots: dict[str, str] = {}
    for win, result in zip(windows, results):
        if isinstance(result, BaseException):
            snapshots[win["key"]] = ""
        else:
            snapshots[win["key"]] = result
    return snapshots
