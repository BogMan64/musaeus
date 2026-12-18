#!/bin/sh
# Exercise an extracted package with an isolated HOME and disposable vault.
set -eu

package=${1:?Pass the .deb to test}
stage=$(mktemp -d "${TMPDIR:-/tmp}/musaeus-deb-smoke.XXXXXX")
trap 'rm -rf "$stage"' EXIT HUP INT TERM
mkdir -p "$stage/root" "$stage/home"
dpkg-deb --extract "$package" "$stage/root"

export HOME="$stage/home"
export MUSAEUS_VAULT_ROOT="$stage/new-user-vault"
export PYTHONPATH="$stage/root/usr/lib/musaeus"
# Away from any checkout, so Python imports the package (Codex review of #219).
cd "$stage"
case $(python3 -c 'import musaeus; print(musaeus.__file__)') in
  "$PYTHONPATH"/*) ;;
  *) echo "Imported musaeus from outside the package" >&2; exit 1 ;;
esac

python3 -m musaeus --help > "$stage/help.txt"
python3 -m musaeus --version > "$stage/version.txt"
python3 -m musaeus run --dry-run > "$stage/preview.txt"
test ! -e "$MUSAEUS_VAULT_ROOT"

# A missing vault must be refused without creating it.
if python3 -m musaeus run --safety-gate > "$stage/missing-vault.txt" 2>&1; then
  echo "A gated run unexpectedly proceeded" >&2
  exit 1
else
  result=$?
  test "$result" -eq 2 || { cat "$stage/missing-vault.txt" >&2; exit 1; }
fi
grep -q 'vault root does not exist' "$stage/missing-vault.txt"
test ! -e "$MUSAEUS_VAULT_ROOT"

# An existing vault must classify as canonical and be refused.
mkdir -p "$MUSAEUS_VAULT_ROOT"
if python3 -m musaeus run --safety-gate > "$stage/gated.txt" 2>&1; then
  echo "A gated run unexpectedly proceeded" >&2
  exit 1
else
  result=$?
  test "$result" -eq 2 || { cat "$stage/gated.txt" >&2; exit 1; }
fi
grep -q 'classification : canonical' "$stage/gated.txt"
printf 'Package smoke test passed: %s\n' "$package"
