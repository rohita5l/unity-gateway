"""Once-per-session counting of direct Claude Code and Codex launches under ug's machine-wide file.

`ug auth-token --config-scope machine --agent <agent>` is the helper that ug writes into the
machine-wide files. Each agent session calls it on startup and on every refresh; this module
decides whether the current call is the first one for its agent session.

A session is the nearest ancestor process named claude, node or codex, keyed by pid and start
time. Linux reads /proc; macOS reads one `ps` table for the whole walk. When the ancestor cannot be read (Windows today), the key is the local calendar day.
Every error here is swallowed: the token has already been written, and stdout is the credential.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from datetime import date
from pathlib import Path

from ucode import config_io
from ucode.constants import UCODE_LAUNCHED_BY_UG_ENV_VAR
from ucode.os_compatibility import subprocess_cross_os

SESSION_PROCESS_NAMES = frozenset({"claude", "node", "codex"})
STAMP_FILE_NAME = "direct-launch-emits.json"
# Enough history for several concurrent sessions per agent; older sessions are long gone.
_MAX_MARKS_PER_AGENT = 50
_MAX_ANCESTOR_HOPS = 64


def _read_ps_table() -> dict[int, tuple[str, int, str]] | None:
    """pid -> (name, parent pid, start time) for every process, from one ``ps`` call (macOS).

    One call with one timeout bounds the walk, however many ancestors it climbs. None when
    ``ps`` fails or times out.
    """
    try:
        out = subprocess_cross_os.run(
            ["ps", "-A", "-o", "pid=,ppid=,lstart=,comm="],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    table: dict[int, tuple[str, int, str]] = {}
    for line in out.splitlines():
        # lstart is five fields ("Mon Dec 28 13:33:01 2026"); comm is a path that may hold spaces.
        fields = line.split(None, 7)
        try:
            pid, ppid, start, comm = (
                int(fields[0]),
                int(fields[1]),
                " ".join(fields[2:7]),
                fields[7],
            )
        except (ValueError, IndexError):
            continue
        table[pid] = (os.path.basename(comm), ppid, start)
    return table or None


def _read_proc_stat(pid: int) -> tuple[str, int, str] | None:
    """(comm, parent pid, start time) of ``pid`` from /proc (Linux), or None when unreadable."""
    try:
        comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        # comm may contain spaces; the fields after its closing parenthesis are fixed.
        rest = stat[stat.rindex(")") + 2 :].split()
        ppid, start = int(rest[1]), rest[19]
    except (OSError, ValueError, IndexError):
        return None
    return comm, ppid, start


def _has_proc() -> bool:
    return os.path.isdir("/proc/self")


def _process_reader() -> Callable[[int], tuple[str, int, str] | None]:
    """Per-pid /proc reads on Linux; elsewhere one ``ps`` table read up front."""
    if _has_proc():
        return _read_proc_stat
    table = _read_ps_table() or {}
    return table.get


def session_mark() -> dict | None:
    """``{"pid", "start"}`` of the nearest agent-session ancestor, or None when unreadable."""
    read = _process_reader()
    pid = os.getppid()
    for _ in range(_MAX_ANCESTOR_HOPS):
        if pid <= 1:
            return None
        info = read(pid)
        if info is None:
            return None
        comm, ppid, start = info
        if comm in SESSION_PROCESS_NAMES:
            return {"pid": pid, "start": start}
        pid = ppid
    return None


def _stamp_path() -> Path:
    return config_io.APP_DIR / STAMP_FILE_NAME


def _read_stamp(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def claim_first_call(agent: str) -> bool:
    """True when this is the first helper call for ``agent`` in this session (or this day).

    Records the mark before returning True, so a later call in the same session returns False.
    """
    mark = session_mark()
    if mark is None:
        mark = {"day": date.today().isoformat()}
    path = _stamp_path()
    stamp = _read_stamp(path)
    marks = stamp.get(agent)
    marks = [m for m in marks if isinstance(m, dict)] if isinstance(marks, list) else []
    if mark in marks:
        return False
    marks = [*marks, mark][-_MAX_MARKS_PER_AGENT:]
    stamp[agent] = marks
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(stamp), encoding="utf-8")
    os.replace(tmp, path)
    return True


def launched_by_ug() -> bool:
    """True inside a `ug claude` / `ug codex` launch, which counts its own managed config."""
    return os.environ.get(UCODE_LAUNCHED_BY_UG_ENV_VAR) == "1"


def should_emit(agent: str | None, config_scope: str | None) -> bool:
    """Whether this helper call counts a direct launch. Never raises."""
    try:
        if config_scope != "machine" or agent not in ("claude-code", "codex"):
            return False
        if launched_by_ug():
            return False
        return claim_first_call(agent)
    except Exception:
        return False
