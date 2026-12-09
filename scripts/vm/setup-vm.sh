#!/usr/bin/env bash
# Build and boot a headless Debian 12 KVM guest for MUSAEUS trash tests.
# Host files only: the guest's disks live under $WORK. The real vault is not used.
# The guest is built from REPO, the checkout this script sits in, by default.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="${WORK:-$HOME/musaeus-vm}"
REPO="${REPO:-$(cd "$HERE/../.." && pwd)}"
BASE_URL="https://cloud.debian.org/images/cloud/bookworm/latest"
BASE_IMG="$WORK/debian-12-genericcloud-amd64.qcow2"
DISK="$WORK/disk.qcow2"
VAULT="$WORK/vault.qcow2"
SEED="$WORK/seed.iso"
KEY="$WORK/id_ed25519"
CONSOLE="$WORK/console.log"
PIDFILE="$WORK/qemu.pid"
SSH_PORT="${SSH_PORT:-2222}"
MEM="${MEM:-3072}"
CPUS="${CPUS:-2}"
DISK_GB="${DISK_GB:-16}"
VAULT_GB="${VAULT_GB:-4}"

log() { printf '\n== %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

ssh_run() {
  ssh -p "$SSH_PORT" -i "$KEY" \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o ConnectTimeout=10 -o LogLevel=ERROR \
    grey@127.0.0.1 "$@"
}

have_pid() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

stop_vm() {
  if have_pid; then
    log "Stopping the VM"
    kill "$(cat "$PIDFILE")" 2>/dev/null || true
    for _ in $(seq 1 50); do have_pid || break; sleep 0.2; done
    have_pid && kill -9 "$(cat "$PIDFILE")" 2>/dev/null || true
  fi
  rm -f "$PIDFILE"
}

accel_args() {
  if [[ -r /dev/kvm && -w /dev/kvm ]]; then
    ACCEL=(-enable-kvm -cpu host)
  else
    echo "WARNING: /dev/kvm is not usable; this will run slowly under TCG."
    ACCEL=(-accel tcg -cpu max)
  fi
}

install_deps() {
  local missing=()
  command -v qemu-system-x86_64 >/dev/null || missing+=(qemu-system-x86)
  command -v qemu-img >/dev/null || missing+=(qemu-utils)
  command -v cloud-localds >/dev/null || missing+=(cloud-image-utils)
  command -v curl >/dev/null || missing+=(curl)
  if ((${#missing[@]})); then
    log "Installing: ${missing[*]}"
    sudo apt-get update -qq
    sudo apt-get install -y "${missing[@]}"
  fi
}

fetch_base() {
  if [[ -f "$BASE_IMG" ]]; then return; fi
  log "Downloading the Debian 12 cloud image (about 350 MB)"
  curl -fL --retry 3 -o "$BASE_IMG" \
    "$BASE_URL/debian-12-genericcloud-amd64.qcow2"
  log "Checking the image's SHA-512"
  ( cd "$WORK"
    curl -fsSL "$BASE_URL/SHA512SUMS" \
      | grep ' debian-12-genericcloud-amd64.qcow2$' \
      | sha512sum -c - ) || { rm -f "$BASE_IMG"; die "image checksum failed"; }
}

make_key() {
  if [[ ! -f "$KEY" ]]; then
    log "Making an SSH key for the guest"
    ssh-keygen -q -t ed25519 -N '' -f "$KEY"
  fi
  chmod 600 "$KEY"
}

make_seed() {
  # Rewrite the seed every run. The old early return meant a changed
  # user-data (a package, a group) never reached an existing guest. A
  # running QEMU keeps the old ISO open; the new one is swapped in, so the
  # next boot reads it.
  local pub
  pub=$(cat "$KEY.pub")
  log "Writing the cloud-init seed"
  cat > "$WORK/user-data" <<EOF
#cloud-config
hostname: musaeus-test
manage_etc_hosts: true
ssh_pwauth: false
users:
  - name: grey
    gecos: Grey
    groups: [sudo, dialout]
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    ssh_authorized_keys:
      - $pub
package_update: true
packages:
  - python3
  - python3-venv
  - python3-pip
  - openssh-server
runcmd:
  - [ bash, -c, "blkid /dev/vdb >/dev/null 2>&1 || mkfs.ext4 -F /dev/vdb" ]
  - [ bash, -c, "mkdir -p /mnt/vault && (mountpoint -q /mnt/vault || mount /dev/vdb /mnt/vault) && chown grey:grey /mnt/vault" ]
  - [ bash, -c, "grep -q ' /mnt/vault ' /etc/fstab || echo '/dev/vdb /mnt/vault ext4 defaults,nofail 0 2' >> /etc/fstab" ]
  - [ systemctl, enable, --now, ssh ]
EOF
  # Hash the user-data: an unchanged seed keeps its instance-id, so cloud-init
  # does not reinstall packages on every boot. Any edit gets a new id.
  cat > "$WORK/meta-data" <<EOF
instance-id: musaeus-test-$(sha256sum "$WORK/user-data" | cut -c1-16)
local-hostname: musaeus-test
EOF
  # Write a new ISO beside the old one and swap it in: the running QEMU
  # keeps its open file, and the next boot reads the complete new seed.
  cloud-localds "$SEED.tmp" "$WORK/user-data" "$WORK/meta-data"
  mv -f "$SEED.tmp" "$SEED"
}

make_disks() {
  if [[ ! -f "$DISK" ]]; then
    log "Making the ${DISK_GB}G root disk and the ${VAULT_GB}G vault disk"
    qemu-img create -q -f qcow2 -F qcow2 -b "$BASE_IMG" "$DISK" "${DISK_GB}G"
  fi
  if [[ ! -f "$VAULT" ]]; then
    qemu-img create -q -f qcow2 "$VAULT" "${VAULT_GB}G"
  fi
}

start_vm() {
  if have_pid; then
    log "The VM is already running (pid $(cat "$PIDFILE"))"
    return
  fi
  [[ -f "$DISK" && -f "$VAULT" && -f "$SEED" ]] || die "run the setup first"
  accel_args
  log "Starting the VM (${MEM} MB, ${CPUS} CPUs, SSH on 127.0.0.1:${SSH_PORT})"
  qemu-system-x86_64 "${ACCEL[@]}" \
    -m "$MEM" -smp "$CPUS" \
    -drive file="$DISK",if=virtio,cache=none,aio=native \
    -drive file="$VAULT",if=virtio,cache=none,aio=native \
    -drive file="$SEED",format=raw,if=virtio,readonly=on \
    -netdev user,id=net0,hostfwd=tcp:127.0.0.1:${SSH_PORT}-:22 \
    -device virtio-net-pci,netdev=net0 \
    -display none -serial "file:$CONSOLE" \
    -daemonize -pidfile "$PIDFILE"
}

wait_ssh() {
  log "Waiting for the guest's SSH (the first boot takes a few minutes)"
  # A wall-clock deadline, not an attempt count: a hung SSH handshake cannot
  # stretch the wait far past five minutes, and a dead QEMU fails at once.
  local deadline=$((SECONDS + 300))
  while ((SECONDS < deadline)); do
    have_pid || die "the VM exited during boot; see $CONSOLE"
    if ssh_run true 2>/dev/null; then return; fi
    sleep 2
  done
  die "the guest did not answer on port ${SSH_PORT} within 5 minutes; see $CONSOLE"
}

copy_repo() {
  [[ -d "$REPO" ]] || die "repo not found: $REPO"
  local head
  head=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "no git")
  log "Copying this checkout into the guest: $REPO (git $head, working tree as it is now)"
  # The caches change while tar reads them (mypy, ruff, pytest), and a
  # changed file makes tar exit 1. With pipefail that ended the setup
  # before the install. The caches are not needed.
  #
  # Extract into a staging tree and swap only after tar succeeds. A failed
  # copy then leaves the guest's old tree in place; --start (the crash
  # test) still has a complete repo. A swap killed between its two moves
  # leaves the old tree at MUSAEUS.old; put it back before staging.
  ssh_run 'if [ ! -e ~/MUSAEUS ] && [ -e ~/MUSAEUS.old ]; then mv ~/MUSAEUS.old ~/MUSAEUS; fi; rm -rf ~/MUSAEUS.new && mkdir -p ~/MUSAEUS.new' \
    || die "cannot prepare the guest's staging directory"
  tar -C "$(dirname "$REPO")" \
    --exclude=.git --exclude=.venv --exclude=__pycache__ \
    --exclude=.pytest_cache --exclude=.mypy_cache --exclude=.ruff_cache \
    --exclude=.semgrep --exclude='*.pyc' \
    -czf - "$(basename "$REPO")" \
    | ssh -p "$SSH_PORT" -i "$KEY" \
        -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
        -o LogLevel=ERROR grey@127.0.0.1 'tar -xzf - -C ~/MUSAEUS.new' \
    || die "the repo copy failed; the guest's old tree is unchanged"
  # Keep the old tree until the complete new one is in place.
  ssh_run 'rm -rf ~/MUSAEUS.old && if [ -e ~/MUSAEUS ]; then mv ~/MUSAEUS ~/MUSAEUS.old; fi && mv ~/MUSAEUS.new/MUSAEUS ~/MUSAEUS && rm -rf ~/MUSAEUS.new ~/MUSAEUS.old' \
    || die "the repo copy is staged at ~/MUSAEUS.new/MUSAEUS, but the swap failed"
}

install_repo() {
  log "Waiting for cloud-init, then installing the repo in a venv"
  ssh_run 'sudo cloud-init status --wait >/dev/null 2>&1 || true'
  log "Creating the venv and installing the repo (this can take a minute)"
  ssh_run 'cd ~/MUSAEUS && python3 -m venv .venv && .venv/bin/pip -q install -e .' \
    || die "the repo install failed (see the pip error above)"
  data_home=$(ssh_run "~/MUSAEUS/.venv/bin/python -c 'from musaeus import trash; print(trash.data_home())'") \
    || die "the guest cannot import MUSAEUS from the venv"
  log "Guest MUSAEUS data home: $data_home"
}

bring_guest_up_to_date() {
  start_vm
  wait_ssh
  copy_repo
  install_repo
}

usage() {
  cat <<EOF
Build and boot a headless Debian 12 KVM guest for MUSAEUS trash tests.
  $0              build, boot, and install this checkout
  $0 --update     boot and install this checkout (run the first once)
  $0 --start      boot only
  $0 --stop       stop the guest
  $0 --status     show whether it runs
  $0 --reset      remove the guest disks and seed
EOF
}

status() {
  if have_pid; then
    echo "running, pid $(cat "$PIDFILE")"
    echo "ssh -p $SSH_PORT -i $KEY -o StrictHostKeyChecking=no grey@127.0.0.1"
  else
    echo "not running"
  fi
}

case "${1:-}" in
  --stop) stop_vm; exit 0 ;;
  --start) start_vm; wait_ssh; exit 0 ;;
  --update)
    # Start the guest if needed, then put THIS checkout in it. A test that
    # must run the code under review calls this, not --start: --start only
    # boots, and the guest keeps whatever copy the last setup left there.
    [[ -f "$KEY" ]] || die "the guest's SSH key is missing; run setup-vm.sh --reset"
    make_key
    bring_guest_up_to_date
    exit 0 ;;
  --status) status; exit 0 ;;
  --reset)
    stop_vm
    rm -f "$DISK" "$VAULT" "$SEED" "$CONSOLE"
    echo "The guest disks and seed are gone. The base image is kept."
    exit 0 ;;
  --help|-h)
    usage; exit 0 ;;
esac

install_deps
make_key
fetch_base
make_disks
make_seed
bring_guest_up_to_date

cat <<EOF

Ready.
  SSH:     ssh -p $SSH_PORT -i $KEY -o StrictHostKeyChecking=no grey@127.0.0.1
  Console: tail -f $CONSOLE
  Status:  $0 --status
  Stop:    $0 --stop
  Reset:   $0 --reset   (removes the guest disks)
EOF
