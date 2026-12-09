#!/usr/bin/env bash
# Cut the guest's power during a cross-disk trash copy, then look at the files.
# Run setup-vm.sh once first. Every run copies this checkout into the guest
# before the cut, so the proof tests the code under review. The guest is
# killed, not shut down, so the move stops at an arbitrary point. The guest's
# disks use cache=none.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="${WORK:-$HOME/musaeus-vm}"
SETUP="${SETUP:-$HERE/setup-vm.sh}"
SSH_PORT="${SSH_PORT:-2222}"
KEY="$WORK/id_ed25519"
CONSOLE="$WORK/console.log"
PIDFILE="$WORK/qemu.pid"
CRASH_CONSOLE="$WORK/console-crash.log"
TRASH='$HOME/.local/share/Trash'  # literal: the guest expands it

ssh_run() {
  ssh -p "$SSH_PORT" -i "$KEY" \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o ConnectTimeout=10 -o LogLevel=ERROR \
    grey@127.0.0.1 "$@"
}

[[ -x "$SETUP" ]] || { echo "run setup-vm.sh first" >&2; exit 1; }

echo "Copying the checkout under test into the guest"
"$SETUP" --update

# /dev/ttyS0 is owned by dialout; the test writes its marker there. The
# guest's user needs the group, or the marker write fails silently under nohup.
ssh_run 'sudo usermod -aG dialout grey'

echo "Writing the guest test"
ssh_run 'cat > ~/crash-copy.py' <<'PY'
import hashlib, os, sys, threading, time
from pathlib import Path
from musaeus import trash

src = Path("/mnt/vault/crash-source.bin")

if "--plan-root" in sys.argv:
    # No monkeypatch here: this is the real per-device rule for a vault file.
    print(trash.plan(src).root)
    sys.exit(0)

home = trash.trash_root()
# Force the home trash, on the root disk: the move then crosses disks and
# takes the copy path, the path a power cut can interrupt.
trash.trash_root_for = lambda path: home


def make_source():
    if not src.exists():
        os.system("dd if=/dev/urandom of=%s bs=1M count=512 status=none" % src)
    # Make the source durable before the copy, so the cut tests the move.
    os.sync()


def source_hash():
    h = hashlib.sha256()
    with open(src, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def clean_prior():
    # This file only. A completed earlier run must not make this one fail.
    for folder, pattern in (
        (home / "files", "crash-source*.bin*"),
        (home / "info", "crash-source*.bin.trashinfo"),
    ):
        if folder.is_dir():
            for old in folder.glob(pattern):
                old.unlink(missing_ok=True)


make_source()
if "--make-only" in sys.argv:
    print(source_hash())
    sys.exit(0)

if "--retry" in sys.argv:
    # The same move again: execute() must remove the stale record and part.
    target = trash.plan(src)
    print("retrying into", target.files_path)
    target.execute()
    print("RETRY_DONE")
    sys.exit(0)

clean_prior()
plan = trash.plan(src)
serial = open("/dev/ttyS0", "w", buffering=1)


def watch():
    while True:
        if plan.part_path.exists() and plan.part_path.stat().st_size > 0:
            print("COPYING", plan.part_path.stat().st_size, file=serial, flush=True)
            return
        time.sleep(0.02)


threading.Thread(target=watch, daemon=True).start()
plan.execute()
print("DONE", file=serial, flush=True)
PY

echo "Checking the vault trash plan"
plan_root=$(ssh_run '~/MUSAEUS/.venv/bin/python ~/crash-copy.py --plan-root' | tail -1)
echo "  vault trash: $plan_root"
if [[ "$plan_root" == "/mnt/vault/.Trash-1000" ]]; then
  echo "  per-device trash: correct"
else
  echo "  per-device trash: UNEXPECTED (this is a finding)"
fi

echo "Making the source and taking its hash"
before=$(ssh_run '~/MUSAEUS/.venv/bin/python ~/crash-copy.py --make-only' | tail -1)
echo "Source hash before the cut: $before"

echo "Starting the copy in the guest"
ssh_run 'nohup ~/MUSAEUS/.venv/bin/python ~/crash-copy.py >/dev/null 2>~/crash-copy.err &' || true

echo "Waiting for the copy to start"
for _ in $(seq 1 300); do
  if grep -q 'COPYING' "$CONSOLE" 2>/dev/null; then break; fi
  sleep 0.1
done
if ! grep -q 'COPYING' "$CONSOLE"; then
  echo "copy marker not seen; see $CONSOLE" >&2
  ssh_run 'cat ~/crash-copy.err 2>/dev/null' >&2 || true
  exit 1
fi

# Kill at the marker, not after a delay: a fast disk can finish a 512 MB
# copy in the delay, and the test would then see a complete file.
echo "Cutting the power (SIGKILL to QEMU)"
kill -9 "$(cat "$PIDFILE")"
for _ in $(seq 1 50); do
  kill -0 "$(cat "$PIDFILE")" 2>/dev/null || break
  sleep 0.1
done
if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "QEMU survived the SIGKILL (this is a finding)" >&2
  exit 1
fi
cp "$CONSOLE" "$CRASH_CONSOLE"

echo "Booting the same disks again"
"$SETUP" --start

after=$(ssh_run 'sha256sum /mnt/vault/crash-source.bin' | awk '{print $1}')
echo
echo "After the cut:"
echo "  source hash: $after"
if [[ "$before" == "$after" ]]; then
  echo "  source: intact"
else
  echo "  source: CHANGED (this is a finding)"
fi
if ssh_run "test ! -e $TRASH/files/crash-source.bin"; then
  echo "  complete trash file: absent (good)"
else
  echo "  complete trash file: PRESENT (this is a finding)"
fi
echo "  partial file:"
ssh_run "ls -l $TRASH/files/crash-source.bin.part 2>&1 || echo '    absent (the directory entry was lost)'"
if ssh_run "test -f $TRASH/info/crash-source.bin.trashinfo"; then
  echo "  stale .trashinfo: present (written and fsynced before the copy)"
else
  echo "  stale .trashinfo: absent (this is a finding)"
fi

echo
echo "Running the same move again (the stale record and part must be cleaned)"
ssh_run '~/MUSAEUS/.venv/bin/python ~/crash-copy.py --retry'
trashed=$(ssh_run "sha256sum $TRASH/files/crash-source.bin" | awk '{print $1}')
if ssh_run "test ! -e /mnt/vault/crash-source.bin && test -f $TRASH/files/crash-source.bin && test ! -e $TRASH/files/crash-source.bin.part"; then
  echo "  move completed after the cut: yes"
else
  echo "  move completed after the cut: NO (this is a finding)"
fi
if [[ "$trashed" == "$before" ]]; then
  echo "  trashed copy: complete and identical"
else
  echo "  trashed copy: DIFFERENT (this is a finding)"
fi
records=$(ssh_run "find $TRASH/info -maxdepth 1 -name 'crash-source*.bin.trashinfo' | wc -l" | tail -1)
echo "  records for this source after the retry: $records (want 1)"
ssh_run "ls -l $TRASH/files $TRASH/info"

echo
echo "The crash console is saved at $CRASH_CONSOLE"
