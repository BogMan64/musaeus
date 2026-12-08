#!/usr/bin/env bash
# Ask a second agent (opencode) to review, without letting it touch this tree.
#
#   C  It runs in its own worktree, so it cannot clobber a file you are editing.
#   A  It is called once, non-interactively: it advises, it does not act.
#   B  Its report goes to docs/reviews/, because an unlogged conversation dies
#      with the session. The rules are in docs/AGENT_COLLABORATION.md.
#
# The worktree holds the commit under review PLUS your uncommitted work --
# tracked changes, deletions and new files. A worktree at HEAD alone would
# review the last commit while you look at something else, and would say so
# confidently.
#
# Usage:
#   scripts/agent_review.sh <slug> [task text...]
#   scripts/agent_review.sh --base HEAD~3 --model glm-failover/glm-5.2 \
#       dupes "does dupe_resolver still repath issues?"
#
# Options:
#   --model M           opencode model id (default $OPENCODE_REVIEW_MODEL,
#                       else glm-failover/glm-5.2)
#   --base REF          commit to start from (default HEAD)
#   --out-dir DIR       findings directory (default <repo>/docs/reviews)
#   --worktree-root DIR where the throwaway worktree is made (default
#                       ~/.local/share/musaeus/agent-reviews)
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

while [ $# -gt 0 ]; do
    case "$1" in
        --model)         MODEL="${2:?--model needs a value}"; shift 2 ;;
        --base)          BASE_REF="${2:?--base needs a value}"; shift 2 ;;
        --out-dir)       OUT_DIR="${2:?--out-dir needs a value}"; shift 2 ;;
        --worktree-root) WT_ROOT="${2:?--worktree-root needs a value}"; shift 2 ;;
        --keep)          KEEP=1; shift ;;
        --dry-run)       DRY_RUN=1; shift ;;
        -h|--help)       usage; exit 0 ;;
        --)              shift; break ;;
        -*)              die "unknown option: $1" ;;
        *)               break ;;
    esac
done

SLUG="${1:-}"
[ -n "$SLUG" ] || { usage; die "a slug is required"; }
shift || true
TASK="$*"
[ -n "$TASK" ] || die "say what to review"

REPO=$(git rev-parse --show-toplevel 2>/dev/null) || die "not inside a git worktree"
BASE=$(git -C "$REPO" rev-parse --verify --quiet "${BASE_REF}^{commit}") \
    || die "cannot resolve ${BASE_REF} to a commit"

# What the reviewer reads: the commit, plus whatever is not committed yet.
# `git stash create` snapshots tracked changes and deletions without touching
# the working tree or the stash list. It cannot hold new files, so those are
# copied in afterwards. If it cannot produce a snapshot, that is a failure,
# not a quietly older review.
if git -C "$REPO" diff --quiet && git -C "$REPO" diff --cached --quiet; then
    SNAP=""   # nothing tracked is modified; only new files may differ
else
    SNAP=$(git -C "$REPO" stash create 2>/dev/null) \
        || die "could not snapshot your uncommitted tracked changes" 1
    [ -n "$SNAP" ] || die "could not snapshot your uncommitted tracked changes" 1
fi

DIRTY=$(git -C "$REPO" status --porcelain -uall | wc -l | tr -d ' ')
STAMP=$(date +%Y-%m-%d-%H%M%S)
[ -n "$OUT_DIR" ] || OUT_DIR="$REPO/docs/reviews"
WT="$WT_ROOT/$(basename "$REPO")-review-${SLUG}-${STAMP}"
FINDINGS="$OUT_DIR/${STAMP}-${SLUG}.md"
REVIEWED="${BASE:0:12}"
if [ "$DIRTY" -eq 0 ]; then
    REVIEWED="${REVIEWED}, clean tree"
else
    REVIEWED="${REVIEWED} + ${DIRTY} uncommitted"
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

command -v opencode >/dev/null \
    || die "opencode is not on PATH (run with --dry-run to see the plan)"
[ ! -e "$WT" ] || die "a worktree already exists at $WT"
mkdir -p "$WT_ROOT" "$OUT_DIR"

git -C "$REPO" worktree add --detach --quiet "$WT" "${SNAP:-$BASE}" \
    || die "git worktree add failed" 1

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
