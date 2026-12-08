#!/usr/bin/env bash
# Ask a second agent (opencode) to review, without letting it touch this tree.
#
# Three rules, and why each exists:
#
#   C  The reviewer runs in its OWN git worktree at the commit you name. It
#      cannot clobber a file being edited here, and anything it writes dies
#      with that worktree when the run ends.
#   A  It is invoked as a command, one shot. Its stdout is the only thing that
#      comes back: it advises, it does not act.
#   B  That advice is written to docs/reviews/<date>-<slug>.md -- the record
#      the editing agent reads before changing anything. A conversation
#      between two agents is unlogged and dies with the session; a file does
#      not.
#
# Usage:
#   scripts/agent_review.sh <slug> [task text...]
#   scripts/agent_review.sh --model glm-failover/glm-5.2 --base HEAD~3 \
#       dupes "does dupe_resolver still repath issues?"
#
# Options:
#   --model M        opencode model id (default: $OPENCODE_REVIEW_MODEL, else
#                    glm-failover/glm-5.2 -- change it to whatever you trust)
#   --base REF       commit to review (default: HEAD)
#   --out-dir DIR    where the findings file goes (default: <repo>/docs/reviews)
#   --worktree-root  where the throwaway worktree is made
#                    (default: ~/.local/share/musaeus/agent-reviews)
#   --keep           leave the worktree in place (for inspecting what it did)
#   --dry-run        print the prompt and the paths, run nothing
#   -h | --help      this text
#
# Exit: 0 review recorded (even if the reviewer had nothing to say; the file
# then says so), 2 misuse or opencode missing, 1 git failure.
#
# NOT a pipeline component. Nothing in musaeus/ may call this: the pipeline's
# only AI use is one HTTP request (musaeus/freebuff_api.py) and it must stay
# that way. This is a tool for working ON the project, not part of it.
set -euo pipefail

MODEL="${OPENCODE_REVIEW_MODEL:-glm-failover/glm-5.2}"
BASE_REF="HEAD"
OUT_DIR=""
WORKTREE_ROOT="${MUSAEUS_AGENT_REVIEWS:-${XDG_DATA_HOME:-$HOME/.local/share}/musaeus/agent-reviews}"
KEEP=0
DRY_RUN=0

die() { printf 'agent_review: %s\n' "$1" >&2; exit "${2:-2}"; }

usage() { sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
    case "$1" in
        --model)         MODEL="${2:?--model needs a value}"; shift 2 ;;
        --base)          BASE_REF="${2:?--base needs a value}"; shift 2 ;;
        --out-dir)       OUT_DIR="${2:?--out-dir needs a value}"; shift 2 ;;
        --worktree-root) WORKTREE_ROOT="${2:?--worktree-root needs a value}"; shift 2 ;;
        --keep)          KEEP=1; shift ;;
        --dry-run)       DRY_RUN=1; shift ;;
        -h|--help)       usage; exit 0 ;;
        --)              shift; break ;;
        -*)              die "unknown option: $1" ;;
        *)               break ;;
    esac
done

SLUG="${1:-}"
[ -n "$SLUG" ] || { usage; die "a slug is required, e.g. dupe-repath"; }
shift || true
TASK="$*"
[ -n "$TASK" ] || die "say what to review, e.g. \"check the repath ordering\""

command -v git >/dev/null || die "git is not on PATH"
REPO=$(git rev-parse --show-toplevel 2>/dev/null) || die "not inside a git worktree"
BASE=$(git -C "$REPO" rev-parse --verify --quiet "${BASE_REF}^{commit}") \
    || die "cannot resolve ${BASE_REF} to a commit"

STAMP=$(date +%Y-%m-%d-%H%M)
[ -n "$OUT_DIR" ] || OUT_DIR="$REPO/docs/reviews"
REPO_NAME=$(basename "$REPO")
WT="$WORKTREE_ROOT/${REPO_NAME}-review-${SLUG}-${STAMP}"
FINDINGS="$OUT_DIR/${STAMP}-${SLUG}.md"

PROMPT=$(cat <<EOF
You are reviewing a change to MUSAEUS. You are NOT editing: do not modify,
create or delete any file. Another agent reads your output and makes any
change; anything you write to disk is thrown away with your worktree.

Read docs/REVIEW_BRIEF.md first and follow its reporting rules: two
locations, a concrete failing input, and whether you verified a finding by
running something or only by reading it. Write "unverified" rather than
implying you ran it.

Task: ${TASK}
EOF
)

if [ "$DRY_RUN" = 1 ]; then
    printf 'model     : %s\nbase      : %s (%s)\nworktree  : %s\nfindings  : %s\n--- prompt ---\n%s\n' \
        "$MODEL" "$BASE_REF" "$BASE" "$WT" "$FINDINGS" "$PROMPT"
    exit 0
fi

command -v opencode >/dev/null \
    || die "opencode is not on PATH. Install it, or run with --dry-run to see the plan."

[ ! -e "$WT" ] || die "a worktree already exists at $WT -- remove it or use another slug"
mkdir -p "$WORKTREE_ROOT" "$OUT_DIR"

git -C "$REPO" worktree add --detach --quiet "$WT" "$BASE" \
    || die "git worktree add failed" 1

cleanup() {
    if [ "$KEEP" = 1 ]; then
        printf 'worktree kept: %s\n' "$WT" >&2
    else
        git -C "$REPO" worktree remove --force "$WT" 2>/dev/null || true
        git -C "$REPO" worktree prune 2>/dev/null || true
    fi
}
trap cleanup EXIT

BODY=$(mktemp)
LOG=$(mktemp)
trap 'rm -f "$BODY" "$LOG"; cleanup' EXIT

STATUS=0
( cd "$WT" && opencode run --model "$MODEL" "$PROMPT" ) >"$BODY" 2>"$LOG" || STATUS=$?

# The reviewer producing nothing is a result, not an error to paper over: the
# local 3B model did exactly this on 2026-12-08 (empty output, HTTP 500). The
# record must say so rather than looking like a clean review.
if [ "$STATUS" -ne 0 ] || [ ! -s "$BODY" ]; then
    {
        printf 'The reviewer produced no report.\n\n'
        printf 'exit status: %s\n\n' "$STATUS"
        printf '```\n'
        tail -n 40 "$LOG" 2>/dev/null || printf '(no stderr)\n'
        printf '```\n'
    } >"$BODY"
fi

{
    printf '# Agent review: %s\n\n' "$SLUG"
    printf '| | |\n|---|---|\n'
    printf '| Asked | %s |\n' "$STAMP"
    printf '| Model | `%s` |\n' "$MODEL"
    printf '| Base | `%s` (%s) |\n' "$BASE_REF" "${BASE:0:12}"
    printf '| Reviewer exit | %s |\n' "$STATUS"
    printf '| Reviewer worktree | `%s` (%s) |\n' "$WT" \
        "$([ "$KEEP" = 1 ] && printf kept || printf removed)"
    printf '\n## Task\n\n%s\n\n## Report\n\n' "$TASK"
    cat "$BODY"
    printf '\n'
} >"$FINDINGS"

printf '%s\n' "$FINDINGS"

# A reviewer that crashed is worth noticing, but the finding above is still
# written: the next reader must be able to tell the two apart.
[ "$STATUS" -eq 0 ] || exit 0
