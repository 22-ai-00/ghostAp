"""Bounded subprocess-tree cleanup for per-prompt CLI backends."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def _wait_for_leader(
    process: subprocess.Popen,
    *,
    timeout: float,
    label: str,
) -> bool:
    try:
        process.wait(timeout=max(0.0, timeout))
        return True
    except subprocess.TimeoutExpired:
        return False
    except Exception:
        logger.debug("[%s] subprocess wait failed", label, exc_info=True)
        return False


def _terminate_direct_process(
    process: subprocess.Popen,
    *,
    terminate_grace: float,
    kill_grace: float,
    label: str,
) -> bool:
    """Fallback cleanup where POSIX process groups are unavailable."""
    try:
        if process.poll() is not None:
            return True
    except Exception:
        return False

    try:
        process.terminate()
    except Exception:
        logger.debug("[%s] subprocess terminate failed", label, exc_info=True)
    if _wait_for_leader(
        process,
        timeout=terminate_grace,
        label=label,
    ):
        return True

    try:
        process.kill()
    except Exception:
        logger.error("[%s] subprocess kill failed", label, exc_info=True)
        return False
    if _wait_for_leader(process, timeout=kill_grace, label=label):
        return True
    logger.error("[%s] subprocess did not exit after SIGKILL", label)
    return False


def _wait_for_process_group_exit(
    process_group_id: int,
    *,
    deadline: float,
    label: str,
) -> bool:
    """Wait until no process remains in a group, within one shared deadline."""
    while True:
        try:
            os.killpg(process_group_id, 0)
        except ProcessLookupError:
            return True
        except (PermissionError, OSError):
            logger.error(
                "[%s] failed to probe subprocess group %s",
                label,
                process_group_id,
                exc_info=True,
            )
            return False

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))


def terminate_and_reap_process_tree(
    process: subprocess.Popen,
    *,
    process_group_id: int | None,
    terminate_grace: float,
    kill_grace: float,
    label: str,
) -> bool:
    """Stop one CLI process tree with bounded TERM→KILL escalation.

    ``process_group_id`` must only be supplied for a process launched with
    ``start_new_session=True``.  The group is probed even after its leader has
    exited because a descendant may still own stdout/stderr and keep a reader
    blocked indefinitely.
    """
    if (
        os.name != "posix"
        or not isinstance(process_group_id, int)
        or process_group_id <= 0
    ):
        return _terminate_direct_process(
            process,
            terminate_grace=terminate_grace,
            kill_grace=kill_grace,
            label=label,
        )

    group_id = process_group_id
    terminate_deadline = time.monotonic() + max(
        0.0,
        terminate_grace,
    )
    try:
        os.killpg(group_id, signal.SIGTERM)
    except ProcessLookupError:
        # No descendant remains. Reap the leader if its status has not yet
        # been collected.
        try:
            if process.poll() is not None:
                return True
        except Exception:
            return False
        return _wait_for_leader(
            process,
            timeout=max(0.0, terminate_deadline - time.monotonic()),
            label=label,
        )
    except (PermissionError, OSError):
        logger.error(
            "[%s] failed to signal subprocess group %s",
            label,
            group_id,
            exc_info=True,
        )
        # Reap the direct process where possible, but report failure because
        # descendant termination was not confirmed.
        _terminate_direct_process(
            process,
            terminate_grace=terminate_grace,
            kill_grace=kill_grace,
            label=label,
        )
        return False

    leader_reaped = _wait_for_leader(
        process,
        timeout=max(0.0, terminate_deadline - time.monotonic()),
        label=label,
    )

    # The leader may exit on TERM while a descendant ignores it. Never use
    # leader reaping alone as proof that the stdout-owning process tree ended.
    if _wait_for_process_group_exit(
        group_id,
        deadline=terminate_deadline,
        label=label,
    ):
        return leader_reaped

    try:
        os.killpg(group_id, signal.SIGKILL)
    except ProcessLookupError:
        return leader_reaped
    except (PermissionError, OSError):
        logger.error(
            "[%s] failed to kill subprocess group %s",
            label,
            group_id,
            exc_info=True,
        )
        return False

    if not leader_reaped:
        leader_reaped = _wait_for_leader(
            process,
            timeout=kill_grace,
            label=label,
        )
    if not leader_reaped:
        logger.error("[%s] subprocess leader was not reaped", label)
        return False

    # SIGKILL cannot be handled or ignored. Descendants may briefly remain as
    # zombies until their new parent reaps them, but no live process can retain
    # the inherited pipes after a successful group signal.
    return True


def _has_descendant_in_graph(
    leader_pid: int,
    children_by_ppid: dict[int, list[int]],
) -> bool:
    """Return whether ``leader_pid`` has any live descendant in *children_by_ppid*."""
    visited: set[int] = {leader_pid}
    queue: list[int] = [leader_pid]
    while queue:
        parent = queue.pop()
        for child in children_by_ppid.get(parent, ()):
            if child in visited:
                continue
            visited.add(child)
            if child != leader_pid:
                return True
            queue.append(child)
    return False


def _has_live_descendants_from_proc(
    leader_pid: int,
    *,
    process_group_id: int | None = None,
    proc_root: Path | None = None,
) -> bool | None:
    """Inspect Linux ``/proc`` for live descendants or process-group members."""
    root = proc_root or Path("/proc")
    try:
        entries = list(root.iterdir())
    except OSError:
        return None

    children_by_ppid: dict[int, list[int]] = {}
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            raw_stat = (entry / "stat").read_text(encoding="ascii", errors="replace")
        except OSError:
            continue
        rparen = raw_stat.rfind(")")
        if rparen < 0:
            continue
        fields = raw_stat[rparen + 1 :].split()
        if len(fields) < 3:
            continue
        state = fields[0].upper()
        if state == "Z":
            continue
        try:
            ppid = int(fields[1])
            pgrp = int(fields[2])
        except ValueError:
            continue
        if (
            pid != leader_pid
            and isinstance(process_group_id, int)
            and not isinstance(process_group_id, bool)
            and process_group_id > 0
            and pgrp == process_group_id
        ):
            return True
        children_by_ppid.setdefault(ppid, []).append(pid)

    return _has_descendant_in_graph(leader_pid, children_by_ppid)


def _has_live_descendants_from_ps(
    leader_pid: int,
    *,
    process_group_id: int | None = None,
) -> bool:
    """Inspect POSIX ``/bin/ps`` for live descendants or process-group members."""
    try:
        completed = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid=,pgid=,stat="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env={"LC_ALL": "C", "LANG": "C"},
            close_fds=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if completed.returncode != 0 or not completed.stdout:
        return False

    children_by_ppid: dict[int, list[int]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
        except ValueError:
            continue
        if parts[3].upper().startswith("Z"):
            continue
        if (
            pid != leader_pid
            and isinstance(process_group_id, int)
            and not isinstance(process_group_id, bool)
            and process_group_id > 0
            and pgid == process_group_id
        ):
            return True
        children_by_ppid.setdefault(ppid, []).append(pid)

    return _has_descendant_in_graph(leader_pid, children_by_ppid)


def has_live_descendant_processes(
    leader_pid: int,
    *,
    process_group_id: int | None = None,
) -> bool:
    """Best-effort cross-platform check for live CLI descendant subprocesses."""
    if isinstance(leader_pid, bool) or not isinstance(leader_pid, int) or leader_pid <= 0:
        return False
    if sys.platform == "linux" and Path("/proc").is_dir():
        proc_result = _has_live_descendants_from_proc(
            leader_pid,
            process_group_id=process_group_id,
        )
        if proc_result is not None:
            return proc_result
    if os.name == "posix":
        return _has_live_descendants_from_ps(
            leader_pid,
            process_group_id=process_group_id,
        )
    return False
