# Two agents, one repository

Grey runs a second coding agent (opencode) alongside the Freebuff one. Both
are competent and neither can see the other's working tree, so the danger is
not bad code — it is two editors on one file, and a half-applied change that
looks applied. This note is the rule that keeps them apart.

It is three rules. Two of them are mechanics and one is a contract.
CodeRabbit — which reviews pull requests, not worktrees — is the fourth tier,
under its own heading.

## C — the reviewer gets its own worktree

`scripts/agent_review.sh` creates a throwaway worktree outside the
repository, at the commit under review **with the uncommitted work copied in**:

```
~/.local/share/musaeus/agent-reviews/MUSAEUS-review-<slug>-<stamp>
```

The reviewer runs there. It is not handed the working tree being edited
here, and anything it writes inside that worktree is destroyed when the
worktree is removed at the end of the run (with `--keep`, it survives for
inspection). There is no lock to forget and no
coordination protocol to get wrong.

A worktree is separation, not a sandbox. A reviewer that writes to an
absolute path outside its worktree — including this repository — can still
do so. The harness hashes the repository's observable state (HEAD, status,
both diffs, untracked file contents, and the ignored files a reviewer could
edit to change its own rules: `AGENTS.md`, `settings.env`, `.env`,
`.git/config` and `.git/hooks/*`) before and after the reviewer, records a
**Repository changed** line in the findings, and prints a warning. It cannot
catch an edit that was reverted exactly, does not see a write outside the
repository, and does not stop the write; it makes a repository write
visible.

Copying the uncommitted work is not a convenience. A worktree at `HEAD`
alone shows the last commit, so a review of a dirty tree comes back
confident and about code that is not on screen — and nothing in the report
says so. `git stash create` supplies the tracked changes and deletions
without touching the working tree or the stash list; new files are copied
in on top, because a stash cannot hold them. If a snapshot cannot be made,
the script stops rather than reviewing an older tree.

Whenever the base is not `HEAD`, the snapshot is hung off the base, not off
`HEAD` — dirty or clean. `git stash create` always parents its commit on
`HEAD`, and a clean tree produces no snapshot at all, so `--base HEAD~3`
would otherwise review the newest tree while the report claimed an older
commit, and the commits it was asked about would be missing. With the
snapshot re-parented, `git diff <base>` inside the worktree is exactly the
change under review: the commits since the base, plus the working tree on
top. When the base is `HEAD`, nothing is re-parented and a clean tree is
reviewed in place.

A base that is not an ancestor of `HEAD` is allowed, but then the diff is a
whole-tree difference and not "the commits since" anything. The run says so
on stderr and in the findings header rather than letting the reviewer read it
as a change list.

`--keep` leaves the worktree in place when you want to see what it did.

## A — it is called as a command, not as a peer

`opencode run --model <id> "<prompt>"` is one shot and non-interactive. Its
stdout is the only thing that comes back. It advises; the editing agent acts.
That is what "submissive" means here — subordination by interface, not by
conversation. The worktree is the separation; the hash check is how a write
outside it stops being silent.

The prompt it is given says, before anything else: do not modify, create or
delete any file. That is a request. The worktree is the separation, and the
before/after hash is the record; neither is a sandbox.

## B — the advice lands in a file

Every run writes `~/.local/share/musaeus/agent-reviews/findings/<date>-<stamp>-<slug>.md`:

| field | why |
|---|---|
| model, base commit | the report is only meaningful for the code it saw |
| reviewer exit status | a crash and a clean review must not look alike |
| task | what was actually asked |
| report | the findings, verbatim |

A conversation between two agents is unlogged and dies with the session. A
file survives and is what the next reader — human or agent — reads before
changing anything.

It lives outside the repository on purpose. A review is advice about a
moment; one committed file per run would grow `docs/` the way
`docs/reconstruction/` already grew — 442 files across the 34 registered
checkouts, 13 of them in the main one. When a
finding deserves to live with the branch, copy it in deliberately:
`--out-dir docs/reviews`. `docs/REVIEW_BRIEF.md` is the brief, not the
record.

## CodeRabbit — the hourly tier

CodeRabbit reviews pull requests. There is no CLI for it on this machine and
none is needed: it is the PR-boundary reviewer, and `.coderabbit.yaml`
already sets the discipline the quota requires.

- `auto_incremental_review: false` — one review per pull request, not one per
  push. The plan allows one PR review per rolling hour, and a push made during
  a review supersedes that review and still spends the allowance.
- To look again after a fix: ask `@coderabbitai review`. Asking costs nothing
  when the allowance is there, and on this plan the opening review can be
  skipped for the limit, so ask for that too rather than assuming it ran.

So the order is: the author's own checks, opencode for the fast loop
(unlimited), then CodeRabbit once per PR. Finish the branch, push once, then
ask. Its findings go in the same findings directory — a review nobody wrote
down is a review that gets re-reported next week.

Six pull requests (#362–#367) merged on 2026-12-05, so the hourly allowance
samples; it was never going to gate every merge, and that is fine as long as
nobody treats a quiet PR as a reviewed one.

## Using it

```bash
scripts/agent_review.sh dupes "does dupe_resolver still repath issues?"
scripts/agent_review.sh --model glm-failover/glm-5.2 --base HEAD~3 \
    replay "check the repath order against docs/REVIEW_BRIEF.md"
scripts/agent_review.sh --dry-run anything "show me the plan first"
scripts/agent_review.sh --out-dir docs/reviews dupes "keep this one with the branch"
```

Set `OPENCODE_REVIEW_MODEL` to change the default model. The slug names the
findings file: letters, digits, dot, dash or underscore, at most 80
characters. Options may appear before or after the slug; `--` ends them, so
task text that starts with a dash needs it.

Run the script from inside the worktree you want reviewed: the repository is
whichever one contains the current directory. A relative `--out-dir` is taken
relative to that repository, so `--out-dir docs/reviews` means the repo's
`docs/reviews` from anywhere inside it. `--worktree-root` must resolve outside
the repository, or the review copy would be written into the tree it is
copying from.

## Where each agent's documents live

Neither agent should have to guess, and neither should copy the other's
text. These are the paths:

| what | opencode (the second agent) | Freebuff (the editing agent) |
|---|---|---|
| Grey's rules | `~/.config/opencode/rules.md`, auto-loaded via the `instructions` entry in `opencode.json` | the same file, read on purpose; it outranks this one |
| project conventions | `AGENTS.md` at the repo root (untracked) → `CLAUDE.md` | `CLAUDE.md` |
| this contract | `docs/AGENT_COLLABORATION.md` | `docs/AGENT_COLLABORATION.md` |
| what it produced | findings under `~/.local/share/musaeus/agent-reviews/findings/` | reads them and acts |
| custom agents, commands | `~/.config/opencode/agents/*.md`, `commands/*.md` | — |
| what was actually said | `~/.local/share/opencode/opencode.db` — SQLite, tables `session_v2`, `session_message`, `session_part`; read it, never write it | the findings file, which is the part kept on purpose |

Each file that carries rules points at the next rather than repeating it:
`AGENTS.md` → `CLAUDE.md` → `rules.md`. When the text of a rule is needed in
two places, that is the document creep this repository already has too much
of; a pointer cannot drift.

## What it does not do

- **It does not merge.** A review is advice; the edit and the commit stay
  with one agent in one worktree.
- **It does not stop the reviewer from being wrong.** It stops it from being
  wrong *in your files*.
- **It is not part of the pipeline.** Nothing in `musaeus/` may call it, and
  the pipeline makes no AI calls. A subprocess running an interactive coding
  agent would be a bad dependency. (A client for one model existed and was
  removed on 2026-12-17 because nothing used it; commit `e634cc9` keeps it.)
- **It cannot make a bad review good, only visible.** A reviewer that
  crashes, prints nothing or hangs (`REVIEW_TIMEOUT`, 600 s) is written into
  the findings file as such; a worktree it fails to remove prints a warning
  with the path. It cannot tell you a report is wrong but confident — that
  is still what the review brief is for.

## The real runs so far

On 2026-12-08 `opencode run` against the local Ollama model returned nothing
at all and logged HTTP 500 after 110 s (4k context, agent prompt overran it).
That run produced an empty findings file rather than a silent success, which
is the behaviour this script exists to guarantee.

The same day, `--model freellmapi/auto:coding` over the two S-01/S-02 fixes
produced a 2,840-byte report in about 70 seconds. It was plausible and named
the changed functions correctly, but it claimed the tests had been run
without showing any output, and it did not mark findings verified or read as
`docs/REVIEW_BRIEF.md` asks. Treat a report as advice until you have checked
its claims: the harness records what was said, not whether it was true.
