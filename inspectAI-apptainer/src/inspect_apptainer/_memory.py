"""Per-sandbox memory caps, enforced in user space (``memory_limit_mb``).

A batch system gives a job one memory limit for all its processes, and rootless Apptainer can
set a limit per container only where the cluster delegates cgroups to users (TUBAF's Slurm
does not: its job cgroups belong to root).  Without a cap per sandbox, the sandboxes of a job
share its memory, and when it runs out the kernel kills the largest process of the job, which
may belong to a sandbox that used little.

Every instance runs in its own PID namespace (``--containall``), and every command executed in
it joins that namespace.  A watchdog thread reads, once a second, the anonymous resident memory
(``RssAnon``: the memory that cannot be dropped, as file pages can) of each of the user's
processes, adds it up per registered namespace, and when a sandbox's total passes its limit it
kills that sandbox's largest process with SIGKILL, as the kernel would.  A process that grows
faster than the polling interval can still reach the job's own limit; the kernel then acts as
before.
"""

import logging
import os
import signal
import threading
import time

logger = logging.getLogger(__name__)

INTERVAL = 1.0  # seconds between scans

_lock = threading.Lock()
_caps: dict[str, dict] = {}  # PID namespace -> {"name", "limit_kb", "kills"}
_thread: threading.Thread | None = None


def namespace(pid: int) -> str:
    """The PID namespace of a process, e.g. 'pid:[4026532300]'."""
    return os.readlink(f"/proc/{pid}/ns/pid")


def register(pid: int, name: str, limit_mb: int) -> str:
    """Cap the processes in the PID namespace of `pid` (an instance's) at `limit_mb`."""
    global _thread
    ns = namespace(pid)
    with _lock:
        _caps[ns] = {"name": name, "limit_kb": limit_mb * 1024, "kills": 0}
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_watch, name="inspect-apptainer-memory", daemon=True)
            _thread.start()
    return ns


def unregister(ns: str) -> int:
    """Stop watching a namespace; returns the number of processes killed in it."""
    with _lock:
        cap = _caps.pop(ns, None)
    return cap["kills"] if cap else 0


def kills(ns: str) -> int:
    with _lock:
        return _caps[ns]["kills"] if ns in _caps else 0


def _rss_anon_kb(pid: str) -> int:
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def scan() -> None:
    """One pass: kill the largest process of every sandbox over its limit."""
    with _lock:
        watched = set(_caps)
    if not watched:
        return
    uid = os.getuid()
    usage: dict[str, list[tuple[int, int]]] = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            ns = os.readlink(f"/proc/{entry.name}/ns/pid")
        except OSError:
            continue
        if ns in watched:
            usage.setdefault(ns, []).append((_rss_anon_kb(entry.name), int(entry.name)))
    for ns, procs in usage.items():
        with _lock:
            cap = _caps.get(ns)
        if cap is None or sum(kb for kb, _ in procs) <= cap["limit_kb"]:
            continue
        kb, pid = max(procs)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            continue
        with _lock:
            cap["kills"] += 1
        logger.warning(
            "sandbox %s: %d MB of memory in use, above its limit of %d MB: killed its largest "
            "process (host pid %d, %d MB)",
            cap["name"], sum(k for k, _ in procs) // 1024, cap["limit_kb"] // 1024, pid, kb // 1024,
        )


def _watch() -> None:
    while True:
        try:
            scan()
        except Exception as ex:  # never let the watchdog die
            logger.warning("memory watchdog: %s", ex)
        time.sleep(INTERVAL)
