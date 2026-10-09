"""Keep tunnel logs from filling the disk.

Every core writes its output to a plain file under /etc/smite-node/... and nothing ever
bounded it: one chatty udp2raw (a "huge packet" warning for every big packet) wrote 12 GB
and took a node down, and the logs of deleted tunnels stayed behind forever. Two parts:

  open_log(path)  opens a log for a child process in append mode, so shrinking the file
                  later is clean: the writer keeps appending at the new end instead of
                  leaving a hole at its old offset.
  LogJanitor      a background thread of the node. It caps every *.log (the tail is kept
                  in <file>.old) and deletes the logs of tunnels that no longer exist.

Nothing here ever stops, restarts or signals a tunnel process: files are only shrunk in
place or, for dead tunnels nobody has open, removed.
"""
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


MAX_MB = _env_int("SMITE_LOG_MAX_MB", 50)               # a live log above this is shrunk
KEEP_KB = _env_int("SMITE_LOG_KEEP_KB", 1024)           # tail kept in <file>.old
ORPHAN_HOURS = _env_int("SMITE_LOG_ORPHAN_HOURS", 24)   # dead tunnels' logs live this long
SWEEP_SECONDS = _env_int("SMITE_LOG_SWEEP_SECONDS", 60)
LOW_DISK_PERCENT = 90                                   # above this the cap drops to LOW_DISK_MAX_MB
LOW_DISK_MAX_MB = 5

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def default_roots() -> List[Path]:
    extra = os.environ.get("SMITE_LOG_ROOTS", "")
    roots = [Path("/etc/smite-node")] + [Path(p) for p in extra.split(os.pathsep) if p.strip()]
    return roots


def open_log(path):
    """Open a log file for a child process: fresh per start, but in append mode.

    Same as ``open(path, "w", buffering=1)`` plus O_APPEND, which is what makes it safe to
    shrink the file while the process is still writing to it."""
    def _opener(p, flags):
        return os.open(p, flags | getattr(os, "O_APPEND", 0), 0o666)
    return open(path, "w", buffering=1, opener=_opener)


def _allocated_bytes(st: os.stat_result) -> int:
    """Real disk use. A file truncated under a writer that was not in append mode is sparse:
    its size stays huge while it occupies almost nothing."""
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


def open_file_paths() -> Set[str]:
    """Paths currently held open by any process (Linux). Empty elsewhere."""
    found: Set[str] = set()
    proc = Path("/proc")
    if not proc.is_dir():
        return found
    for fd_dir in proc.glob("[0-9]*/fd"):
        try:
            for entry in os.scandir(fd_dir):
                try:
                    found.add(os.readlink(entry.path))
                except OSError:
                    pass
        except OSError:
            continue
    return found


class LogJanitor:
    def __init__(self, active_ids: Callable[[], Iterable[str]], roots: Optional[Iterable[Path]] = None,
                 max_bytes: Optional[int] = None, keep_bytes: Optional[int] = None,
                 orphan_seconds: Optional[float] = None, interval: Optional[float] = None,
                 open_files: Callable[[], Set[str]] = open_file_paths):
        self.active_ids = active_ids
        self.roots = [Path(r) for r in (roots if roots is not None else default_roots())]
        self.max_bytes = max_bytes if max_bytes is not None else MAX_MB * 1024 * 1024
        self.keep_bytes = keep_bytes if keep_bytes is not None else KEEP_KB * 1024
        self.orphan_seconds = orphan_seconds if orphan_seconds is not None else ORPHAN_HOURS * 3600
        self.interval = interval if interval is not None else SWEEP_SECONDS
        self.open_files = open_files
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ---- one pass -------------------------------------------------------------------
    def _limit(self) -> int:
        limit = self.max_bytes
        for root in self.roots:
            if root.is_dir():
                try:
                    du = shutil.disk_usage(root)
                    if du.total and du.used * 100 / du.total >= LOW_DISK_PERCENT:
                        limit = min(limit, LOW_DISK_MAX_MB * 1024 * 1024)
                except OSError:
                    pass
                break
        return limit

    @staticmethod
    def _tunnel_id(name: str) -> Optional[str]:
        m = _UUID.search(name)
        return m.group(0) if m else None

    def _trim(self, path: Path) -> None:
        try:
            size = path.stat().st_size
            with open(path, "rb") as f:
                f.seek(max(0, size - self.keep_bytes))
                tail = f.read()
            try:
                path.with_name(path.name + ".old").write_bytes(tail)
            except OSError:
                pass  # a full disk must not stop us from emptying the file
            os.truncate(path, 0)
            logger.warning(f"[logs] {path} was {size // (1024 * 1024)} MB: kept the last "
                           f"{len(tail) // 1024} KB in {path.name}.old and emptied it")
        except OSError as e:
            logger.warning(f"[logs] could not shrink {path}: {e}")

    def sweep(self) -> dict:
        """Cap oversized logs and remove the logs of tunnels that are gone."""
        trimmed = deleted = 0
        active = {str(t) for t in self.active_ids()}
        limit = self._limit()
        now = time.time()
        held: Optional[Set[str]] = None
        for root in self.roots:
            if not root.is_dir():
                continue
            for dirpath, _dirs, files in os.walk(root):
                for name in files:
                    is_log = name.endswith(".log")
                    if not (is_log or name.endswith(".log.old")):
                        continue
                    path = Path(dirpath) / name
                    try:
                        st = path.stat()
                    except OSError:
                        continue
                    tid = self._tunnel_id(name)
                    if tid and tid not in active and now - st.st_mtime > self.orphan_seconds:
                        if held is None:
                            held = self.open_files()
                        try:
                            if str(path.resolve()) not in held:
                                path.unlink()
                                deleted += 1
                                continue
                        except OSError:
                            pass
                    if is_log and _allocated_bytes(st) > limit:
                        self._trim(path)
                        trimmed += 1
        if trimmed or deleted:
            logger.info(f"[logs] sweep: trimmed {trimmed}, removed {deleted} dead-tunnel log(s)")
        return {"trimmed": trimmed, "deleted": deleted}

    # ---- thread -----------------------------------------------------------------------
    def _run(self) -> None:
        self._stop.wait(5.0)
        while not self._stop.is_set():
            try:
                self.sweep()
            except Exception as e:  # never let housekeeping take the node down
                logger.warning(f"[logs] sweep failed: {e}")
            self._stop.wait(self.interval)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="smite-log-janitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
