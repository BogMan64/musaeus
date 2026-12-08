#!/usr/bin/env bash
# Ask a second agent (opencode) to review, without letting it touch this tree.
#
#   C  It runs in its own worktree, so it cannot clobber a file you are editing.
#   A  It is called once, non-interactively: it advises, it does not act.
#   B  Its report is written down, because an unlogged conversation dies with
#      the session. It goes outside the repo by default: a review is advice
#      about a moment, and one committed file per run is the document creep
#      this repository already has. --out-dir docs/reviews when a finding is
#      worth keeping with the branch. Rules: docs/AGENT_COLLABORATION.md.
#
# The worktree holds the commit under review PLUS your uncommitted work --
# tracked changes, deletions and new files -- hung off --base rather than off
# HEAD, so a review of an older commit is not quietly a review of the newest.
# A worktree at HEAD alone would review the last commit while you look at
# something else, and would say so confidently.
#
# Usage:
#   scripts/agent_review.sh <slug> [task text...]
#   scripts/agent_review.sh --base HEAD~3 --model glm-failover/glm-5.2 \
#       dupes "does dupe_resolver still repath issues?"
#   scripts/agent_review.sh dupes --dry-run "does dupe_resolver still repath?"
# Options may come before or after the slug; `--` ends them, so task text
# that starts with a dash needs it.
#
# The slug names the findings file: letters, digits, dot, dash or underscore,
# at most 80 characters.
#
# Run it from inside the worktree you want reviewed: the repository is
# whichever one contains the current directory, not the script's own.
#
# Options:
#   --model M           opencode model id (default $OPENCODE_REVIEW_MODEL,
#                       else glm-failover/glm-5.2)
#   --base REF          commit to start from (default HEAD)
#   --out-dir DIR       findings directory (default <worktree-root>/findings;
#                       docs/reviews keeps a review with the branch; a
#                       relative path is taken from the repository root)
#   --worktree-root DIR where the throwaway worktree is made (default
#                       ~/.local/share/musaeus/agent-reviews); must resolve
#                       outside the repository
#   --keep              leave the worktree in place, for inspection
#   --dry-run           print the plan and the prompt, run nothing
#   -h, --help          this text
#
# Environment: REVIEW_TIMEOUT (seconds, default 600),
#              OPENCODE_REVIEW_MODEL, MUSAEUS_AGENT_REVIEWS.
#
# Exit: 0 the report was written -- including when the reviewer crashed, timed
# out or printed nothing, because the findings file then says exactly that.
# 2 misuse or opencode missing. 1 git failed.
#
# Not a pipeline component: nothing in musaeus/ may call it.
set -euo pipefail

MODEL="${OPENCODE_REVIEW_MODEL:-glm-failover/glm-5.2}"
BASE_REF="HEAD"
OUT_DIR=""
WT_ROOT="${MUSAEUS_AGENT_REVIEWS:-${XDG_DATA_HOME:-$HOME/.local/share}/musaeus/agent-reviews}"
KEEP=0
DRY_RUN=0

die() { printf 'agent_review: %s\n' "$1" >&2; exit "${2:-2}"; }

usage() { awk 'NR>1 && /^set -euo/{exit} NR>1{sub(/^# ?/,""); print}' "$0"; }

# Options are parsed wherever they appear, because a flag after the slug used
# to become task text: `dupes --dry-run "..."` ran a real, paid review.
POSITIONAL=()
while [ $# -gt 0 ]; do
    case "$1" in
        --model|--base|--out-dir|--worktree-root)
            [ $# -ge 2 ] || die "$1 needs a value"
            case "$2" in
                --*) die "$1 needs a value (got the option '$2')" ;;
            esac
            case "$1" in
                --model)         MODEL=$2 ;;
                --base)          BASE_REF=$2 ;;
                --out-dir)       OUT_DIR=$2 ;;
                --worktree-root) WT_ROOT=$2 ;;
            esac
            shift 2 ;;
        --keep)          KEEP=1; shift ;;
        --dry-run)       DRY_RUN=1; shift ;;
        -h|--help)       usage; exit 0 ;;
        --)              shift; POSITIONAL+=("$@"); break ;;
        -*)              die "unknown option: $1" ;;
        *)               POSITIONAL+=("$1"); shift ;;
    esac
done

SLUG="${POSITIONAL[0]:-}"
[ -n "$SLUG" ] || { usage; die "a slug is required"; }
# The slug names both the worktree directory and the findings file. Refuse
# anything that cannot be one short path component before a directory or a
# paid review exists: a separator breaks the findings write after the reviewer
# has run, an overlong name breaks `git worktree add` after mkdir.
case "$SLUG" in
    *[!A-Za-z0-9._-]*|.*)
        die "the slug must be letters, digits, dot, dash or underscore, and not start with a dot: '$SLUG'" ;;
esac
[ "${#SLUG}" -le 80 ] || die "the slug must be 80 characters or fewer: '$SLUG'"
TASK="${POSITIONAL[*]:1}"
[ -n "$TASK" ] || die "say what to review"

REPO=$(git rev-parse --show-toplevel 2>/dev/null) || die "not inside a git worktree"
BASE=$(git -C "$REPO" rev-parse --verify --quiet "${BASE_REF}^{commit}") \
    || die "cannot resolve ${BASE_REF} to a commit"

# The worktree root must be absolute and outside the repository: a relative
# one lands inside the checkout, where copying the untracked files over it
# makes tar read its own output. Compare resolved paths, or a symlink into
# the repository would pass a string check.
case "$WT_ROOT" in
    /*) ;;
    *)  WT_ROOT="$PWD/$WT_ROOT" ;;
esac
WT_ROOT=$(realpath -m -- "$WT_ROOT") \
    || die "cannot resolve the worktree root: $WT_ROOT" 1
REPO_REAL=$(realpath -m -- "$REPO") \
    || die "cannot resolve the repository path: $REPO" 1
case "$WT_ROOT/" in
    "$REPO_REAL"/*) die "the worktree root must be outside the repository: $WT_ROOT" ;;
esac
HEAD_SHA=$(git -C "$REPO" rev-parse --verify HEAD 2>/dev/null) \
    || die "this repository has no commit to review" 1

DIRTY=$(git -C "$REPO" status --porcelain -uall | wc -l | tr -d ' ')
STAMP=$(date +%Y-%m-%d-%H%M%S)
[ -n "$OUT_DIR" ] || OUT_DIR="$WT_ROOT/findings"
# A relative --out-dir is relative to the repository, not to the shell: the
# documented `--out-dir docs/reviews` must mean the repo's docs, even when
# the script is run from a subdirectory.
case "$OUT_DIR" in
    /*) ;;
    *)  OUT_DIR="$REPO/$OUT_DIR" ;;
esac
WT="$WT_ROOT/$(basename "$REPO")-review-${SLUG}-${STAMP}"
FINDINGS="$OUT_DIR/${STAMP}-${SLUG}.md"
REVIEWED="${BASE:0:12}"
if [ "$DIRTY" -eq 0 ]; then
    REVIEWED="${REVIEWED}, clean tree"
else
    REVIEWED="${REVIEWED} + ${DIRTY} uncommitted"
fi

# A base outside this branch is legal but means a whole-tree difference, not
# "the commits since the base". Say so where the reader will look for it.
if ! git -C "$REPO" merge-base --is-ancestor "$BASE" "$HEAD_SHA" 2>/dev/null; then
    printf 'agent_review: note: %s is not an ancestor of HEAD -- the diff is a whole-tree difference\n' \
        "$BASE_REF" >&2
    REVIEWED="${REVIEWED}, base not an ancestor"
fi

PROMPT=$(cat <<EOF
You are reviewing a change to MUSAEUS. You are NOT editing: do not modify,
create or delete any file. Another agent reads your output and makes any
change; anything you write to disk is thrown away with your worktree.

This tree is the working state under review: the base commit is ${BASE}. Diff
against it to see the change rather than reading the whole repository.

Read docs/REVIEW_BRIEF.md first and follow its reporting rules: two
locations, a concrete failing input, and whether you verified a finding by
running something or only by reading it. Write "unverified" rather than
implying you ran it.

Task: ${TASK}
EOF
)

if [ "$DRY_RUN" = 1 ]; then
    printf 'model    : %s\nbase     : %s (%s)\nworktree : %s\nfindings : %s\n--- prompt ---\n%s\n' \
        "$MODEL" "$BASE_REF" "$REVIEWED" "$WT" "$FINDINGS" "$PROMPT"
    exit 0
fi

# Built here and not earlier: --dry-run must create nothing in the repository.
# Missing reviewer is checked before the snapshot: the check used to sit
# after it, so a dirty tree plus `--base` wrote a commit that nothing refers
# to before exiting.
command -v opencode >/dev/null \
    || die "opencode is not on PATH (run with --dry-run to see the plan)"

# `git stash create` snapshots tracked changes and deletions without touching
# the working tree or the stash list; it cannot hold new files, so those are
# copied in afterwards. It also always hangs the snapshot off HEAD, and a
# clean tree gives no snapshot at all -- either way --base would be ignored
# and the commits the reviewer was asked about would be missing -- so the
# same tree is re-hung off the base. If no snapshot can be made, that is a
# failure, not a quietly older review.
if git -C "$REPO" diff --quiet && git -C "$REPO" diff --cached --quiet; then
    SNAP=""   # nothing tracked is modified; only new files may differ
else
    SNAP=$(git -C "$REPO" stash create 2>/dev/null) \
        || die "could not snapshot your uncommitted tracked changes" 1
    [ -n "$SNAP" ] || die "could not snapshot your uncommitted tracked changes" 1
fi

if [ "$BASE" != "$HEAD_SHA" ]; then
    SNAP_TREE=$(git -C "$REPO" rev-parse "${SNAP:-$HEAD_SHA}^{tree}") \
        || die "could not read the tree to review" 1
    SNAP=$(git -C "$REPO" -c user.name=agent-review \
        -c user.email=agent-review@localhost \
        commit-tree "$SNAP_TREE" -p "$BASE" \
        -m "agent-review: ${BASE_REF} plus the working tree") \
        || die "could not put the snapshot on ${BASE_REF}" 1
fi

# The one commit the reviewer is given: its own snapshot when one was made,
# otherwise the base itself (BASE == HEAD and nothing to re-parent).
REVIEW_COMMIT="${SNAP:-$BASE}"

[ ! -e "$WT" ] || die "a worktree already exists at $WT"
# Both directories exist before the worktree does, so a bad --out-dir fails
# while there is still nothing to clean up.
mkdir -p "$WT_ROOT" || die "cannot create the worktree root: $WT_ROOT" 1
mkdir -p "$OUT_DIR" || { rmdir "$WT_ROOT" 2>/dev/null || true
    die "cannot create the findings directory: $OUT_DIR" 1; }

git -C "$REPO" worktree add --detach --quiet "$WT" "$REVIEW_COMMIT" \
    || { rmdir "$OUT_DIR" "$WT" "$WT_ROOT" 2>/dev/null || true
         die "git worktree add failed: $WT" 1; }

LIST=$(mktemp) BODY=$(mktemp) LOG=$(mktemp)
cleanup() {
    rm -f "$LIST" "$BODY" "$LOG"
    if [ "$KEEP" = 1 ]; then
        printf 'worktree kept: %s\n' "$WT" >&2
    elif ! git -C "$REPO" worktree remove --force "$WT" 2>/dev/null; then
        # A worktree left behind is a few hundred megabytes nobody looks at.
        printf 'agent_review: WARNING: could not remove %s -- delete it by hand\n' "$WT" >&2
    fi
}
trap cleanup EXIT

git -C "$REPO" ls-files -z -o --exclude-standard >"$LIST"
[ ! -s "$LIST" ] || tar -C "$REPO" --null -T "$LIST" -cf - | tar -C "$WT" -xf -

STATUS=0
( cd "$WT" && timeout "${REVIEW_TIMEOUT:-600}" opencode run --model "$MODEL" "$PROMPT" ) \
    >"$BODY" 2>"$LOG" || STATUS=$?

# A reviewer that says nothing is a result worth recording: the local 3B model
# did exactly this on 2026-12-08, and an empty file would read as a clean one.
if [ "$STATUS" -ne 0 ] || [ ! -s "$BODY" ]; then
    {
        printf 'The reviewer produced no report.\n\n'
        printf 'exit status: %s' "$STATUS"
        [ "$STATUS" -ne 124 ] || printf ' (timed out after %ss)' "${REVIEW_TIMEOUT:-600}"
        printf '\n\n```\n'
        tail -n 40 "$LOG" 2>/dev/null || printf '(no stderr)\n'
        printf '```\n'
    } >"$BODY"
fi

if [ "$KEEP" = 1 ]; then KEPT=kept; else KEPT=removed; fi

{
    printf '# Agent review: %s\n\n' "$SLUG"
    printf '| | |\n|---|---|\n'
    printf '| Asked | %s |\n' "$STAMP"
    printf '| Model | `%s` |\n' "$MODEL"
    printf '| Reviewed | %s (`%s`) |\n' "$REVIEWED" "$BASE_REF"
    printf '| Reviewer exit | %s |\n' "$STATUS"
    printf '| Worktree | `%s` (%s) |\n' "$WT" "$KEPT"
    printf '\n## Task\n\n%s\n\n## Report\n\n' "$TASK"
    cat "$BODY"
    printf '\n'
} >"$FINDINGS"

printf '%s\n' "$FINDINGS"
exit 0
