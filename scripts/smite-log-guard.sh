#!/bin/bash
# smite-log-guard.sh - keeps Smite node logs from ever filling the disk.
#
#   bash smite-log-guard.sh              install (or update) the guard and clean once, right now
#   bash smite-log-guard.sh --run-once   only clean now, install nothing
#   bash smite-log-guard.sh --status     disk, biggest logs, and whether the guard is installed
#   bash smite-log-guard.sh --uninstall  remove the guard again
#
# What it does
#   * every hour (systemd timer, or /etc/cron.d when there is no systemd) it
#       - deletes logs of tunnels that no longer run (older than ORPHAN_DAYS, no process has
#         them open) and
#       - shrinks every other log above MAX_MB IN PLACE: the last KEEP_KB stay in <file>.old,
#         the live file is emptied. The writing process keeps running; nothing is stopped,
#         restarted or signalled, so a tunnel never notices.
#     When the disk is more than 90% full the limit drops to 5 MB.
#   * caps journald at 300 MB.
#
# It works on a disk that is 100% full: the first thing it does is free space, using only
# tmpfs for its own files. If copying this file to the server fails because the disk is
# full, put it on tmpfs instead:
#       scp smite-log-guard.sh root@SERVER:/dev/shm/ && ssh root@SERVER bash /dev/shm/smite-log-guard.sh
#
# Tuning: create /etc/default/smite-trim-logs with any of
#       MAX_MB=50  KEEP_KB=2048  ORPHAN_DAYS=7  SMITE_LOG_DIRS="/etc/smite-node /var/log/smite-node"
set -u

MODE=install
case "${1:-}" in
  --run-once)  MODE=once ;;
  --status)    MODE=status ;;
  --uninstall) MODE=uninstall ;;
  ""|--install) MODE=install ;;
  -h|--help)   sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "unknown option: $1 (try --help)"; exit 2 ;;
esac

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo bash $0)"; exit 1; }

BIN=/usr/local/sbin/smite-trim-logs
UNIT=smite-trim-logs
say() { echo "[smite-log-guard] $*"; }

# ---------------------------------------------------------------- status / uninstall
if [ "$MODE" = status ]; then
  echo "== disk";            df -h / | tail -1
  echo "== biggest Smite logs"
  find /etc/smite-node /var/log/smite-node /var/log/smite-node-update.log -type f \( -name '*.log' -o -name '*.log.old' \) \
    -printf '%b %p\n' 2>/dev/null | sort -rn | head -8 | awk '{printf "%8.1f MB  %s\n", $1*512/1048576, $2}'
  echo "== guard"
  [ -x "$BIN" ] && echo "script:  $BIN" || echo "script:  NOT installed"
  if [ -d /run/systemd/system ]; then
    echo "timer:   $(systemctl is-active $UNIT.timer 2>/dev/null) / $(systemctl is-enabled $UNIT.timer 2>/dev/null)"
    systemctl list-timers $UNIT.timer --no-pager 2>/dev/null | sed -n '1,2p'
  else
    [ -f /etc/cron.d/$UNIT ] && echo "cron:    /etc/cron.d/$UNIT" || echo "cron:    NOT installed"
  fi
  exit 0
fi

if [ "$MODE" = uninstall ]; then
  if [ -d /run/systemd/system ]; then
    systemctl disable --now $UNIT.timer >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/$UNIT.service /etc/systemd/system/$UNIT.timer
    systemctl daemon-reload >/dev/null 2>&1 || true
  fi
  rm -f /etc/cron.d/$UNIT "$BIN" /etc/systemd/journald.conf.d/smite.conf
  say "removed (the journald cap needs 'systemctl restart systemd-journald' to lift)"
  exit 0
fi

# ---------------------------------------------------------------- the cleaner itself
# Written to tmpfs first so it can run before anything touches a full disk.
TMPD=/dev/shm; [ -d "$TMPD" ] && [ -w "$TMPD" ] || TMPD=/run; [ -w "$TMPD" ] || TMPD=/tmp
T="$TMPD/smite-trim-logs.$$"
trap 'rm -f "$T"' EXIT

cat > "$T" <<'TRIM'
#!/bin/bash
# Installed by smite-log-guard.sh. Shrinks oversized Smite logs and removes the logs of dead tunnels.
MAX_MB=${MAX_MB:-50}
KEEP_KB=${KEEP_KB:-2048}
ORPHAN_DAYS=${ORPHAN_DAYS:-7}
DIRS=${SMITE_LOG_DIRS:-"/etc/smite-node /var/log/smite-node"}
FILES=${SMITE_LOG_FILES:-"/var/log/smite-node-update.log"}
[ -f /etc/default/smite-trim-logs ] && . /etc/default/smite-trim-logs
say() { echo "[smite-trim-logs] $*"; logger -t smite-trim-logs "$*" 2>/dev/null || true; }

used=$(df --output=pcent / 2>/dev/null | tail -1 | tr -dc '0-9')
[ "${used:-0}" -ge 90 ] && { MAX_MB=5; say "disk is ${used}% full: limit lowered to ${MAX_MB} MB"; }

is_open() {   # does any process hold this file open?
  find /proc/[0-9]*/fd -lname "$(readlink -f -- "$1")" 2>/dev/null | grep -q .
}

shrink() {    # keep the tail, empty the live file in place
  local f=$1 real
  real=$(( $(stat -c %b -- "$f" 2>/dev/null || echo 0) * 512 ))     # real disk use (sparse-safe)
  if [ "$real" -gt $(( MAX_MB * 1048576 )) ]; then
    tail -c $(( KEEP_KB * 1024 )) -- "$f" > "$f.old" 2>/dev/null || true
    truncate -s 0 -- "$f" && say "trimmed $f (was $(( real / 1048576 )) MB)"
  fi
}

# 1) leftovers of tunnels that are gone - deleting these first also makes room for step 2
for d in $DIRS; do
  [ -d "$d" ] || continue
  find "$d" -type f \( -name '*.log' -o -name '*.log.old' \) -mtime +"$ORPHAN_DAYS" -print0 2>/dev/null |
  while IFS= read -r -d '' f; do
    is_open "$f" || { rm -f -- "$f" && say "deleted dead log $f"; }
  done
done

# 2) live logs that grew too large
for d in $DIRS; do
  [ -d "$d" ] || continue
  find "$d" -type f -name '*.log' -print0 2>/dev/null |
  while IFS= read -r -d '' f; do shrink "$f"; done
done
for f in $FILES; do [ -f "$f" ] && shrink "$f"; done
exit 0
TRIM

bash -n "$T" || { say "internal error: cleaner does not parse"; exit 1; }

say "cleaning now ..."
bash "$T"
[ "$MODE" = once ] && { df -h / | tail -1; exit 0; }

# ---------------------------------------------------------------- install
install -m 0755 "$T" "$BIN" || { say "could not write $BIN (disk still full?) - run again after freeing space"; exit 1; }

if [ -d /run/systemd/system ]; then
  cat > /etc/systemd/system/$UNIT.service <<'UNITEOF'
[Unit]
Description=Keep Smite node logs from filling the disk

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/smite-trim-logs
Nice=19
IOSchedulingClass=idle
UNITEOF
  cat > /etc/systemd/system/$UNIT.timer <<'UNITEOF'
[Unit]
Description=Hourly Smite log guard

[Timer]
OnBootSec=2min
OnUnitActiveSec=1h

[Install]
WantedBy=timers.target
UNITEOF
  systemctl daemon-reload
  systemctl enable --now $UNIT.timer >/dev/null 2>&1 && say "systemd timer enabled (hourly)"
  # journald: bounded as well
  install -d /etc/systemd/journald.conf.d
  printf '[Journal]\nSystemMaxUse=300M\n' > /etc/systemd/journald.conf.d/smite.conf
  journalctl --vacuum-size=300M >/dev/null 2>&1 || true
  systemctl restart systemd-journald >/dev/null 2>&1 || true
else
  printf '7 * * * * root %s >/dev/null 2>&1\n' "$BIN" > /etc/cron.d/$UNIT
  chmod 644 /etc/cron.d/$UNIT
  command -v cron >/dev/null 2>&1 || command -v crond >/dev/null 2>&1 || say "WARNING: no cron daemon found - install cron for the hourly run"
  say "cron job installed (every hour at :07)"
fi

echo
bash "$0" --status
