"""The reviewer must always get the commits since the base, plus the tree.

`scripts/agent_review.sh --base <old>` built its snapshot with `git stash
create`, which always parents the snapshot on HEAD, and skipped the snapshot
entirely when the tree was clean. Either way the reviewer was handed HEAD's
tree while the findings header named the base.

These tests pin the snapshot's parent and the header for a clean tree, a
dirty tree, a staged-only change, a deletion, and a base that is HEAD itself;
and that a slug which cannot name a file is refused before anything exists.
The stub reads the base out of the prompt it is handed, so the assertions are
about what the reviewer was told and given, not about a variable the test set.
"""

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "agent_review.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None,
    reason="the harness needs bash and git",
)

# Reports what the reviewer was actually given. `parents:` is empty for a
# commit with no parent and holds the base's sha for a snapshot built on it.
# (grep -oE, not cut: GNU cut prints the whole line when the delimiter is
# absent, which made a root commit look like it was its own parent. The
# extraction is deliberately not a Python-style bracket regex: semgrep
# rejects those outside musaeus/brackets.py, test stubs included.)
STUB = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    base=$(printf '%s' "${@: -1}" |
        grep -oE 'base commit is [0-9a-f]{40}' | grep -oE '[0-9a-f]{40}')
    echo "prompt base: $base"
    case "${@: -1}" in
        *"untracked, and"*) echo "prompt warns: untracked" ;;
    esac
    echo "head: $(git rev-parse HEAD)"
    echo "parents:$(git rev-list --parents -n1 HEAD | sed 's/^[^ ]*//')"
    echo "commits since base: $(git rev-list --count "$base"..HEAD)"
    echo "diff vs base:"
    git diff --name-status "$base" | sort
    echo "untracked:"
    git ls-files -o --exclude-standard | sort
    """
)


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def repo(tmp_path):
    """Two commits; one tracked file modified and one new file at the end."""
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    (path / "base.txt").write_text("first\n", encoding="utf-8")
    (path / "b.txt").write_text("deletable\n", encoding="utf-8")
    git(path, "add", "base.txt", "b.txt")
    git(path, "commit", "-qm", "the base")
    base = git(path, "rev-parse", "HEAD").stdout.strip()

    (path / "later.txt").write_text("committed after the base\n", encoding="utf-8")
    git(path, "add", "later.txt")
    git(path, "commit", "-qm", "later work")
    head = git(path, "rev-parse", "HEAD").stdout.strip()

    (path / "base.txt").write_text("first\nuncommitted\n", encoding="utf-8")
    (path / "untracked.txt").write_text("new\n", encoding="utf-8")
    return path, base, head


def run_harness(repo, tmp_path, base=None, want_stderr=False):
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "opencode"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    env["REVIEW_TIMEOUT"] = "60"

    args = ["bash", str(SCRIPT)]
    if base is not None:
        args += ["--base", base]
    args += [
        "--out-dir",
        str(tmp_path / "findings"),
        "snap",
        "what does the reviewer actually see?",
    ]

    done = subprocess.run(
        args,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    findings = Path(done.stdout.strip())
    assert findings.is_file(), done.stdout
    body = findings.read_text(encoding="utf-8")
    if want_stderr:
        return body, done.stderr
    return body


def diff_section(report):
    return report.split("diff vs base:", 1)[1].split("untracked:", 1)[0]


def untracked_section(report):
    return report.split("untracked:", 1)[1]


def test_a_failed_findings_rename_leaves_no_truncated_report(tmp_path, repo):
    """Temp plus rename: a crash must not leave a half-written review."""
    path, base, _ = repo
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "opencode").write_text(STUB, encoding="utf-8")
    (bin_dir / "opencode").chmod(0o755)
    (bin_dir / "mv").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    (bin_dir / "mv").chmod(0o755)
    out = tmp_path / "findings"

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", str(out), "mv", "x"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 1, (done.stdout, done.stderr)
    assert "cannot move the findings file" in done.stderr
    assert not list(out.glob("*.md")), "a partial findings file was left"
    assert not list(out.glob("*.tmp*")), "the temp report was left"


def test_a_failed_mktemp_removes_the_worktree(tmp_path, repo):
    """The trap is armed before the temp files, or a broken mktemp leaks it."""
    path, base, _ = repo
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "opencode").write_text(STUB, encoding="utf-8")
    (bin_dir / "opencode").chmod(0o755)
    (bin_dir / "mktemp").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    (bin_dir / "mktemp").chmod(0o755)
    root = tmp_path / "worktrees"

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(root)
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", str(tmp_path / "findings"), "mt", "x"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 1, (done.stdout, done.stderr)
    assert "cannot create a temporary file" in done.stderr
    assert not root.exists() or not list(root.iterdir()), "the worktree was left behind"


def test_a_reviewer_that_writes_to_the_main_tree_is_reported(tmp_path, repo):
    """The worktree is not a sandbox; the run must at least say so.

    The stub reaches the main repository through the worktree's common git
    dir, exactly as a reviewer could, and appends to a tracked file.
    """
    path, base, _ = repo
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "opencode"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        "main=$(git rev-parse --path-format=absolute --git-common-dir)\n"
        "main=${main%/.git}\n"
        'echo tampered >> "$main/base.txt"\n'
        "echo done\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    env["REVIEW_TIMEOUT"] = "60"
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", str(tmp_path / "findings"), "w", "x"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    body = Path(done.stdout.strip()).read_text(encoding="utf-8")
    assert "Repository changed" in body, "a write to the main tree was not recorded"
    assert "changed the repository" in done.stderr, "no warning reached the reader"
    assert (path / "base.txt").read_text(encoding="utf-8").endswith("tampered\n")


def test_a_reviewer_that_edits_an_ignored_root_file_is_reported(tmp_path, repo):
    """AGENTS.md is ignored, so status and the untracked walk cannot see it.

    It is also the reviewer's own rules file: an edit to it is the one write
    the harness must not miss. Only the named-file hash covers it.
    """
    path, base, _ = repo
    exclude = path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("AGENTS.md\n", encoding="utf-8")
    agents = path / "AGENTS.md"
    agents.write_text("the rules\n", encoding="utf-8")

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "opencode"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        "main=$(git rev-parse --path-format=absolute --git-common-dir)\n"
        "main=${main%/.git}\n"
        'echo tampered >> "$main/AGENTS.md"\n'
        "echo done\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    env["REVIEW_TIMEOUT"] = "60"
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", str(tmp_path / "findings"), "ig", "x"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    body = Path(done.stdout.strip()).read_text(encoding="utf-8")
    assert "Repository changed" in body, "an ignored rules file was edited invisibly"
    assert agents.read_text(encoding="utf-8").endswith("tampered\n")


def test_the_prompt_names_untracked_new_files(tmp_path, repo):
    """`git diff <base>` cannot show a file that was never tracked.

    A review of a new module is the normal case, so the prompt must say how
    to find those files instead of leaving the reviewer with a diff that
    silently omits them.
    """
    path, base, _ = repo
    report = run_harness(path, tmp_path, base)

    assert "prompt warns: untracked" in report, "the prompt never mentions untracked files"
    assert "Repository changed" not in report, "a normal review was flagged as tampering"


def test_a_failed_worktree_add_keeps_a_pre_existing_out_dir(tmp_path, repo):
    """Cleanup removes only what this run created.

    An empty `docs/reviews` is still someone's directory; a failed review
    must not delete it. `rmdir` on an existing empty directory would.
    """
    path, base, _ = repo
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "opencode").write_text(STUB, encoding="utf-8")
    (bin_dir / "opencode").chmod(0o755)
    real_git = shutil.which("git")
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "-C" ] && [ "${3:-}" = "worktree" ] && [ "${4:-}" = "add" ]; then\n'
        '    echo "forced failure" >&2\n'
        "    exit 1\n"
        "fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    out = tmp_path / "findings"
    out.mkdir()  # pre-existing and empty: not this run's to remove

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", str(out), "slot", "x"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 1, (done.stdout, done.stderr)
    assert "git worktree add failed" in done.stderr
    assert out.is_dir(), "a failed run removed a directory it did not create"
    assert not (tmp_path / "worktrees").exists(), "the worktree root this run made was left"


def test_dirty_snapshot_hangs_off_the_base_not_head(tmp_path, repo):
    path, base, _ = repo
    report = run_harness(path, tmp_path, base)

    assert f"prompt base: {base}" in report, "the prompt did not name the resolved base"
    assert f"| Reviewed | {base[:12]}" in report, "the header did not name the resolved base"
    assert f"parents: {base}" in report, "the snapshot was parented on HEAD, not the base"
    assert "commits since base: 1" in report, "the snapshot is the only commit above the base"


def test_dirty_snapshot_carries_the_working_tree(tmp_path, repo):
    path, base, _ = repo
    report = run_harness(path, tmp_path, base)

    diff = diff_section(report)
    assert "base.txt" in diff, "the uncommitted change to a tracked file was lost"
    assert "later.txt" in diff, "committed work between base and HEAD was lost"
    assert "untracked.txt" in untracked_section(report), "the new file was not copied in"


def test_a_staged_only_change_is_snapshotted(tmp_path, repo):
    path, base, _ = repo
    git(path, "add", "base.txt")  # index differs, worktree equals the index

    report = run_harness(path, tmp_path, base)

    assert "base.txt" in diff_section(report), "a staged change was silently dropped"
    assert "uncommitted" in report, "the header should still call the tree dirty"


def test_a_deleted_tracked_file_stays_deleted(tmp_path, repo):
    path, base, _ = repo
    git(path, "rm", "-q", "b.txt")

    report = run_harness(path, tmp_path, base)

    assert "D\tb.txt" in diff_section(report), "the deletion did not reach the review tree"


def test_clean_tree_still_includes_the_commits_since_the_base(tmp_path, repo):
    path, base, _ = repo
    git(path, "checkout", "--", "base.txt")
    (path / "untracked.txt").unlink()

    report = run_harness(path, tmp_path, base)

    assert f"| Reviewed | {base[:12]}" in report, "the header did not name the base"
    assert f"parents: {base}" in report, "a clean tree was reviewed at the base, hiding later work"
    assert "commits since base: 1" in report, "the commits after the base were not in the tree"
    assert "later.txt" in diff_section(report), "the change under review was missing"
    assert "base.txt" not in diff_section(report), "a clean tree must not invent a modification"
    assert "clean tree" in report, "the findings header should still say the tree was clean"


@pytest.mark.parametrize(
    "slug, fragment",
    [
        ("a/b", "letters, digits"),
        ("..", "letters, digits"),
        (".", "letters, digits"),
        ("two words", "letters, digits"),
        ("x" * 120, "80 characters"),
    ],
)
def test_a_slug_that_cannot_name_a_file_is_refused_before_anything_exists(
    tmp_path, repo, slug, fragment
):
    path, _, _ = repo
    review_root = tmp_path / "reviews"
    env = dict(os.environ)
    env["MUSAEUS_AGENT_REVIEWS"] = str(review_root)

    # No --dry-run: this is the real path, and it must stop before mkdir,
    # before a worktree and before anything can be paid for.
    done = subprocess.run(
        ["bash", str(SCRIPT), slug, "x"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 2, (done.stdout, done.stderr)
    assert fragment in done.stderr
    assert "opencode" not in done.stderr, "the slug must be refused before other checks"
    assert not review_root.exists(), "a refused slug must create nothing"


def test_a_relative_out_dir_is_resolved_against_the_repository(tmp_path, repo):
    path, base, _ = repo
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "opencode"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    sub = path / "package" / "sub"
    sub.mkdir(parents=True)

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", "docs/reviews", "rel", "x"],
        cwd=sub,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    findings = Path(done.stdout.strip())
    assert findings.is_file(), done.stdout
    assert findings.parent == path / "docs" / "reviews", "resolved against the shell, not the repo"
    assert not (sub / "docs").exists(), "a stray tree was created under the working directory"


def test_a_flag_shaped_value_is_not_swallowed(tmp_path, repo):
    """`--model --dry-run` must not take the flag as a model and run a review."""
    path, base, _ = repo
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    marker = tmp_path / "reviewer-was-called"
    stub = stub_dir / "opencode"
    stub.write_text(f"#!/usr/bin/env bash\ntouch '{marker}'\necho hi\n", encoding="utf-8")
    stub.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    done = subprocess.run(
        ["bash", str(SCRIPT), "--model", "--dry-run", "slot", "task"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 2, done.stdout
    assert "needs a value" in done.stderr
    assert not marker.exists(), "the reviewer was called with '--dry-run' as its model"
    assert not (tmp_path / "worktrees").exists(), "a refused run created a directory"


def test_missing_opencode_is_caught_before_the_snapshot(tmp_path, repo):
    path, base, _ = repo
    before = git(path, "count-objects", "-v").stdout.splitlines()[0]
    # A PATH with the tools the script uses and no opencode. /usr/bin works
    # on a machine without opencode, but an opencode installed there would be
    # found and the test would run a real review instead.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in (
        "git",
        "bash",
        "sh",
        "realpath",
        "date",
        "wc",
        "tr",
        "sha256sum",
        "xargs",
        "awk",
        "grep",
        "sed",
        "dirname",
        "basename",
        "mktemp",
        "cat",
    ):
        found = shutil.which(name)
        if found:
            (bin_dir / name).symlink_to(found)
    env = dict(os.environ)
    env["PATH"] = str(bin_dir)
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")

    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "slot", "task"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    after = git(path, "count-objects", "-v").stdout.splitlines()[0]

    assert done.returncode == 2, done.stdout
    assert "opencode is not on PATH" in done.stderr
    assert after == before, "the run wrote a snapshot before noticing the reviewer was missing"


def test_an_out_dir_under_the_worktree_is_refused_before_anything_exists(tmp_path, repo):
    """A report written inside the worktree would be deleted with it.

    The run used to reach `git worktree add` (which failed because the
    pre-made directory was in the way); on success the report would have been
    written and then removed by cleanup. Refuse the path instead.
    """
    path, base, _ = repo
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "opencode"
    stub.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    stub.chmod(0o755)
    # Pin the timestamp so the dry run and the real run name one worktree.
    clock = bin_dir / "date"
    clock.write_text("#!/usr/bin/env bash\nprintf '2026-01-01-000000\\n'\n", encoding="utf-8")
    clock.chmod(0o755)
    wt_root = tmp_path / "worktrees"

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    plan = subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--base",
            base,
            "--worktree-root",
            str(wt_root),
            "--dry-run",
            "slot",
            "task",
        ],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert plan.returncode == 0, plan.stderr
    wt = Path(
        next(
            line.split(":", 1)[1].strip()
            for line in plan.stdout.splitlines()
            if line.startswith("worktree")
        )
    )

    done = subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--base",
            base,
            "--worktree-root",
            str(wt_root),
            "--out-dir",
            str(wt / "reports"),
            "slot",
            "task",
        ],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 2, (done.stdout, done.stderr)
    assert "outside the review worktree" in done.stderr
    assert not wt.exists(), "the refused run created the worktree"
    assert not wt_root.exists(), "the refused run created the worktree root"


def test_a_flag_after_the_slug_is_still_parsed(tmp_path, repo):
    """`dupes --dry-run "..."` must print the plan, not run a paid review."""
    path, base, _ = repo
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    marker = tmp_path / "reviewer-was-called"
    stub = stub_dir / "opencode"
    stub.write_text(f"#!/usr/bin/env bash\ntouch '{marker}'\necho hi\n", encoding="utf-8")
    stub.chmod(0o755)
    out = tmp_path / "findings"

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", str(out), "slot", "--dry-run", "task"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    assert "model" in done.stdout
    assert not marker.exists(), "the reviewer was called despite --dry-run"
    assert not out.exists() and not (tmp_path / "worktrees").exists(), (
        "a dry run created a directory"
    )


def test_a_missing_option_value_exits_two(tmp_path, repo):
    path, _, _ = repo
    for flag in ("--model", "--base", "--out-dir", "--worktree-root"):
        done = subprocess.run(
            ["bash", str(SCRIPT), flag],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=60,
        )

        assert done.returncode == 2, (flag, done.returncode)
        assert done.stderr.startswith("agent_review: "), (flag, done.stderr)
        assert f"{flag} needs a value" in done.stderr, (flag, done.stderr)


def test_a_worktree_root_inside_the_repository_is_refused(tmp_path, repo):
    path, base, _ = repo
    before = git(path, "worktree", "list").stdout

    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--worktree-root", str(path / "wt"), "slot", "x"],
        cwd=path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 2, done.stdout
    assert "outside the repository" in done.stderr
    assert git(path, "worktree", "list").stdout == before, "a worktree was registered anyway"


def test_a_symlinked_worktree_root_inside_the_repository_is_refused(tmp_path, repo):
    path, base, _ = repo
    link = tmp_path / "link"
    link.symlink_to(path, target_is_directory=True)
    before = git(path, "worktree", "list").stdout

    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--worktree-root", str(link / "wt"), "slot", "x"],
        cwd=path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 2, done.stdout
    assert "outside the repository" in done.stderr
    assert git(path, "worktree", "list").stdout == before, "a worktree was registered anyway"
    assert not (path / "wt").exists(), "the refused root was created through the symlink"


def test_an_out_dir_that_is_a_file_fails_before_a_worktree_exists(tmp_path, repo):
    path, base, _ = repo
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "opencode"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    blocker = tmp_path / "findings"
    blocker.write_text("not a directory\n", encoding="utf-8")
    before = git(path, "worktree", "list").stdout

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
    env["MUSAEUS_AGENT_REVIEWS"] = str(tmp_path / "worktrees")
    done = subprocess.run(
        ["bash", str(SCRIPT), "--base", base, "--out-dir", str(blocker), "slot", "x"],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 1, done.stdout
    assert "findings directory" in done.stderr
    assert git(path, "worktree", "list").stdout == before, "a worktree was registered anyway"


def test_dry_run_creates_nothing_in_the_repository(tmp_path, repo):
    path, base, _ = repo
    before = git(path, "count-objects", "-v").stdout

    done = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run", "--base", base, "dry", "show the plan"],
        cwd=path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    assert git(path, "count-objects", "-v").stdout == before, "--dry-run wrote objects"


def test_base_head_uses_the_stash_and_needs_no_extra_commit(tmp_path, repo):
    path, _, head = repo
    report = run_harness(path, tmp_path)  # no --base: HEAD

    # No count assertion here: `git stash create` writes a worktree commit and
    # an index commit, so rev-list counts two. The parent is the contract.
    assert f"prompt base: {head}" in report, "the prompt did not name HEAD"
    assert f"parents: {head}" in report, "the stash commit should sit directly on HEAD"
    assert "base.txt" in diff_section(report), "the uncommitted change was lost"
    assert "uncommitted" in report, "the findings header should mention the dirty tree"


def test_a_base_outside_the_branch_is_flagged_in_the_header(tmp_path, repo):
    path, _, head = repo
    git(path, "checkout", "-qb", "side", head)
    (path / "side.txt").write_text("side work\n", encoding="utf-8")
    git(path, "add", "side.txt")
    git(path, "commit", "-qm", "side work")
    side = git(path, "rev-parse", "HEAD").stdout.strip()
    git(path, "checkout", "-q", "-")

    report, err = run_harness(path, tmp_path, side, want_stderr=True)

    assert "base not an ancestor" in report, "a whole-tree diff was not labelled as one"
    assert "not an ancestor of HEAD" in err, "the warning was not printed for the reader"
