#!/usr/bin/env bash
# Worktrees for MUSAEUS: make one, remove one, and the monthly tidy.
#
#   C  A worktree is how two agents work at once without editing one file:
#      each gets its own checkout and `git merge` is the reconciliation
#      (docs/AGENT_COLLABORATION.md).
#   A  It is temporary. The branch is the work; the folder is a copy of the
#      tree that costs a few dozen megabytes and a row in every listing.
#   B  `prune` is safe by construction: a branch goes only when its commits are
#      already in main, and never while a worktree has it checked out. That is
#      stricter than `git branch -d`, which also asks the branch's upstream and
#      so refuses a branch that is merged here but not on origin.
#
# Usage:
#   scripts/wt.sh new fix/album-case           ../MUSAEUS-album-case, new branch
#   scripts/wt.sh new fix/album-case main      based on main (the default)
#   scripts/wt.sh rm album-case                refuses dirty or unmerged work
#   scripts/wt.sh rm album-case --force        discards uncommitted changes
#   scripts/wt.sh ls
#   scripts/wt.sh prune [--dry-run]
#
# The worktree is a sibling of this repository: <parent>/MUSAEUS-<topic>. The
# branch is <type>/<topic>, so the topic is the part after the slash.
#
# Exit: 0 done, 1 git failed, 2 misuse.
#
# Monthly: musaeus-worktree-hygiene.timer runs `prune` on the 1st at 04:00 and
# writes what it did to the user journal (`journalctl --user -u
# musaeus-worktree-hygiene`).
set -euo pipefail

die() { printf 'wt: %s\n' "$1" >&2; exit "${2:-2}"; }

usage() { awk 'NR>1 && /^set -euo/{exit} NR>1{sub(/^# ?/,""); print}' "$0"; }

REPO=$(git -C "$(dirname "$0")/.." rev-parse --show-toplevel 2>/dev/null) \
    || die "this script must live in a checkout of MUSAEUS" 1
PARENT=$(dirname "$REPO")
MAIN=main

checked_out() {
    git -C "$REPO" worktree list --porcelain \
        | awk '/^branch /{sub("refs/heads/", "", $2); print $2}'
}

cmd="${1:-}"
[ -n "$cmd" ] || { usage; exit 2; }
shift || true

case "$cmd" in
    new)
        BRANCH="${1:-}"
        BASE="${2:-$MAIN}"
        [ -n "$BRANCH" ] || die "new needs a branch name, e.g. fix/album-case"
        TOPIC="${BRANCH##*/}"
        [ "$TOPIC" != "$BRANCH" ] \
            || die "name the branch <type>/$TOPIC, so the folder says what it holds"
        WT="$PARENT/MUSAEUS-$TOPIC"
        [ ! -e "$WT" ] || die "$WT already exists"
        git -C "$REPO" rev-parse --verify --quiet "${BASE}^{commit}" >/dev/null \
            || die "no such base commit: $BASE" 1
        git -C "$REPO" show-ref --verify --quiet "refs/heads/$BRANCH" \
            && die "branch $BRANCH already exists: remove it with 'rm $TOPIC' first"
        git -C "$REPO" worktree add --quiet -b "$BRANCH" "$WT" "$BASE" \
            || die "git worktree add failed" 1
        printf '%s\n' "$WT"
        ;;
    rm)
        TARGET="${1:-}"
        FORCE="${2:-}"
        [ -n "$TARGET" ] || die "rm needs a topic, branch or path"
        if [ -d "$TARGET" ]; then
            WT=$(cd "$TARGET" && pwd)
        else
            WT="$PARENT/MUSAEUS-$(basename "$TARGET")"
        fi
        [ -d "$WT" ] || die "no worktree at $WT"
        [ "$WT" != "$REPO" ] || die "that is the main checkout"
        # `git worktree remove` refuses a dirty tree but not an unmerged branch:
        # it would drop the checkout and leave the commits reachable only by the
        # branch. Refuse here, before the folder goes.
        BRANCH=$(git -C "$WT" rev-parse --abbrev-ref HEAD 2>/dev/null || printf 'HEAD')
        if [ "$BRANCH" != "HEAD" ] \
            && ! git -C "$REPO" merge-base --is-ancestor \
                "refs/heads/$BRANCH" "refs/heads/$MAIN"; then
            [ "$FORCE" = "--force" ] \
                || die "$BRANCH has commits that are not in $MAIN; --force removes them"
        fi
        if [ "$FORCE" = "--force" ]; then
            git -C "$REPO" worktree remove --force "$WT" \
                || die "git worktree remove failed" 1
        else
            # No --force: git refuses a dirty tree, which is the point.
            git -C "$REPO" worktree remove "$WT" \
                || die "not removed: commit, move or --force its changes" 1
        fi
        git -C "$REPO" worktree prune
        printf 'removed %s\n' "$WT"
        ;;
    ls)
        git -C "$REPO" worktree list --porcelain | awk -v repo="$REPO" '
            /^worktree /{path=substr($0, 10)}
            /^branch /{
                sub("refs/heads/", "", $2)
                printf "%-34s %s%s\n", $2, path, (path == repo ? "  (main checkout)" : "")
            }
            /^detached/{printf "%-34s %s  (detached)\n", "-", path}
        '
        ;;
    prune)
        DRY=0
        [ "${1:-}" = "--dry-run" ] && DRY=1
        git -C "$REPO" worktree prune
        BUSY=$(checked_out | tr '\n' ' ')
        DELETED=0
        KEPT=0
        while read -r b; do
            [ -n "$b" ] || continue
            [ "$b" = "$MAIN" ] && continue
            case " $BUSY " in
                *" $b "*)
                    printf 'keep   %s: checked out in a worktree\n' "$b"
                    KEPT=$((KEPT + 1))
                    continue
                    ;;
            esac
            if git -C "$REPO" merge-base --is-ancestor "refs/heads/$b" "refs/heads/$MAIN"; then
                SHA=$(git -C "$REPO" rev-parse --short "refs/heads/$b")
                if [ "$DRY" = 1 ]; then
                    printf 'would delete %s (was %s)\n' "$b" "$SHA"
                else
                    git -C "$REPO" branch -D "$b" >/dev/null 2>&1 \
                        || die "could not delete $b" 1
                    printf 'deleted %s (was %s)\n' "$b" "$SHA"
                fi
                DELETED=$((DELETED + 1))
            else
                printf 'keep   %s: not merged into %s\n' "$b" "$MAIN"
                KEPT=$((KEPT + 1))
            fi
        done < <(git -C "$REPO" for-each-ref --format='%(refname:short)' refs/heads/)
        ACTION=$([ "$DRY" = 1 ] && echo "dry-run, would delete" || echo "deleted")
        printf '%s %s branch(es), %s kept, %s worktree(s)\n' \
            "$ACTION" "$DELETED" "$KEPT" \
            "$(git -C "$REPO" worktree list | wc -l | tr -d ' ')"
        ;;
    -h|--help|help)
        usage
        ;;
    *)
        usage
        die "unknown command: $cmd"
        ;;
esac
