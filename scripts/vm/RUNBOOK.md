# Power-cut proof for the trash fix

This shows that a cut during a cross-disk trash copy leaves the source file
safe, and that the next try cleans the stale record and part file.

Files: `setup-vm.sh` boots a headless Debian 12 guest. `crash-test.sh` kills
that guest during the copy. Both live in this folder. The real vault and the
real database are not used.

## What you need

- A Linux host with `/dev/kvm` (the script warns and runs slowly without it).
- This script, from a checkout of the repo. Run the commands from the repo root.
- About 4 GB free for the disks, plus the 350 MB Debian image (once).
- Internet on the first run, for the image and the guest packages.
- The repo to test: the checkout this script sits in. Set `REPO=` to use
  another copy. The guest's disks go to `$WORK`, by default `~/musaeus-vm`.

## Step 1: make the guest

```sh
scripts/vm/setup-vm.sh
```

The first boot takes a few minutes. Later runs reuse the disks and only
recopy the repo. If the guest is already running, this is safe to run again.

Pass looks like the end of the output:

```
== Guest MUSAEUS data home: <guest home>/.local/share

Ready.
  SSH:     ssh -p 2222 -i .../id_ed25519 ...
```

Useful: `--status`, `--stop`, `--start`, `--update` (copy this checkout
into the guest), `--reset`.

## Step 2: cut the power

```sh
scripts/vm/crash-test.sh
```

This copies the current checkout into the guest first, including any
uncommitted changes, so the proof tests the code you have now and not the
copy from an earlier setup. The setup prints the checkout path and its
commit. Then it makes
a 512 MB source file on the vault disk, and forces the move to the home
trash, so the copy crosses disks. It waits for the guest to print `COPYING`
on the serial console, then kills QEMU with `SIGKILL`. It boots the same
disks again and looks at the files.

Takes about 6 minutes: the checkout install is about a minute.

## A pass

```
  vault trash: /mnt/vault/.Trash-1000
  per-device trash: correct
Source hash before the cut: 3d20a7b4...
...
After the cut:
  source hash: 3d20a7b4...
  source: intact
  complete trash file: absent (good)
    absent (the directory entry was lost)
  stale .trashinfo: present (written and fsynced before the copy)

Running the same move again (the stale record and part must be cleaned)
  move completed after the cut: yes
  trashed copy: complete and identical
  records for this source after the retry: 1 (want 1)
```

All of these must hold:

1. `per-device trash: correct`.
2. `source: intact`, and both hashes are the same.
3. `complete trash file: absent (good)`.
4. `stale .trashinfo: present`.
5. `move completed after the cut: yes`.
6. `trashed copy: complete and identical`.
7. `records for this source after the retry: 1`.

## If you see "this is a finding"

Any line with `this is a finding` is a failure. Also a failure: the script
stops with `copy marker not seen`, or QEMU is still alive after the kill.

Look at `console-crash.log` (the console at the cut) and
`~/crash-copy.err` in the guest.

## Run it again

Run `crash-test.sh` again. It removes this test's own earlier trash records
first. To start from a fresh guest, run `setup-vm.sh --reset` first; that
deletes the guest disks.

After a hard kill, the next boot prints `EXT4-fs (vda1): recovery required`
and `FAT-fs (vda15): Volume was not properly unmounted`. That is expected
and not a finding.
