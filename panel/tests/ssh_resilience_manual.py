"""Manual integration test for panel/app/provisioning/ssh_client.py against a real SSH server.

It injects the failures an unreliable route causes (dropped TCP connection in the middle of a long command and of an
upload, a channel that cannot be opened) and checks the session heals itself without running anything twice.

    cd panel && SSH_TEST_HOST=203.0.113.5 SSH_TEST_KEY=~/.ssh/id_ed25519 python tests/ssh_resilience_manual.py

Uses key login as root and leaves nothing behind (a few files in /tmp and ~/.smite-jobs, removed at the end).
"""
import hashlib
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import paramiko  # noqa: E402
from app.provisioning.ssh_client import SSHAuthError, SSHError, SSHSession  # noqa: E402

HOST = os.environ["SSH_TEST_HOST"]
KEY = os.path.expanduser(os.environ["SSH_TEST_KEY"])
notes: list = []


def session(**kw) -> SSHSession:
    s = SSHSession(HOST, "root", "", key_filename=KEY, on_retry=notes.append, poll_interval=1.0, **kw)
    s.connect()
    return s


def kill_tcp_later(s: SSHSession, delay: float) -> None:
    def _k():
        time.sleep(delay)
        try:
            s._client.get_transport().sock.close()  # the connection dies, like a stalled/dropped route
        except Exception as e:  # noqa: BLE001
            print("  (could not kill the socket:", e, ")")
    threading.Thread(target=_k, daemon=True).start()


def ok(msg: str) -> None:
    print("[OK ]", msg)


s = session()

# 1) attached command: output, stderr merged, exit status
code, out = s.run("echo hello; echo oops >&2; exit 3", timeout=30)
assert code == 3 and "hello" in out and "oops" in out, (code, out)
ok("attached command: exit status and merged stderr")

# 2) detached command: streaming, exit status, cleanup
lines: list = []
before = s.run('ls "$HOME/.smite-jobs" 2>/dev/null | wc -l')[1].strip()
code, out = s.run("for i in 1 2 3 4 5; do echo line$i; sleep 1; done; exit 7", timeout=60, on_output=lines.append, detach=True)
assert code == 7 and lines == [f"line{i}" for i in range(1, 6)], (code, lines)
left = s.run('ls "$HOME/.smite-jobs" 2>/dev/null | wc -l')[1].strip()
assert left == before, f"job files left behind: {before} -> {left}"
ok("detached command: lines streamed in order, exit status 7, job files cleaned up")

# 3) the connection dies in the middle of a detached command: it is neither lost nor started twice
marker = f"/tmp/smite_runs_{os.getpid()}"
cmd = f"echo run >> {marker}; for i in $(seq 1 12); do echo tick$i; sleep 1; done; echo finished"
lines = []
notes.clear()
kill_tcp_later(s, 4.0)
code, out = s.run(cmd, timeout=120, on_output=lines.append, detach=True)
assert code == 0 and lines == [f"tick{i}" for i in range(1, 13)] + ["finished"], lines
runs = s.run(f"wc -l < {marker}; rm -f {marker}")[1].strip()
assert runs == "1", f"the command ran {runs} times"
assert any("lost contact" in n for n in notes), notes
ok("connection killed mid-command: reconnected, all 13 lines exactly once, command ran once")

# 4) a channel that cannot be opened ("Timeout opening channel.") -> reconnect and retry
tr = s._client.get_transport()
orig = tr.open_session
calls = {"n": 0}


def flaky(*a, **kw):
    calls["n"] += 1
    if calls["n"] <= 2:
        raise paramiko.SSHException("Timeout opening channel.")
    return orig(*a, **kw)


tr.open_session = flaky
notes.clear()
code, out = s.run("echo after-flaky", timeout=30)
assert code == 0 and "after-flaky" in out, (code, out)
assert any("reconnecting" in n for n in notes), notes
ok("'Timeout opening channel.' twice: healed by reconnecting, command ran")

# 5) upload interrupted at ~30 %: resumes from what arrived, checksum verified, nothing left over
data = os.urandom(12 * 1024 * 1024)
sha = hashlib.sha256(data).hexdigest()
fd, local = tempfile.mkstemp()
os.write(fd, data)
os.close(fd)
state = {"killed": False}


def progress(sent: int, total: int) -> None:
    if not state["killed"] and sent > total * 0.3:
        state["killed"] = True
        s._client.get_transport().sock.close()


notes.clear()
size = s.put_file(local, "/tmp/smite_upload_test.bin", progress=progress)
remote_sha = s.run("sha256sum /tmp/smite_upload_test.bin | cut -d' ' -f1")[1].strip()
part = s.run("ls /tmp/smite_upload_test.bin.part 2>/dev/null | wc -l")[1].strip()
s.run("rm -f /tmp/smite_upload_test.bin /tmp/smite_upload_test.bin.part")
os.unlink(local)
assert size == len(data) and remote_sha == sha and part == "0", (size, remote_sha, sha, part)
assert any("resumes" in n for n in notes), notes
ok(f"upload cut at 30 %: resumed ({[n for n in notes if 'resumes' in n][0]}), sha256 verified, no .part left")

# 6) a long command that exceeds its timeout is killed on the server
notes.clear()
try:
    s.run("sleep 287", timeout=6, detach=True)
    raise AssertionError("no timeout raised")
except SSHError as e:
    assert "timed out" in str(e), e
time.sleep(1)
alive = s.run("pgrep -f 'sleep 287' | grep -v $$ | wc -l")[1].strip()
assert alive == "0", f"remote process still running: {alive}"
left_after = s.run('ls "$HOME/.smite-jobs" 2>/dev/null | wc -l')[1].strip()
assert left_after == before, f"job files left behind after a timeout: {before} -> {left_after}"
ok("timeout: SSHError raised, the remote process was killed and its files removed")

# 7) a wrong password is rejected at once and never retried
bad = SSHSession(HOST, "root", "definitely-wrong-password", on_retry=notes.append)
notes.clear()
try:
    bad.connect()
    raise AssertionError("login unexpectedly worked")
except SSHAuthError:
    assert not any("retrying" in n for n in notes), notes
ok("wrong password: SSHAuthError immediately, no retries")

s.close()
print("ALL OK")
