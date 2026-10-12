"""Synchronous SSH/SFTP helper built on paramiko, hardened for unreliable routes.

paramiko is blocking, so callers run these helpers inside ``asyncio.to_thread``.

The panel often sits in Iran and installs servers abroad. That route drops and
stalls TCP flows (a 15 s RTT and 40 % retransmits on a flow, while ping stays
clean), and a freshly upgraded server can need a while before it opens the next
SSH session. One long-lived SSH connection therefore dies in the middle of a job
("Timeout opening channel."), and re-running the job starts everything over. This
module copes with that:

* ``connect()`` retries network failures (never a wrong password: lockouts).
* A channel that cannot be opened, or a connection that died, is re-established
  and the (short) command is run again.
* Long commands run DETACHED on the target (``setsid nohup``, output to a file)
  and are polled with short commands. When the connection drops, the session
  reconnects and keeps polling: the command itself is never started twice and is
  not lost with the connection.
* Uploads go to ``<file>.part`` and resume from what already arrived, then the
  checksum is verified before the file is published.
"""
from __future__ import annotations

import base64
import hashlib
import os
import posixpath
import secrets
import shlex
import socket
import time
from typing import Callable, Optional, Tuple

try:
    import paramiko
except ImportError:  # pragma: no cover - keeps the panel bootable without the dep
    paramiko = None  # type: ignore[assignment]

OutputCallback = Callable[[str], None]
ProgressCallback = Callable[[int, int], None]

# Connection-level failures worth reconnecting for.
if paramiko is not None:
    _TRANSIENT: Tuple[type, ...] = (paramiko.SSHException, EOFError, OSError, socket.timeout)
else:  # pragma: no cover
    _TRANSIENT = (EOFError, OSError, socket.timeout)

UPLOAD_CHUNK = 256 * 1024
POLL_CHUNK = 256 * 1024
_MARK = b"@@SMITE@@"


class SSHError(Exception):
    """Raised when the SSH connection or an operation fails."""


class SSHAuthError(SSHError):
    """The server rejected the login. Never retried: repeated failures get the panel banned."""


class SSHSession:
    """A reusable SSH connection to a single target host that heals itself."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        port: int = 22,
        connect_timeout: float = 30.0,
        connect_attempts: int = 4,
        io_timeout: float = 120.0,
        on_retry: Optional[OutputCallback] = None,
        key_filename: Optional[str] = None,
        channel_timeout: float = 90.0,
        max_reconnects: int = 5,
        lost_contact_limit: float = 900.0,
        poll_interval: float = 3.0,
    ) -> None:
        self.host = host
        self.username = username
        self.password = password
        self.port = port
        self.connect_timeout = connect_timeout
        # Long routes (Iran -> abroad) lose or stall handshakes now and then: one failed
        # attempt must not fail a whole install, so connecting is retried.
        self.connect_attempts = max(1, connect_attempts)
        # An upload that makes no progress for this long is cut and resumed on a new connection.
        self.io_timeout = io_timeout
        self.on_retry = on_retry
        self.key_filename = key_filename
        # Opening a session channel can take ~25 s on a server that was just upgraded
        # (pam_systemd waits for a restarted logind/dbus): be patient before giving up.
        self.channel_timeout = channel_timeout
        self.max_reconnects = max(1, max_reconnects)
        # How long a detached command may stay unreachable before the job gives up.
        self.lost_contact_limit = lost_contact_limit
        self.poll_interval = poll_interval
        self._client: Optional["paramiko.SSHClient"] = None
        self._sftp: Optional["paramiko.SFTPClient"] = None

    # -- lifecycle ---------------------------------------------------------
    def _note(self, message: str) -> None:
        if self.on_retry:
            try:
                self.on_retry(message)
            except Exception:  # noqa: BLE001
                pass

    def connect(self, attempts: Optional[int] = None) -> None:
        if paramiko is None:
            raise SSHError(
                "The 'paramiko' package is not installed on the panel. "
                "Rebuild/update the panel (pip install -r requirements.txt) to use remote provisioning."
            )
        total = max(1, attempts or self.connect_attempts)
        for attempt in range(1, total + 1):
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                kwargs = dict(
                    port=self.port,
                    username=self.username,
                    timeout=self.connect_timeout,
                    banner_timeout=self.connect_timeout,
                    auth_timeout=self.connect_timeout,
                    allow_agent=False,
                    look_for_keys=False,
                )
                if self.key_filename:
                    kwargs["key_filename"] = self.key_filename
                else:
                    kwargs["password"] = self.password
                client.connect(self.host, **kwargs)
            except paramiko.AuthenticationException as exc:
                # Wrong password / root login refused: retrying only risks a fail2ban lockout.
                client.close()
                raise SSHAuthError(
                    f"SSH login to {self.host}:{self.port} as '{self.username}' was rejected "
                    f"(wrong password, or password login for this user is disabled): {exc}"
                ) from exc
            except Exception as exc:  # noqa: BLE001 - network trouble: try again
                client.close()
                if attempt < total:
                    delay = min(3 * attempt, 12)
                    self._note(
                        f"SSH connect attempt {attempt}/{total} to {self.host}:{self.port} failed "
                        f"({type(exc).__name__}: {exc}); retrying in {delay}s"
                    )
                    time.sleep(delay)
                    continue
                raise SSHError(
                    f"SSH connection to {self.host}:{self.port} failed after {total} attempts: "
                    f"{type(exc).__name__}: {exc}. The route to this server is unreliable right now; "
                    f"if the node software is already installed it may still register on its own."
                ) from exc
            else:
                transport = client.get_transport()
                if transport is not None:
                    # Keep NAT/firewall state alive during long quiet periods.
                    transport.set_keepalive(15)
                self._client = client
                return

    def close(self) -> None:
        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception:  # noqa: BLE001
                pass
            self._sftp = None
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    def reconnect(self, why: str = "") -> None:
        """Drop the current connection and open a fresh one."""
        if why:
            self._note(f"{why}; reconnecting to {self.host} ...")
        self.close()
        self.connect(attempts=2)

    def is_alive(self) -> bool:
        transport = self._client.get_transport() if self._client is not None else None
        return bool(transport is not None and transport.is_active())

    def __enter__(self) -> "SSHSession":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- commands ----------------------------------------------------------
    def run(
        self,
        command: str,
        timeout: float = 1800.0,
        on_output: Optional[OutputCallback] = None,
        get_pty: bool = False,
        detach: bool = False,
    ) -> tuple[int, str]:
        """Run a command, streaming combined stdout/stderr to ``on_output``.

        Returns ``(exit_code, combined_output)``. Raises :class:`SSHError` if the
        command does not finish within ``timeout`` seconds.

        ``detach=True`` is for long commands (installers, apt): they keep running on
        the target even if this connection dies, and are never started twice.
        """
        if self._client is None:
            raise SSHError("SSH session is not connected")
        if detach:
            return self._run_detached(command, timeout, on_output)
        return self._run_attached(command, timeout, on_output, get_pty)

    # ..... attached (short) commands .....
    def _run_attached(self, command, timeout, on_output, get_pty) -> tuple[int, str]:
        last: Optional[BaseException] = None
        for attempt in range(1, 4):
            try:
                if not self.is_alive():
                    raise EOFError("SSH connection is not active")
                return self._run_attached_once(command, timeout, on_output, get_pty)
            except SSHError:
                raise
            except _TRANSIENT as exc:
                last = exc
                if attempt == 3:
                    break
                self.reconnect(f"SSH command failed ({type(exc).__name__}: {exc}) (attempt {attempt}/3)")
        raise SSHError(f"SSH to {self.host} failed: {type(last).__name__}: {last}") from last

    def _run_attached_once(self, command, timeout, on_output, get_pty) -> tuple[int, str]:
        transport = self._client.get_transport()  # type: ignore[union-attr]
        channel = transport.open_session(timeout=self.channel_timeout)
        try:
            if get_pty:
                channel.get_pty()
            channel.settimeout(5.0)
            channel.set_combine_stderr(True)
            channel.exec_command(command)

            collected: list[str] = []
            buffer = b""
            deadline = time.time() + timeout
            timed_out = False

            def drain_ready() -> bool:
                nonlocal buffer
                got_data = False
                while channel.recv_ready():
                    chunk = channel.recv(65536)
                    if not chunk:
                        break
                    got_data = True
                    buffer += chunk
                    buffer = self._emit_lines(buffer, collected, on_output)
                return got_data

            while True:
                got_data = drain_ready()
                if channel.exit_status_ready() and not channel.recv_ready():
                    break
                if not transport.is_active():
                    raise EOFError("SSH connection lost while the command was running")
                if time.time() > deadline:
                    timed_out = True
                    break
                if not got_data:
                    time.sleep(0.05)

            if not timed_out:
                # Drain whatever is left until EOF (the process already exited).
                while True:
                    try:
                        chunk = channel.recv(65536)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    buffer += chunk
                    buffer = self._emit_lines(buffer, collected, on_output)

            if buffer:
                text = buffer.decode("utf-8", "replace")
                collected.append(text)
                if on_output:
                    on_output(text)

            if timed_out:
                raise SSHError(f"remote command timed out after {int(timeout)} seconds")

            exit_code = channel.recv_exit_status()
            return exit_code, "".join(collected)
        finally:
            try:
                channel.close()
            except Exception:  # noqa: BLE001
                pass

    # ..... detached (long) commands .....
    _JOBDIR = '"$HOME/.smite-jobs"'

    def _run_detached(self, command: str, timeout: float, on_output: Optional[OutputCallback]) -> tuple[int, str]:
        jid = f"smite-{int(time.time())}-{secrets.token_hex(3)}"
        b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
        d = self._JOBDIR
        # Idempotent start: the .started marker keeps a retried start (lost reply) from launching it twice.
        start = (
            f'D={d}; mkdir -p "$D"; '
            f'if [ ! -f "$D/{jid}.started" ]; then '
            f'printf %s {b64} | base64 -d > "$D/{jid}.sh" && touch "$D/{jid}.started" && '
            f'( setsid nohup bash -c \'bash "$0" > "$1" 2>&1 < /dev/null; echo $? > "$2.tmp"; mv "$2.tmp" "$2"\' '
            f'"$D/{jid}.sh" "$D/{jid}.log" "$D/{jid}.rc" > /dev/null 2>&1 < /dev/null & echo $! > "$D/{jid}.pid" ); '
            f'fi; echo SMITE_STARTED'
        )
        code, out = self._run_attached(start, 90.0, None, False)
        if "SMITE_STARTED" not in out:
            raise SSHError(f"could not start the remote command on {self.host} (exit {code}): {out.strip()[:200]}")

        started_at = time.time()
        deadline = started_at + timeout
        last_ok = time.time()
        offset = 0
        collected: list[str] = []
        buffer = b""
        failures = 0
        idle_dead = 0

        while True:
            if time.time() > deadline:
                self._kill_detached(jid)
                self._cleanup_detached(jid)
                raise SSHError(f"remote command timed out after {int(timeout)} seconds")
            try:
                head, chunk = self._poll_detached(jid, offset)
                last_ok = time.time()
                failures = 0
            except SSHAuthError:
                raise
            except (SSHError,) + _TRANSIENT as exc:
                failures += 1
                lost = time.time() - last_ok
                if lost > self.lost_contact_limit:
                    raise SSHError(
                        f"lost contact with {self.host} for {int(lost)}s while a command was running "
                        f"({type(exc).__name__}: {exc}). The command keeps running on the server "
                        f"(log: ~/.smite-jobs/{jid}.log)."
                    ) from exc
                if failures == 1 or failures % 5 == 0:
                    self._note(f"lost contact with {self.host} ({type(exc).__name__}: {exc}); "
                               f"the command keeps running there, reconnecting ...")
                try:
                    self.reconnect()
                except SSHAuthError:
                    raise
                except SSHError:
                    time.sleep(5.0)
                continue

            offset += len(chunk)
            buffer += chunk
            buffer = self._emit_lines(buffer, collected, on_output)

            rc = head.get("rc")
            if rc not in (None, ""):
                if len(chunk) >= POLL_CHUNK:
                    continue  # more output waiting, read it before finishing
                break
            # no exit status yet: make sure the job is not simply gone (killed / server rebooted)
            if head.get("alive") == "0" and head.get("started") == "1" and time.time() - started_at > 20:
                idle_dead += 1
                if idle_dead >= 3:
                    raise SSHError("the remote command ended without an exit status "
                                   "(it was killed or the server restarted)")
            else:
                idle_dead = 0
            if len(chunk) >= POLL_CHUNK:
                continue
            time.sleep(self.poll_interval)

        if buffer:
            text = buffer.decode("utf-8", "replace")
            collected.append(text)
            if on_output:
                on_output(text)
        self._cleanup_detached(jid)
        try:
            exit_code = int(str(rc).strip())
        except ValueError:
            exit_code = 1
        return exit_code, "".join(collected)

    def _poll_detached(self, jid: str, offset: int) -> tuple[dict, bytes]:
        d = self._JOBDIR
        cmd = (
            f'D={d}; rc=""; [ -f "$D/{jid}.rc" ] && rc=$(cat "$D/{jid}.rc"); '
            f'sz=$(wc -c < "$D/{jid}.log" 2>/dev/null | tr -d " "); '
            f'pid=""; [ -f "$D/{jid}.pid" ] && pid=$(cat "$D/{jid}.pid"); '
            f'alive=0; [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && alive=1; '
            f'st=0; [ -f "$D/{jid}.started" ] && st=1; '
            f'echo "{_MARK.decode()} rc=$rc size=${{sz:-0}} alive=$alive started=$st"; '
            f'tail -c +{offset + 1} "$D/{jid}.log" 2>/dev/null | head -c {POLL_CHUNK}'
        )
        data = self._exec_short(cmd, timeout=40.0, channel_timeout=40.0)
        pos = data.find(_MARK)
        if pos < 0:
            raise SSHError("unexpected reply while polling the remote command")
        nl = data.find(b"\n", pos)
        if nl < 0:
            raise SSHError("incomplete reply while polling the remote command")
        head_line = data[pos + len(_MARK):nl].decode("utf-8", "replace").strip()
        head = {}
        for part in head_line.split():
            if "=" in part:
                k, v = part.split("=", 1)
                head[k] = v
        return head, data[nl + 1:]

    def _exec_short(self, command: str, timeout: float, channel_timeout: float) -> bytes:
        """One short command on a fresh channel; raises on any transport problem (the caller reconnects)."""
        if not self.is_alive():
            raise EOFError("SSH connection is not active")
        transport = self._client.get_transport()  # type: ignore[union-attr]
        channel = transport.open_session(timeout=channel_timeout)
        try:
            channel.settimeout(5.0)
            channel.set_combine_stderr(True)
            channel.exec_command(command)
            data = b""
            deadline = time.time() + timeout
            while True:
                progressed = False
                while channel.recv_ready():
                    chunk = channel.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                    progressed = True
                if channel.exit_status_ready() and not channel.recv_ready():
                    break
                if not transport.is_active():
                    raise EOFError("SSH connection lost")
                if time.time() > deadline:
                    raise socket.timeout("no answer from the server in time")
                if not progressed:
                    time.sleep(0.05)
            while True:
                try:
                    chunk = channel.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
            return data
        finally:
            try:
                channel.close()
            except Exception:  # noqa: BLE001
                pass

    def _cleanup_detached(self, jid: str) -> None:
        d = self._JOBDIR
        try:
            self._exec_short(
                f'D={d}; rm -f "$D/{jid}".sh "$D/{jid}".log "$D/{jid}".rc "$D/{jid}".rc.tmp "$D/{jid}".pid "$D/{jid}".started',
                timeout=20.0, channel_timeout=20.0)
        except Exception:  # noqa: BLE001 - housekeeping only
            pass

    def _kill_detached(self, jid: str) -> None:
        d = self._JOBDIR
        try:
            self._exec_short(
                f'D={d}; p=$(cat "$D/{jid}.pid" 2>/dev/null); [ -n "$p" ] && '
                f'{{ kill -TERM -- -$p 2>/dev/null; sleep 2; kill -KILL -- -$p 2>/dev/null; }}; true',
                timeout=20.0, channel_timeout=20.0)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _emit_lines(buffer: bytes, collected: list[str], on_output: Optional[OutputCallback]) -> bytes:
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            text = line.decode("utf-8", "replace")
            collected.append(text + "\n")
            if on_output:
                on_output(text)
        return buffer

    # -- file transfer -----------------------------------------------------
    def _ensure_sftp(self) -> "paramiko.SFTPClient":
        if self._client is None:
            raise SSHError("SSH session is not connected")
        if self._sftp is None:
            self._sftp = self._client.open_sftp()
        return self._sftp

    def put_file(self, local_path: str, remote_path: str, progress: Optional[ProgressCallback] = None) -> int:
        """Upload a local file, resuming after connection drops; returns the size in bytes.

        The data goes to ``<remote>.part``; after a drop the upload continues from the size
        that reached the server, and the file is only published once its SHA-256 matches.
        """
        total = os.path.getsize(local_path)
        sha = hashlib.sha256()
        with open(local_path, "rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                sha.update(block)
        local_sha = sha.hexdigest()
        part = remote_path + ".part"
        best = -1
        stalled = 0
        last_exc: Optional[BaseException] = None

        for attempt in range(1, 41):
            try:
                sftp = self._ensure_sftp()
                self._mkdir_p(posixpath.dirname(remote_path))
                sftp.get_channel().settimeout(self.io_timeout)  # no progress for this long -> cut, resume
                try:
                    done = sftp.stat(part).st_size or 0
                except IOError:
                    done = 0
                if done > total:
                    done = 0
                if done < total:
                    if attempt > 1:
                        self._note(f"upload of {posixpath.basename(remote_path)} resumes at "
                                   f"{done // (1024 * 1024)} of {total // (1024 * 1024)} MB")
                    with open(local_path, "rb") as lf:
                        lf.seek(done)
                        with sftp.open(part, "r+" if done else "wb") as rf:
                            rf.set_pipelined(True)
                            if done:
                                rf.seek(done)
                            sent = done
                            while sent < total:
                                data = lf.read(UPLOAD_CHUNK)
                                if not data:
                                    break
                                rf.write(data)
                                sent += len(data)
                                if progress:
                                    progress(sent, total)
                size = sftp.stat(part).st_size or 0
                if size != total:
                    raise IOError(f"uploaded size {size} != {total}")
                code, out = self._run_attached(f"sha256sum {shlex.quote(part)} 2>/dev/null | cut -d' ' -f1",
                                               180.0, None, False)
                remote_sha = out.strip().splitlines()[-1].strip() if out.strip() else ""
                if code == 0 and remote_sha and remote_sha != local_sha:
                    self._note("uploaded file is corrupt (checksum mismatch); starting the upload again")
                    try:
                        sftp.remove(part)
                    except IOError:
                        pass
                    continue
                try:
                    sftp.posix_rename(part, remote_path)
                except IOError:
                    try:
                        sftp.remove(remote_path)
                    except IOError:
                        pass
                    sftp.rename(part, remote_path)
                return total
            except SSHAuthError:
                raise
            except (SSHError,) + _TRANSIENT + (IOError,) as exc:
                last_exc = exc
                got = 0
                try:
                    got = self._ensure_sftp().stat(part).st_size or 0
                except Exception:  # noqa: BLE001
                    pass
                if got > best:
                    best, stalled = got, 0
                else:
                    stalled += 1
                if stalled >= 6:
                    break
                self._note(f"upload interrupted ({type(exc).__name__}: {exc}); reconnecting to resume")
                try:
                    self.reconnect()
                except SSHAuthError:
                    raise
                except SSHError as exc2:
                    last_exc = exc2
                    time.sleep(5.0)
        raise SSHError(f"Failed to upload {local_path} -> {remote_path}: {type(last_exc).__name__}: {last_exc}") from last_exc

    def put_text(self, content: str, remote_path: str, mode: int = 0o644) -> None:
        """Write text content to a remote file."""
        last_exc: Optional[BaseException] = None
        for attempt in range(1, 4):
            try:
                sftp = self._ensure_sftp()
                self._mkdir_p(posixpath.dirname(remote_path))
                with sftp.open(remote_path, "w") as fh:
                    fh.write(content)
                sftp.chmod(remote_path, mode)
                return
            except SSHAuthError:
                raise
            except (SSHError,) + _TRANSIENT + (IOError,) as exc:
                last_exc = exc
                if attempt == 3:
                    break
                try:
                    self.reconnect(f"writing {remote_path} failed ({type(exc).__name__}: {exc})")
                except SSHAuthError:
                    raise
                except SSHError as exc2:
                    last_exc = exc2
        raise SSHError(f"Failed to write {remote_path}: {type(last_exc).__name__}: {last_exc}") from last_exc

    def _mkdir_p(self, remote_dir: str) -> None:
        if not remote_dir or remote_dir in ("/", "."):
            return
        sftp = self._ensure_sftp()
        parts = remote_dir.strip("/").split("/")
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else f"/{part}"
            try:
                sftp.stat(current)
            except IOError:
                try:
                    sftp.mkdir(current)
                except IOError:
                    # Race or permission issue; let later operations surface it.
                    pass
