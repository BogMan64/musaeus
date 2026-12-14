"""strip_track.py removes the track number from a file's tags, and proves it.

Grey, 2026-11-27: "Strip them. and have tagger stop writting them back".

Every test here generates its own audio in tmp_path. No test reads or writes a
real music file, and every test that runs the CLI gives it its own vault under
tmp_path, because a --apply run places the masters lock there.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from mutagen.mp4 import MP4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import strip_track as st  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not available")


def _make_m4a(path: Path, *, track: int | None = None, title: str = "Rosanna") -> None:
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", "-c:a", "alac"]
    cmd += ["-metadata", f"title={title}"]
    if track is not None:
        cmd += ["-metadata", f"track={track}"]
    cmd += [str(path)]
    subprocess.run(cmd, check=True, capture_output=True)


def _audio_md5(path: Path) -> str:
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-c", "copy", "-f", "md5", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    return r.stdout.strip()


def _vault(tmp_path: Path, monkeypatch) -> Path:
    """Own vault + runs root, so no test can reach the real one."""
    monkeypatch.setenv("MUSAEUS_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("MUSAEUS_RUNS_ROOT", str(tmp_path / "RUNS"))
    return tmp_path / "vault"


def test_the_track_number_goes_and_the_audio_does_not(tmp_path):
    song = tmp_path / "song.m4a"
    _make_m4a(song, track=5)
    before = _audio_md5(song)

    assert st.strip_one(song, apply=True) is True

    tags = MP4(str(song)).tags
    assert "trkn" not in tags, "the track number is still there"
    assert tags["\xa9nam"] == ["Rosanna"], "the write changed more than the track number"
    assert _audio_md5(song) == before, "the audio bytes changed"


def test_the_disc_number_and_the_comment_are_left_alone(tmp_path):
    """The script's default is track only; disc and comment need --disc and
    --comment. `musaeus strip-tags` asks for all three (see
    test_the_musaeus_command_removes_all_three_tags_by_default). This guards
    the script's conservative default, not the command's all-three policy."""
    song = tmp_path / "song.m4a"
    _make_m4a(song, track=5)
    audio = MP4(str(song))
    audio.tags["disk"] = [(1, 2)]
    audio.tags["\xa9cmt"] = ["Keep me"]
    audio.save()

    assert st.strip_one(song, apply=True) is True

    tags = MP4(str(song)).tags
    assert "trkn" not in tags
    assert tags["disk"] == [(1, 2)]
    assert tags["\xa9cmt"] == ["Keep me"]


def test_a_dry_run_writes_nothing(tmp_path):
    song = tmp_path / "song.m4a"
    _make_m4a(song, track=7)
    before = song.stat().st_mtime_ns

    assert st.strip_one(song, apply=False) is True, "a dry run must still report the file"

    assert song.stat().st_mtime_ns == before, "a dry run rewrote the file"
    assert MP4(str(song)).tags["trkn"] == [(7, 0)]


def test_a_file_with_no_track_number_is_not_rewritten(tmp_path):
    song = tmp_path / "song.m4a"
    _make_m4a(song)
    before = song.stat().st_mtime_ns

    assert st.strip_one(song, apply=True) is False

    assert song.stat().st_mtime_ns == before, "an already-clean file was rewritten"


def test_undo_puts_the_number_back(tmp_path):
    song = tmp_path / "song.m4a"
    _make_m4a(song, track=361)
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        json.dumps({"path": str(song), "track": "361", "when": "2026-11-27T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    assert st.strip_one(song, apply=True) is True
    assert "trkn" not in MP4(str(song)).tags

    counts = st.undo(journal)

    assert counts["restored"] == 1
    assert MP4(str(song)).tags["trkn"] == [(361, 0)]


def test_the_cli_refuses_a_locked_archive_before_touching_anything(tmp_path, monkeypatch, capsys):
    """The ARCHIVE is chattr +i on purpose. The run must say how many files
    are locked and change nothing -- not stop on file one of 7,975."""
    root = _vault(tmp_path, monkeypatch)
    song = root / "song.m4a"
    song.parent.mkdir(parents=True)
    _make_m4a(song, track=3)
    before = song.stat().st_mtime_ns

    monkeypatch.setattr("musaeus.immutability.is_immutable", lambda p: True)
    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--root", str(root), "--apply"])

    assert st.main() == 2
    err = capsys.readouterr().err
    assert "NOT RUN" in err and "immutable" in err
    assert "sudo chattr -R -i" in err, "the run did not say how to unlock it"
    assert song.stat().st_mtime_ns == before, "a refused run still wrote"
    assert MP4(str(song)).tags["trkn"] == [(3, 0)]


def test_the_cli_apply_then_undo_end_to_end(tmp_path, monkeypatch, capsys):
    root = _vault(tmp_path, monkeypatch)
    numbered = root / "album" / "one.m4a"
    clean = root / "album" / "two.m4a"
    numbered.parent.mkdir(parents=True)
    _make_m4a(numbered, track=11)
    _make_m4a(clean)
    before = _audio_md5(numbered)
    journal = tmp_path / "journal.jsonl"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "strip_track.py",
            "--root",
            str(root),
            "--apply",
            "--journal",
            str(journal),
        ],
    )
    assert st.main() == 0
    out = capsys.readouterr().out
    assert "Audio files: 2" in out
    assert "With a track number: 1" in out
    assert "Track numbers removed: 1" in out
    assert "Not removed" not in out
    assert "trkn" not in MP4(str(numbered)).tags
    assert _audio_md5(numbered) == before
    assert [json.loads(line)["track"] for line in journal.read_text().splitlines()] == ["11"]

    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--undo", str(journal)])
    assert st.main() == 0
    assert MP4(str(numbered)).tags["trkn"] == [(11, 0)]


def test_the_cli_dry_run_needs_no_apply(tmp_path, monkeypatch, capsys):
    root = _vault(tmp_path, monkeypatch)
    song = root / "song.m4a"
    song.parent.mkdir(parents=True)
    _make_m4a(song, track=2)
    before = song.stat().st_mtime_ns

    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--root", str(root)])

    assert st.main() == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert song.stat().st_mtime_ns == before


def test_a_file_that_cannot_be_read_is_not_called_clean(tmp_path):
    """ "No track number" and "could not be read" are different answers.

    A corrupt file used to be read as None, counted as clean, and the run then
    reported a library it never examined. Grey's rule: say what was not
    checked.
    """
    bad = tmp_path / "broken.m4a"
    bad.write_bytes(b"this is not an mp4")

    with pytest.raises(st.Unreadable):
        st.read_track(bad)


def test_the_musaeus_command_removes_all_three_tags_by_default():
    """Grey, 2026-12-13: track, disc and comment are all old process tags.

    The command asks for all three; a bare script run still removes the track
    number only. Both parsers are built from the one declaration in
    `musaeus.strip_tags`, so a default cannot be changed on one side only.
    """
    from musaeus.cli import _build_parser
    from musaeus.strip_tags import COMMAND_FIELDS, SCRIPT_FIELDS, fields_from_args

    command = _build_parser().parse_args(["strip-tags", "--apply"])
    script = st.build_parser().parse_args([])

    assert fields_from_args(command) == COMMAND_FIELDS == ("track", "disc", "comment")
    assert fields_from_args(script) == SCRIPT_FIELDS == ("track",)


def test_one_declaration_sets_the_batch_and_refuses_zero_too():
    """The command used to declare its own copy of every option.

    `--limit 0` and `--max-strip 0` were valid there and refused by the script
    only after they were passed on. One declaration sets one batch size and
    one rule for both front doors.
    """
    from musaeus.cli import _build_parser

    command = _build_parser()
    script = st.build_parser()
    assert command.parse_args(["strip-tags"]).max_strip == 10
    assert script.parse_args([]).max_strip == 10

    for parser, argv in (
        (command, ["strip-tags", "--limit", "0"]),
        (script, ["--limit", "0"]),
        (command, ["strip-tags", "--max-strip", "0"]),
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2, f"{argv} was accepted"


def test_each_front_door_help_states_its_own_default(capsys):
    """A shared declaration must not make the help claim the wrong default."""
    from musaeus.cli import _build_parser

    with pytest.raises(SystemExit):
        _build_parser().parse_args(["strip-tags", "--help"])
    command_help = capsys.readouterr().out
    with pytest.raises(SystemExit):
        st.build_parser().parse_args(["--help"])
    script_help = capsys.readouterr().out

    for option in ("--apply", "--root", "--limit", "--max-strip", "--journal", "--undo"):
        assert option in command_help, f"the command's help hides {option}"
    assert "Remove old track, disc and comment tags" in " ".join(command_help.split())
    for option in ("--disc", "--comment"):
        # Already removed by the command: a flag there could only change nothing.
        assert option not in command_help, f"the command offers a no-op {option}"
        assert option in script_help, f"the script's help hides {option}"
    # argparse wraps the help text, so compare it as one line.
    assert "also remove the disc number (off by default)" in " ".join(script_help.split())


def test_the_musaeus_command_removes_all_three_then_undoes(tmp_path):
    """One real process: the command, all three tags, the journal, undo."""
    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=5)
    audio = MP4(str(song))
    audio.tags["disk"] = [(1, 2)]
    audio.tags["\xa9cmt"] = ["Dee"]
    audio.save()
    journal = tmp_path / "journal.jsonl"

    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(
        {
            "MUSAEUS_VAULT_ROOT": str(root),
            "MUSAEUS_RUNS_ROOT": str(tmp_path / "RUNS"),
            "PYTHONPATH": str(REPO),
        }
    )
    apply = subprocess.run(
        [
            sys.executable,
            "-m",
            "musaeus",
            "strip-tags",
            "--root",
            str(root),
            "--apply",
            "--journal",
            str(journal),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    assert apply.returncode == 0, apply.stderr
    assert "Track numbers removed: 1" in apply.stdout
    assert "Disc numbers removed: 1" in apply.stdout
    assert "Comments removed: 1" in apply.stdout
    tags = MP4(str(song)).tags or {}
    assert "trkn" not in tags
    assert "disk" not in tags
    assert "\xa9cmt" not in tags

    undo = subprocess.run(
        [
            sys.executable,
            "-m",
            "musaeus",
            "strip-tags",
            "--root",
            str(root),
            "--undo",
            str(journal),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    assert undo.returncode == 0, undo.stderr
    tags = MP4(str(song)).tags or {}
    assert tags["trkn"] == [(5, 0)]
    assert tags["disk"] == [(1, 2)]
    assert tags["\xa9cmt"] == ["Dee"]


def test_a_comment_only_batch_reports_the_real_track_count(tmp_path):
    """Batch 2 removed 0 track numbers and the summary said 6,972 were left.

    It subtracted `changed` from every file carrying any of the three tags, so
    a comment-only batch looked like it had stripped thousands of track
    numbers (review, 2026-12-14). What remains is counted per field now.
    """
    root = tmp_path / "vault"
    root.mkdir()
    comment_only = root / "a - comment only.m4a"
    numbered = root / "b - numbered.m4a"
    _make_m4a(comment_only)
    _make_m4a(numbered, track=9)
    audio = MP4(str(comment_only))
    audio.tags["\xa9cmt"] = ["TId"]
    audio.save()
    journal = tmp_path / "journal.jsonl"

    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(
        {
            "MUSAEUS_VAULT_ROOT": str(root),
            "MUSAEUS_RUNS_ROOT": str(tmp_path / "RUNS"),
            "PYTHONPATH": str(REPO),
        }
    )
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "musaeus",
            "strip-tags",
            "--root",
            str(root),
            "--apply",
            "--max-strip",
            "1",
            "--journal",
            str(journal),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )

    assert r.returncode == 0, r.stderr
    assert "Track numbers removed: 0" in r.stdout
    assert "Comments removed: 1" in r.stdout
    assert "Still with a track number: 1" in r.stdout
    assert "Still numbered after this run" not in r.stdout
    assert "Batch limit reached (1)" in r.stdout
    assert MP4(str(numbered)).tags["trkn"] == [(9, 0)], "the next batch's file was touched"


def test_musaeus_help_lists_strip_tags():
    """The command is advertised, not only reachable by a remembered path."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env["PYTHONPATH"] = str(REPO)
    r = subprocess.run(
        [sys.executable, "-m", "musaeus", "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert "strip-tags" in r.stdout


def test_the_cli_counts_an_unreadable_file_and_keeps_going(tmp_path, monkeypatch, capsys):
    root = _vault(tmp_path, monkeypatch)
    good = root / "good.m4a"
    root.mkdir(parents=True)
    _make_m4a(good, track=4)
    (root / "broken.m4a").write_bytes(b"this is not an mp4")
    before = good.stat().st_mtime_ns

    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--root", str(root)])

    assert st.main() == 0, "one unreadable file must not stop the run"
    out = capsys.readouterr().out
    assert "With a track number: 1" in out
    assert "Unreadable: 1" in out and "NOT examined" in out
    assert "broken.m4a" in out
    assert good.stat().st_mtime_ns == before, "a dry run rewrote a readable file"


REPO = Path(__file__).resolve().parents[1]


def _cli(root: Path, tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the script as a real process: a batch run takes the masters lock,
    and the lock belongs to the process, not to this test."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(
        {
            "MUSAEUS_VAULT_ROOT": str(tmp_path / "vault"),
            "MUSAEUS_RUNS_ROOT": str(tmp_path / "RUNS"),
            "PYTHONPATH": str(REPO),
        }
    )
    return subprocess.run(
        [sys.executable, str(REPO / "scripts" / "strip_track.py"), "--root", str(root), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )


def test_a_batch_stops_at_the_limit_and_the_next_run_carries_on(tmp_path):
    """Grey, 2026-11-27: "20 files first, fix any error in the code, run
    another 20 files, and repeat, then 100 files, same process".

    A batch must stop at its limit, say what is left, and leave the rest
    readable by the next run -- not silently stop at a file count.
    """
    root = tmp_path / "vault"
    root.mkdir(parents=True)
    songs = []
    for i in range(1, 6):
        p = root / f"song{i}.m4a"
        _make_m4a(p, track=i)
        songs.append(p)

    first = _cli(
        root, tmp_path, "--apply", "--max-strip", "2", "--journal", str(tmp_path / "j1.jsonl")
    )
    assert first.returncode == 0, first.stderr[-400:]
    assert "Track numbers removed: 2" in first.stdout
    assert "Still with a track number: 3" in first.stdout
    assert "Batch limit reached (2)" in first.stdout
    left = [p for p in songs if MP4(str(p)).tags.get("trkn")]
    assert len(left) == 3, "the batch removed more or fewer than its limit"

    second = _cli(
        root, tmp_path, "--apply", "--max-strip", "2", "--journal", str(tmp_path / "j2.jsonl")
    )
    assert second.returncode == 0, second.stderr[-400:]
    assert "Track numbers removed: 2" in second.stdout
    assert "Still with a track number: 1" in second.stdout
    assert len([p for p in songs if MP4(str(p)).tags.get("trkn")]) == 1

    third = _cli(
        root, tmp_path, "--apply", "--max-strip", "2", "--journal", str(tmp_path / "j3.jsonl")
    )
    assert third.returncode == 0, third.stderr[-400:]
    assert "Track numbers removed: 1" in third.stdout
    assert "Still with a track number: 0" in third.stdout
    assert not [p for p in songs if MP4(str(p)).tags.get("trkn")]

    # Every batch keeps its own journal, so any batch can be undone alone.
    for name, count in (("j1.jsonl", 2), ("j2.jsonl", 2), ("j3.jsonl", 1)):
        lines = (tmp_path / name).read_text().splitlines()
        assert len(lines) == count, f"{name} recorded {len(lines)} entries, not {count}"


def _make_mp3(path: Path, *, track: int | None = 5, title: str = "Rosanna") -> bool:
    """An MP3 with an ID3v2.3 tag, or False when this ffmpeg cannot make one."""
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=0.05", "-c:a", "libmp3lame"]
    cmd += ["-metadata", f"title={title}"]
    if track is not None:
        cmd += ["-metadata", f"track={track}"]
    cmd += [str(path)]
    r = subprocess.run(cmd, capture_output=True)
    return r.returncode == 0


def _frames(path: Path) -> set[str]:
    from mutagen.id3 import ID3

    major = open(path, "rb").read(5)[3]  # noqa: SIM115 - five bytes, then closed
    return {f.split(":")[0] for f in ID3(str(path), translate=False, v2_version=major)}


#: Frames that exist only in ID3v2.3. Reading a v2.3 file as v2.4 discards
#: them, so a save -- even one that only removed the track number -- commits
#: the loss (CodeRabbit on #340, 2026-11-27).
V23_ONLY = "RVAD"


def test_an_mp3_keeps_the_frames_its_own_version_defines(tmp_path):
    """A v2.3 MP3 keeps its RVAD frame when only the track number is removed.

    Measured with mutagen 1.46.0: EasyID3 read the v2.3 file as v2.4, dropped
    RVAD, and saved the loss. The journal only records the track number, so
    the frame would have been gone for good.
    """
    song = tmp_path / "song.mp3"
    if not _make_mp3(song):
        pytest.skip("this ffmpeg cannot encode MP3")

    from mutagen.id3 import ID3, RVAD, TXXX

    tag = ID3(str(song))
    tag.add(RVAD(desc="mix", channel=1, gain=1.5, peak=0.5))
    tag.add(TXXX(encoding=3, desc="KEEP-ME", text=["x"]))
    tag.save(v2_version=3)
    assert V23_ONLY in _frames(song), "the fixture did not keep its v2.3 frame"
    header_before = open(song, "rb").read(5)[3]  # noqa: SIM115 - five bytes

    assert st.strip_one(song, apply=True) is True

    assert "TRCK" not in _frames(song), "the track number is still there"
    assert V23_ONLY in _frames(song), "removing the track number dropped a v2.3 frame"
    assert open(song, "rb").read(5)[3] == header_before, "the ID3 version was rewritten"  # noqa: SIM115
    assert any("KEEP-ME" in f for f in _ID3_KEYS(song)), "an unrelated frame was lost"


def _ID3_KEYS(path: Path) -> set[str]:
    from mutagen.id3 import ID3

    major = open(path, "rb").read(5)[3]  # noqa: SIM115 - five bytes
    return set(ID3(str(path), translate=False, v2_version=major))


def test_undo_puts_the_number_back_without_dropping_v23_frames(tmp_path):
    song = tmp_path / "song.mp3"
    if not _make_mp3(song):
        pytest.skip("this ffmpeg cannot encode MP3")

    from mutagen.id3 import ID3, RVAD

    tag = ID3(str(song))
    tag.add(RVAD(desc="mix", channel=1, gain=1.5, peak=0.5))
    tag.save(v2_version=3)

    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        json.dumps({"path": str(song), "track": "361", "when": "2026-11-27T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    assert st.strip_one(song, apply=True) is True
    counts = st.undo(journal)

    assert counts["restored"] == 1
    assert V23_ONLY in _frames(song), "undo dropped a frame the file had"
    assert "TRCK" in _frames(song)


def test_a_zero_limit_selects_no_files(tmp_path):
    """--limit 0 appended one file before checking the limit, so an apply run
    could strip a file it was told not to touch (CodeRabbit on #340)."""
    (tmp_path / "a.m4a").write_bytes(b"")
    (tmp_path / "b.m4a").write_bytes(b"")

    found, _ = st.scan(tmp_path, 0)

    assert found == []


def test_the_cli_refuses_a_zero_limit(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--limit", "0"])

    with pytest.raises(SystemExit) as exc:
        st.main()

    assert exc.value.code == 2
    assert "1 or more" in capsys.readouterr().err


def test_the_journal_records_an_absolute_path(tmp_path):
    """`--root music` recorded "music/song.m4a"; undo from another directory
    then looked for a different file (CodeRabbit on #340)."""
    vault = tmp_path / "vault"
    vault.mkdir()
    if not _make_mp3(vault / "song.mp3"):
        pytest.skip("this ffmpeg cannot encode MP3")
    journal = tmp_path / "journal.jsonl"

    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSAEUS_")}
    env.update(
        {
            "MUSAEUS_VAULT_ROOT": str(tmp_path / "vault"),
            "MUSAEUS_RUNS_ROOT": str(tmp_path / "RUNS"),
            "PYTHONPATH": str(REPO),
        }
    )
    r = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "strip_track.py"),
            "--root",
            "vault",  # relative, and the run happens in tmp_path
            "--apply",
            "--journal",
            str(journal),
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=180,
        check=False,
    )
    assert r.returncode == 0, r.stderr[-400:]

    recorded = json.loads(journal.read_text().splitlines()[0])["path"]
    assert Path(recorded).is_absolute(), f"the journal recorded {recorded!r}"
    assert Path(recorded) == (tmp_path / "vault" / "song.mp3").resolve()


def test_the_journal_is_synced_to_disk_before_the_file_is_touched(tmp_path, monkeypatch):
    """flush() writes to the OS, not to the disk. A crash could keep the
    stripped sound and lose the only record of the number."""
    seen: list[str] = []
    real_fsync = os.fsync

    def recorder(fd: int) -> None:
        seen.append("fsync")
        real_fsync(fd)

    monkeypatch.setattr(st.os, "fsync", recorder)
    song = tmp_path / "song.mp3"
    song.write_bytes(b"x")
    journal = tmp_path / "journal.jsonl"

    with open(journal, "w", encoding="utf-8") as fh:
        st.journal(fh, song, "5")

    assert seen == ["fsync"], "the journal line was not fsynced"
    assert json.loads(journal.read_text().splitlines()[0])["track"] == "5"


def test_undo_refuses_a_path_that_became_a_symlink(tmp_path):
    """is_file() follows a symlink, and write_beside would then replace the
    link with a rewritten copy of whatever it pointed at."""
    real = tmp_path / "real.mp3"
    if not _make_mp3(real, track=9):
        pytest.skip("this ffmpeg cannot encode MP3")
    link = tmp_path / "link.mp3"
    link.symlink_to(real)
    before = real.stat().st_mtime_ns
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        json.dumps({"path": str(link), "track": "9", "when": "2026-11-27T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )

    counts = st.undo(journal)

    assert counts["restored"] == 0
    assert counts["symlink -- refused"] == 1
    assert link.is_symlink(), "undo replaced the symlink"
    assert real.stat().st_mtime_ns == before, "undo wrote through the symlink"


def test_undo_carries_on_after_a_missing_file(tmp_path):
    """counts["missing"]["path"] += 1 raised TypeError on the zero Counter
    value, so the first deleted file aborted the whole undo."""
    song = tmp_path / "song.mp3"
    if not _make_mp3(song, track=4):
        pytest.skip("this ffmpeg cannot encode MP3")
    assert st.strip_one(song, apply=True) is True
    gone = tmp_path / "gone.mp3"
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        json.dumps({"path": str(gone), "track": "1", "when": "2026-11-27T00:00:00+00:00"})
        + "\n"
        + json.dumps({"path": str(song), "track": "4", "when": "2026-11-27T00:00:00+00:00"})
        + "\n",
        encoding="utf-8",
    )

    counts = st.undo(journal)

    assert counts["missing"] == 1
    assert counts["restored"] == 1, "one missing file stopped the rest of the undo"
    assert "TRCK" in _frames(song)


def test_an_apply_run_with_no_batch_size_stops_at_ten(tmp_path):
    """Grey, 2026-11-28: "Run 10 files until the code runs clean". Without a
    default an apply run removed every track number it found -- all 1,402 at
    once (CodeRabbit on #340). The default is 10 now."""
    root = tmp_path / "vault"
    root.mkdir(parents=True)
    songs = [root / f"s{i:02d}.m4a" for i in range(1, 22)]
    for i, song in enumerate(songs, start=1):
        _make_m4a(song, track=i)

    r = _cli(root, tmp_path, "--apply", "--journal", str(tmp_path / "j.jsonl"))

    assert r.returncode == 0, r.stderr[-400:]
    assert "Track numbers removed: 10" in r.stdout, r.stdout[-600:]
    assert "Still with a track number: 11" in r.stdout
    assert "Batch limit reached (10)" in r.stdout
    assert len([s for s in songs if MP4(str(s)).tags.get("trkn")]) == 11


def test_undo_takes_the_masters_lock(tmp_path):
    """Undo rewrites masters, and it returned before the lock was taken, so it
    could write while another job held the lock (CodeRabbit on #340)."""
    song = tmp_path / "song.m4a"
    _make_m4a(song, track=6)
    assert st.strip_one(song, apply=True) is True
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        json.dumps({"path": str(song), "track": "6", "when": "2026-11-27T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )

    from musaeus.masters_lock import masters_lock

    runs = tmp_path / "RUNS"
    with masters_lock(runs, exclusive=True, what="test holder"):
        r = _cli(tmp_path, tmp_path, "--undo", str(journal))

    assert r.returncode == 75, f"undo ran while the masters were held: {r.stdout[-300:]}"
    assert "NOT RUN" in r.stderr
    assert "test holder" in r.stderr
    assert "trkn" not in MP4(str(song)).tags, "undo wrote while locked"


def test_a_dry_run_works_without_a_vault_configured(tmp_path, monkeypatch, capsys):
    """--root names the library; it does not supply a vault. A dry run needs
    no vault, so it must not be refused for the lack of one (CodeRabbit on
    #340)."""
    root = tmp_path / "music"
    root.mkdir()
    _make_m4a(root / "song.m4a", track=3)
    for key in ("MUSAEUS_VAULT_ROOT", "MUSAEUS_RUNS_ROOT", "MUSAEUS_DB_PATH"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        "musaeus.config._load_env", lambda: None
    )  # do not restore it from settings.env
    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--root", str(root)])

    assert st.main() == 0
    assert "DRY RUN" in capsys.readouterr().out


def test_an_apply_without_a_vault_says_what_to_set(tmp_path, monkeypatch, capsys):
    """The old message said "Pass --root", which cannot fix a missing vault:
    the lock and the journal live under the vault's runs root."""
    root = tmp_path / "music"
    root.mkdir()
    _make_m4a(root / "song.m4a", track=3)
    for key in ("MUSAEUS_VAULT_ROOT", "MUSAEUS_RUNS_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("musaeus.config._load_env", lambda: None)
    monkeypatch.setattr(sys, "argv", ["strip_track.py", "--root", str(root), "--apply"])

    assert st.main() == 2
    err = capsys.readouterr().err
    assert "MUSAEUS_VAULT_ROOT" in err
    assert "Pass --root" not in err


def test_the_cli_refuses_to_overwrite_an_existing_journal(tmp_path):
    """Two batches sharing a --journal path: the second truncated the first
    batch's recovery records, and those files stayed stripped (CodeRabbit on
    #340)."""
    root = tmp_path / "vault"
    root.mkdir(parents=True)
    _make_m4a(root / "song.m4a", track=8)
    journal = tmp_path / "j.jsonl"
    journal.write_text('{"path": "/elsewhere/old.m4a", "track": "3"}\n', encoding="utf-8")
    before = journal.read_text()

    r = _cli(root, tmp_path, "--apply", "--journal", str(journal))

    assert r.returncode == 2, f"an existing journal was accepted: {r.stdout[-300:]}"
    assert "already exists" in r.stderr
    assert journal.read_text() == before, "the first batch's records were destroyed"
    assert "trkn" in MP4(str(root / "song.m4a")).tags


def test_undo_restores_the_mp4_track_total(tmp_path):
    """trkn holds a position AND a total, [(7, 12)]. The journal recorded only
    the position, so undo wrote [(7, 0)] and the total was lost (CodeRabbit on
    #340, second review)."""
    song = tmp_path / "song.m4a"
    _make_m4a(song, track=7)
    audio = MP4(str(song))
    audio.tags["trkn"] = [(7, 12)]
    audio.save()
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        json.dumps(
            {
                "path": str(song),
                "track": "7/12",
                "value": [7, 12],
                "root": str(tmp_path),
                "when": "2026-11-27T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert st.strip_one(song, apply=True) is True
    assert "trkn" not in MP4(str(song)).tags
    counts = st.undo(journal)

    assert counts["restored"] == 1
    assert MP4(str(song)).tags["trkn"] == [(7, 12)], "the track total was not restored"


def test_the_journal_records_the_whole_track_value(tmp_path):
    """A scalar cannot describe an MP4 track, so the record keeps the raw
    value beside the readable one -- and the root the run was made against."""
    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=7)
    audio = MP4(str(song))
    audio.tags["trkn"] = [(7, 12)]
    audio.save()
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]

    record = json.loads(journal.read_text().splitlines()[0])
    assert record.get("value") == [7, 12], f"the total was not recorded: {record}"
    assert record.get("track") == "7/12", "the readable number lost the total"
    assert record.get("root") == str(root), "the run did not record its own root"


def test_a_journal_written_before_the_value_was_recorded_still_undoes(tmp_path):
    """Older journals carry only "track": "361". Undo must not stop working on
    them."""
    song = tmp_path / "song.m4a"
    _make_m4a(song, track=361)
    assert st.strip_one(song, apply=True) is True
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        json.dumps({"path": str(song), "track": "361", "when": "2026-11-27T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )

    counts = st.undo(journal)

    assert counts["restored"] == 1
    assert MP4(str(song)).tags["trkn"] == [(361, 0)]


def test_undo_refuses_a_path_behind_a_symlinked_folder(tmp_path):
    """is_file() follows a parent folder too. If an album folder was replaced
    by a link to somewhere else, undo would write the recorded number into a
    different file that happens to share the name (CodeRabbit on #340, second
    review)."""
    root = tmp_path / "vault"
    album = root / "album"
    album.mkdir(parents=True)
    song = album / "song.m4a"
    _make_m4a(song, track=7)

    applied = _cli(root, tmp_path, "--apply", "--journal", str(tmp_path / "j.jsonl"))
    assert applied.returncode == 0, applied.stderr[-400:]
    journal = tmp_path / "j.jsonl"

    # The album folder becomes a link to a different album with a file of the
    # same name, and that file has its own number.
    album.rename(tmp_path / "moved")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    stranger = elsewhere / "song.m4a"
    _make_m4a(stranger, track=99)
    album.symlink_to(elsewhere, target_is_directory=True)

    counts = st.undo(journal)

    assert counts["restored"] == 0
    assert counts["symlinked folder -- refused"] == 1
    assert MP4(str(stranger)).tags["trkn"] == [(99, 0)], "undo wrote into another album"
    assert album.is_symlink(), "undo replaced the folder link"


def test_undo_refuses_a_record_outside_its_journaled_root(tmp_path):
    """A journal names the root it was made against; a record pointing outside
    it is not that run's business."""
    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "outside.m4a"
    _make_m4a(outside, track=5)
    before = outside.stat().st_mtime_ns
    journal = tmp_path / "j.jsonl"
    journal.write_text(
        json.dumps(
            {
                "path": str(outside),
                "track": "5",
                "root": str(root),
                "when": "2026-11-27T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    counts = st.undo(journal)

    assert counts["restored"] == 0
    assert counts["outside the recorded root -- refused"] == 1
    assert outside.stat().st_mtime_ns == before


def test_scan_does_not_enter_a_symlinked_folder(tmp_path):
    """A link inside the library is a way for a write to land outside it."""
    root = tmp_path / "vault"
    real = root / "album"
    real.mkdir(parents=True)
    _make_m4a(real / "song.m4a", track=1)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _make_m4a(elsewhere / "stranger.m4a", track=2)
    (root / "linked").symlink_to(elsewhere, target_is_directory=True)
    _make_m4a(root / "linked-file.m4a", track=3)
    (root / "link.m4a").symlink_to(root / "linked-file.m4a")

    found, tally = st.scan(root, None)

    names = sorted(p.name for p in found)
    assert names == ["linked-file.m4a", "song.m4a"], f"scan entered a link: {names}"
    assert tally["symlinked folder -- not entered"] == 1
    assert tally["symlink -- refused"] == 1


def test_undo_refuses_a_journal_path_that_climbs_out_of_its_root(tmp_path):
    """relative_to() is lexical, so "root/../outside.m4a" passes containment and
    the operating system resolves it to a file outside the root. A journal that
    was edited, or written by something else, could therefore steer a write out
    of the library it names (CodeRabbit on #340, third review)."""
    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "outside.m4a"
    _make_m4a(outside, track=5)
    before = outside.stat().st_mtime_ns
    journal = tmp_path / "j.jsonl"
    journal.write_text(
        json.dumps(
            {
                "path": str(root / ".." / "outside.m4a"),
                "track": "5",
                "root": str(root),
                "when": "2026-11-27T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    counts = st.undo(journal)

    assert counts["restored"] == 0
    assert counts["parent traversal -- refused"] == 1
    assert outside.stat().st_mtime_ns == before, "undo wrote outside the recorded root"
    assert MP4(str(outside)).tags["trkn"] == [(5, 0)], "the outside file was changed"


def test_a_folder_named_with_two_dots_is_still_an_ordinary_descendant(tmp_path):
    """Only a component that IS ".." is traversal; a name merely containing dots
    is a normal folder and must keep working."""
    root = tmp_path / "vault"
    album = root / "album..remaster"
    album.mkdir(parents=True)
    song = album / "song.m4a"
    _make_m4a(song, track=9)
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]
    assert st.undo(journal)["restored"] == 1
    assert MP4(str(song)).tags["trkn"] == [(9, 0)]


def _id3_major(path: Path) -> int:
    """The ID3 major version in the file's header: 3 or 4."""
    with open(path, "rb") as fh:
        return fh.read(5)[3]


def _make_flac(path: Path, *, track: int = 5) -> bool:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "sine=d=0.3",
        "-c:a",
        "flac",
        "-metadata",
        "title=Rosanna",
        "-metadata",
        f"track={track}",
        str(path),
    ]
    return subprocess.run(cmd, capture_output=True).returncode == 0


def test_disc_and_comment_go_only_when_the_flags_are_given(tmp_path):
    """Grey, 2026-11-28: "Remove all please" -- but a run that was not asked
    must not remove them. Both flags are off by default (same script, one
    journal, one lock)."""
    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=5)
    audio = MP4(str(song))
    audio.tags["disk"] = [(1, 2)]
    audio.tags["\xa9cmt"] = ["TId"]
    audio.save()

    first = _cli(root, tmp_path, "--apply", "--journal", str(tmp_path / "j1.jsonl"))
    assert first.returncode == 0, first.stderr[-400:]
    tags = MP4(str(song)).tags
    assert "trkn" not in tags
    assert tags["disk"] == [(1, 2)], "a run without --disc removed the disc number"
    assert tags["\xa9cmt"] == ["TId"], "a run without --comment removed the comment"

    second = _cli(
        root, tmp_path, "--apply", "--disc", "--comment", "--journal", str(tmp_path / "j2.jsonl")
    )
    assert second.returncode == 0, second.stderr[-400:]
    tags = MP4(str(song)).tags
    assert "disk" not in tags, "the disc number is still there"
    assert "\xa9cmt" not in tags, "the comment is still there"
    assert tags.get("\xa9nam") == ["Rosanna"], "the write changed more than the three tags"


def test_undo_puts_the_disc_and_the_comment_back_exactly(tmp_path):
    """The journal records the whole value for every field: an MP4 disc is a
    position AND a total, and a comment is text, so a track-only record could
    not restore either."""
    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=5)
    audio = MP4(str(song))
    audio.tags["disk"] = [(2, 3)]
    audio.tags["\xa9cmt"] = ["Dee"]
    audio.save()
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--disc", "--comment", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]
    tags = MP4(str(song)).tags
    assert "disk" not in tags and "\xa9cmt" not in tags

    record = json.loads(journal.read_text().splitlines()[0])
    assert record["values"]["disc"] == [2, 3], f"the disc total was not recorded: {record}"
    assert record["values"]["comment"] == "Dee"
    assert sorted(record["fields"]) == ["comment", "disc", "track"]

    counts = st.undo(journal)

    assert counts["restored"] == 1
    tags = MP4(str(song)).tags
    assert tags["disk"] == [(2, 3)], "the disc total was not restored"
    assert tags["\xa9cmt"] == ["Dee"], "the comment was not restored"
    assert tags["trkn"] == [(5, 0)], "the track number was not restored"


def test_an_mp3_loses_and_regains_its_disc_and_comment(tmp_path):
    """TPOS and COMM, read and written at the file's own ID3 version."""
    from mutagen.id3 import COMM, ID3, TPOS

    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.mp3"
    if not _make_mp3(song):
        pytest.skip("this ffmpeg cannot make an mp3")
    major = _id3_major(song)
    tag = ID3(str(song), translate=False, v2_version=major)
    tag.add(TPOS(encoding=3, text=["2/2"]))
    tag.add(COMM(encoding=3, lang="eng", desc="", text=["Dee"]))
    tag.save(v2_version=major)
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--disc", "--comment", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]

    tag = ID3(str(song), translate=False, v2_version=major)
    assert not tag.getall("TPOS"), "the disc number is still there"
    assert not tag.getall("COMM"), "the comment is still there"
    assert _id3_major(song) == major, "the ID3 version changed"

    assert st.undo(journal)["restored"] == 1
    tag = ID3(str(song), translate=False, v2_version=major)
    assert tag.getall("TPOS")[0].text == ["2/2"], "the disc total was not restored"
    assert tag.getall("COMM")[0].text == ["Dee"], "the comment was not restored"
    assert _id3_major(song) == major, "the ID3 version changed on undo"


def test_a_flac_loses_and_regains_its_disc_and_comment(tmp_path):
    """discnumber and comment are Vorbis fields, not frames."""
    from mutagen.flac import FLAC

    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.flac"
    if not _make_flac(song):
        pytest.skip("this ffmpeg cannot make a flac")
    audio = FLAC(str(song))
    audio["discnumber"] = "1/2"
    audio["comment"] = "Car.Library"
    audio.save()
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--disc", "--comment", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]
    audio = FLAC(str(song))
    assert "discnumber" not in audio and "comment" not in audio

    assert st.undo(journal)["restored"] == 1
    audio = FLAC(str(song))
    assert audio["discnumber"] == ["1/2"]
    assert audio["comment"] == ["Car.Library"]
    assert audio["tracknumber"] == ["5"]


def test_a_dry_run_counts_every_field_it_was_asked_about(tmp_path):
    """The dry run printed only the track count even with --disc --comment:
    main() called _examine() without the fields, so the operator would have
    been told about 1,402 files when 2,229 comments were also about to go.
    Found by running the dry run on the real ARCHIVE, not by the tests."""
    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=5)
    audio = MP4(str(song))
    audio.tags["disk"] = [(1, 2)]
    audio.tags["\xa9cmt"] = ["TId"]
    audio.save()

    r = _cli(root, tmp_path, "--disc", "--comment")

    assert r.returncode == 0, r.stderr[-400:]
    assert "With a track number: 1" in r.stdout
    assert "With a disc number: 1" in r.stdout, r.stdout
    assert "With a comment: 1" in r.stdout, r.stdout


def test_an_mp4_keeps_every_comment_value(tmp_path):
    """CodeRabbit on #342: `\xa9cmt` can hold more than one string, and the
    reader returned only the first. Removal deletes the whole tag, so undo put
    back one value and the others were gone for good. Measured on the real
    ARCHIVE there are no multi-value comments today -- but the script takes any
    --root, and a journal has to record what the run destroys."""
    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.m4a"
    _make_m4a(song, track=5)
    audio = MP4(str(song))
    audio.tags["\xa9cmt"] = ["TId", "second value"]
    audio.save()
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--comment", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]
    assert "\xa9cmt" not in MP4(str(song)).tags

    record = json.loads(journal.read_text().splitlines()[0])
    assert record["values"]["comment"] == ["TId", "second value"], record["values"]

    assert st.undo(journal)["restored"] == 1
    assert MP4(str(song)).tags["\xa9cmt"] == ["TId", "second value"]


def test_a_flac_keeps_every_comment_value(tmp_path):
    """The Vorbis field is a list too, and the same loss applied."""
    from mutagen.flac import FLAC

    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.flac"
    if not _make_flac(song):
        pytest.skip("this ffmpeg cannot make a flac")
    audio = FLAC(str(song))
    audio["comment"] = ["Dee", "second value"]
    audio.save()
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--comment", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]
    assert "comment" not in FLAC(str(song))

    record = json.loads(journal.read_text().splitlines()[0])
    assert record["values"]["comment"] == ["Dee", "second value"], record["values"]

    assert st.undo(journal)["restored"] == 1
    assert FLAC(str(song))["comment"] == ["Dee", "second value"]


def test_an_mp3_keeps_every_comment_frame(tmp_path):
    """A COMM frame's identity is (lang, desc): two frames are two comments.
    The reader kept the first frame's first text, `_remove_field` deleted every
    frame, and undo built one frame with lang="eng", desc="" -- so the second
    comment and both identities were lost (CodeRabbit on #342)."""
    from mutagen.id3 import COMM, ID3

    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.mp3"
    if not _make_mp3(song):
        pytest.skip("this ffmpeg cannot make an mp3")
    major = _id3_major(song)
    tag = ID3(str(song), translate=False, v2_version=major)
    tag.add(COMM(encoding=3, lang="eng", desc="", text=["Dee"]))
    tag.add(COMM(encoding=1, lang="nld", desc="notes", text=["tweede"]))
    tag.save(v2_version=major)
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--comment", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]
    assert not ID3(str(song), translate=False, v2_version=major).getall("COMM")

    record = json.loads(journal.read_text().splitlines()[0])
    frames = record["values"]["comment"]
    assert len(frames) == 2, f"only {len(frames)} of 2 frames journaled: {frames}"
    assert {f["desc"] for f in frames} == {"", "notes"}
    assert {f["lang"] for f in frames} == {"eng", "nld"}

    assert st.undo(journal)["restored"] == 1
    back = ID3(str(song), translate=False, v2_version=major).getall("COMM")
    assert len(back) == 2, f"undo restored {len(back)} of 2 frames"
    assert {(f.lang, f.desc, tuple(f.text)) for f in back} == {
        ("eng", "", ("Dee",)),
        ("nld", "notes", ("tweede",)),
    }


def test_the_summary_counts_each_field_separately(tmp_path):
    """`changed` counts files. With one track-only file and one comment-only
    file, --comment reported "Comments removed: 2" when it removed one
    (CodeRabbit on #342). The batch limit stays file-based."""
    root = tmp_path / "vault"
    root.mkdir()
    _make_m4a(root / "a.m4a", track=3)
    _make_m4a(root / "b.m4a", track=None)
    audio = MP4(str(root / "b.m4a"))
    audio.tags["\xa9cmt"] = ["Dee"]
    audio.save()

    r = _cli(
        root, tmp_path, "--apply", "--disc", "--comment", "--journal", str(tmp_path / "j.jsonl")
    )

    assert r.returncode == 0, r.stderr[-400:]
    assert "Track numbers removed: 1" in r.stdout, r.stdout
    assert "Comments removed: 1" in r.stdout, r.stdout
    assert "Disc numbers removed: 0" in r.stdout, r.stdout  # asked for, none found


def test_a_flac_with_two_track_values_does_not_crash_the_examination(tmp_path):
    """`tracknumber` can hold several values. `_display()` did int(value[0]),
    so ["5/12", "6/12"] raised ValueError and the dry run -- and the apply --
    died during examination, before a single file was considered
    (CodeRabbit on #342, second round)."""
    from mutagen.flac import FLAC

    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.flac"
    if not _make_flac(song):
        pytest.skip("this ffmpeg cannot make a flac")
    audio = FLAC(str(song))
    audio["tracknumber"] = ["5/12", "6/12"]
    audio.save()

    r = _cli(root, tmp_path)  # dry run

    assert r.returncode == 0, f"the examination crashed: {r.stderr[-400:]}"
    assert "With a track number: 1" in r.stdout, r.stdout


def test_undo_keeps_a_flac_with_two_track_values_as_two_values(tmp_path):
    """`_track_text()` joins a list with "/", so ["5", "12"] came back as the
    single value "5/12" -- a position and a total that never existed -- and
    undo reported success because it only checked that the field was there
    (CodeRabbit on #342, second round)."""
    from mutagen.flac import FLAC

    root = tmp_path / "vault"
    root.mkdir()
    song = root / "song.flac"
    if not _make_flac(song):
        pytest.skip("this ffmpeg cannot make a flac")
    audio = FLAC(str(song))
    audio["tracknumber"] = ["5", "12"]
    audio["discnumber"] = ["1/2", "2/2"]
    audio.save()
    journal = tmp_path / "j.jsonl"

    applied = _cli(root, tmp_path, "--apply", "--disc", "--journal", str(journal))
    assert applied.returncode == 0, applied.stderr[-400:]
    audio = FLAC(str(song))
    assert "tracknumber" not in audio and "discnumber" not in audio

    record = json.loads(journal.read_text().splitlines()[0])
    assert record["values"]["track"] == ["5", "12"], record["values"]
    assert record["values"]["disc"] == ["1/2", "2/2"], record["values"]

    assert st.undo(journal)["restored"] == 1
    audio = FLAC(str(song))
    assert audio["tracknumber"] == ["5", "12"], audio["tracknumber"]
    assert audio["discnumber"] == ["1/2", "2/2"], audio["discnumber"]
