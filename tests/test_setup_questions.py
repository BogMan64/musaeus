"""The extra `musaeus setup` questions: editions, duplicates and the backup drive.

Each answer must be saved with a good default and must be the next default
when setup runs again. The wizard still asks only a few short questions.
"""

from __future__ import annotations

from musaeus import start
from musaeus.dupe_handling import ENV_KEY as DUPLICATE_KEY
from musaeus.dupe_handling import REVIEW, TRASH, duplicate_handling
from musaeus.setup import wizard

BACKUP_KEY = "MUSAEUS_MASTERS_BACKUP_ROOT"


def _config_dir(tmp_path, monkeypatch):
    d = tmp_path / "config"
    monkeypatch.setattr(wizard, "_CONFIG_DIR", d)
    monkeypatch.setattr(wizard, "_SETTINGS_FILE", d / "settings.env")
    monkeypatch.setattr(wizard, "_CREDENTIALS_FILE", d / "credentials.env")
    monkeypatch.setattr(wizard, "_read_secret", lambda prompt: "")
    return d


def _answer(monkeypatch, answers: dict[str, str]) -> None:
    def ask(prompt: str, default: str = "") -> str:
        for text, value in answers.items():
            if text in prompt:
                return value
        return default

    monkeypatch.setattr(wizard, "_ask", ask)


def _base_answer(tmp_path) -> dict[str, str]:
    vault = tmp_path / "vault"
    return {"Vault root path": str(vault), "Input folder location": str(vault / "INBOX")}


def test_setup_uses_good_defaults(tmp_path, monkeypatch):
    config = _config_dir(tmp_path, monkeypatch)
    _answer(monkeypatch, _base_answer(tmp_path))

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(config / "settings.env")
    assert saved[start.EDITIONS_KEY] == "lossless,car,iphone"
    assert saved[start.SCOPE_KEY] == start.ARCHIVE_AND_LIBRARY
    assert saved[DUPLICATE_KEY] == TRASH
    assert BACKUP_KEY not in saved


def test_setup_saves_the_other_choices(tmp_path, monkeypatch, capsys):
    config = _config_dir(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    answers = _base_answer(tmp_path)
    answers.update(
        {
            "Lossless edition": "n",
            "Car edition": "y",
            "iPhone edition": "n",
            "Move duplicate copies to the system trash": "n",
            "Backup drive path": "~/Backup",
        }
    )
    _answer(monkeypatch, answers)

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(config / "settings.env")
    assert saved[start.EDITIONS_KEY] == "car"
    assert saved[start.SCOPE_KEY] == start.ARCHIVE_ONLY
    assert saved[DUPLICATE_KEY] == REVIEW
    assert saved[BACKUP_KEY] == str((home / "Backup").resolve())
    out = capsys.readouterr().out
    assert "Run 'musaeus start' to run the pipeline and refresh the chosen editions." in out


def test_saved_choices_are_the_next_defaults(tmp_path, monkeypatch):
    config = _config_dir(tmp_path, monkeypatch)
    config.mkdir(parents=True, exist_ok=True)
    vault = tmp_path / "vault"
    backup = tmp_path / "backups"
    settings = config / "settings.env"
    settings.write_text(
        "\n".join(
            [
                f"MUSAEUS_VAULT_ROOT={vault}",
                f"MUSAEUS_INBOX={vault / 'INBOX'}",
                f"{start.EDITIONS_KEY}=car,iphone",
                f"{DUPLICATE_KEY}={REVIEW}",
                f"{BACKUP_KEY}={backup}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _answer(monkeypatch, _base_answer(tmp_path))

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(settings)
    assert saved[start.EDITIONS_KEY] == "car,iphone"
    assert saved[start.SCOPE_KEY] == start.ARCHIVE_ONLY
    assert saved[DUPLICATE_KEY] == REVIEW
    assert saved[BACKUP_KEY] == str(backup)


def test_an_old_lossless_scope_now_offers_all_editions(tmp_path, monkeypatch):
    config = _config_dir(tmp_path, monkeypatch)
    config.mkdir(parents=True, exist_ok=True)
    vault = tmp_path / "vault"
    settings = config / "settings.env"
    settings.write_text(
        f"MUSAEUS_VAULT_ROOT={vault}\nMUSAEUS_INBOX={vault / 'INBOX'}\n"
        f"{start.SCOPE_KEY}={start.ARCHIVE_AND_LIBRARY}\n",
        encoding="utf-8",
    )
    _answer(monkeypatch, _base_answer(tmp_path))

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(settings)
    assert saved[start.EDITIONS_KEY] == "lossless,car,iphone"
    assert saved[start.SCOPE_KEY] == start.ARCHIVE_AND_LIBRARY


def test_a_relative_backup_drive_is_refused(tmp_path, monkeypatch, capsys):
    config = _config_dir(tmp_path, monkeypatch)
    answers = _base_answer(tmp_path)
    answers["Backup drive path"] = "backup"
    _answer(monkeypatch, answers)

    assert not wizard.run_wizard(force=True)

    assert "absolute path" in capsys.readouterr().out
    assert not (config / "settings.env").exists()


def test_none_clears_the_backup_drive(tmp_path, monkeypatch):
    config = _config_dir(tmp_path, monkeypatch)
    config.mkdir(parents=True, exist_ok=True)
    vault = tmp_path / "vault"
    settings = config / "settings.env"
    settings.write_text(
        f"MUSAEUS_VAULT_ROOT={vault}\nMUSAEUS_INBOX={vault / 'INBOX'}\n{BACKUP_KEY}=/backups\n",
        encoding="utf-8",
    )
    answers = _base_answer(tmp_path)
    answers["Backup drive path"] = "none"
    _answer(monkeypatch, answers)

    assert wizard.run_wizard(force=True)

    assert BACKUP_KEY not in wizard._load_env(settings)


def test_an_unclear_yes_no_answer_is_asked_again(tmp_path, monkeypatch):
    _config_dir(tmp_path, monkeypatch)
    lossless: list[str] = []

    def ask(prompt: str, default: str = "") -> str:
        if "Lossless edition" in prompt:
            lossless.append(prompt)
            return "maybe" if len(lossless) == 1 else "y"
        return _base_answer(tmp_path).get(prompt, default)

    monkeypatch.setattr(wizard, "_ask", ask)

    assert wizard.run_wizard(force=True)
    assert len(lossless) == 2


def test_track_numbers_default_to_stripped_and_can_be_kept(tmp_path, monkeypatch):
    from musaeus.track_numbers import ENV_KEY as TRACK_KEY

    config = _config_dir(tmp_path, monkeypatch)
    _answer(monkeypatch, _base_answer(tmp_path))
    assert wizard.run_wizard(force=True)
    saved = wizard._load_env(config / "settings.env")
    assert saved[TRACK_KEY] == "no"

    config2 = tmp_path / "config2"
    monkeypatch.setattr(wizard, "_CONFIG_DIR", config2)
    monkeypatch.setattr(wizard, "_SETTINGS_FILE", config2 / "settings.env")
    monkeypatch.setattr(wizard, "_CREDENTIALS_FILE", config2 / "credentials.env")
    answers = _base_answer(tmp_path)
    answers["Keep track and disc numbers"] = "y"
    _answer(monkeypatch, answers)
    assert wizard.run_wizard(force=True)
    saved = wizard._load_env(config2 / "settings.env")
    assert saved[TRACK_KEY] == "yes"


def test_a_saved_track_numbers_yes_is_the_next_default(tmp_path, monkeypatch):
    from musaeus.track_numbers import ENV_KEY as TRACK_KEY

    config = _config_dir(tmp_path, monkeypatch)
    config.mkdir(parents=True, exist_ok=True)
    vault = tmp_path / "vault"
    settings = config / "settings.env"
    settings.write_text(
        f"MUSAEUS_VAULT_ROOT={vault}\nMUSAEUS_INBOX={vault / 'INBOX'}\n{TRACK_KEY}=yes\n",
        encoding="utf-8",
    )
    _answer(monkeypatch, _base_answer(tmp_path))
    assert wizard.run_wizard(force=True)
    assert wizard._load_env(settings)[TRACK_KEY] == "yes"


def test_unknown_duplicate_handling_falls_back_to_trash(monkeypatch):
    monkeypatch.delenv(DUPLICATE_KEY, raising=False)
    assert duplicate_handling() == TRASH
    monkeypatch.setenv(DUPLICATE_KEY, "something-else")
    assert duplicate_handling() == TRASH
    monkeypatch.setenv(DUPLICATE_KEY, " REVIEW ")
    assert duplicate_handling() == REVIEW


def test_more_choices_defaults_keep_current_behavior(tmp_path, monkeypatch):
    from musaeus import choices

    config = _config_dir(tmp_path, monkeypatch)
    _answer(monkeypatch, _base_answer(tmp_path))

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(config / "settings.env")
    assert saved[choices.CAR_MASKING_KEY] == "yes"
    assert saved[choices.CAR_MASKING_PERCENT_KEY] == "100"
    assert saved[choices.LOSSLESS_LOSSY_KEY] == "yes"
    assert saved[choices.ARTIST_PICTURE_SIZE_KEY] == "yes"
    assert saved[choices.ALBUM_FILL_KEY] == "yes"
    assert saved[choices.QUARANTINE_HOLD_KEY] == "yes"
    assert saved[choices.CURATOR_NOISE_KEY] == "yes"
    assert saved[choices.BATCH_FOLDERS_KEY] == "no"
    assert saved[choices.ONE_GENRE_KEY] == "yes"
    assert saved[choices.PLAYLIST_FILTER_KEY] == "studio"
    assert saved[choices.PLAYLIST_GENRES_KEY] == "yes"
    assert saved[choices.REASON_PLAYLISTS_KEY] == "yes"
    assert saved[choices.SHAREABLE_REPORT_KEY] == "yes"
    # Questions for features not built yet are not asked and save nothing.
    for gone in (
        "MUSAEUS_PLAYLIST_BPM",
        "MUSAEUS_PLAYLIST_CUSTOM",
        "MUSAEUS_NUMBERS_IN_NAMES",
        "MUSAEUS_EDITION_ALL_MASTERS",
    ):
        assert gone not in saved


def test_more_choices_and_car_masking_can_be_changed(tmp_path, monkeypatch):
    from musaeus import choices

    config = _config_dir(tmp_path, monkeypatch)
    answers = _base_answer(tmp_path)
    answers.update(
        {
            "Add sound masking under the car tracks": "n",
            "Limit playlists to studio recordings": "n",
            "Write the per-reason wanted playlists": "n",
            "Put finalized files in a dated batch folder": "y",
            "Write both a restricted report": "n",
        }
    )
    _answer(monkeypatch, answers)

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(config / "settings.env")
    assert saved[choices.CAR_MASKING_KEY] == "no"
    assert saved[choices.PLAYLIST_FILTER_KEY] == "all"
    assert saved[choices.REASON_PLAYLISTS_KEY] == "no"
    assert saved[choices.BATCH_FOLDERS_KEY] == "yes"
    assert saved[choices.SHAREABLE_REPORT_KEY] == "no"


def test_unbuilt_features_are_not_asked(tmp_path, monkeypatch, capsys):
    config = _config_dir(tmp_path, monkeypatch)
    _answer(monkeypatch, _base_answer(tmp_path))

    assert wizard.run_wizard(force=True)

    out = capsys.readouterr().out
    for question in (
        "BPM band",
        "custom playlist",
        "track and disc numbers in playlists",
        "Build an edition from all masters",
    ):
        assert question not in out
    saved = wizard._load_env(config / "settings.env")
    assert not [k for k in saved if k.startswith("MUSAEUS_") and "BPM" in k]


def test_car_masking_percent_is_saved_and_checked(tmp_path, monkeypatch, capsys):
    from musaeus import choices

    config = _config_dir(tmp_path, monkeypatch)
    answers = _base_answer(tmp_path)
    answers["Masking level"] = "60"
    _answer(monkeypatch, answers)

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(config / "settings.env")
    assert saved[choices.CAR_MASKING_KEY] == "yes"
    assert saved[choices.CAR_MASKING_PERCENT_KEY] == "60"
    assert "Car sound masking: on at 60%" in capsys.readouterr().out


def test_car_masking_is_not_asked_when_car_is_off(tmp_path, monkeypatch):
    from musaeus import choices

    config = _config_dir(tmp_path, monkeypatch)
    answers = _base_answer(tmp_path)
    answers["Car edition"] = "n"
    _answer(monkeypatch, answers)

    assert wizard.run_wizard(force=True)

    saved = wizard._load_env(config / "settings.env")
    assert choices.CAR_MASKING_KEY not in saved
