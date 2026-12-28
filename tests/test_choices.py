"""Saved setup choices read by the stages (car masking and the yes/no list)."""

from __future__ import annotations

from musaeus import choices, edition_bake


def test_car_masking_default_is_the_old_level(monkeypatch):
    monkeypatch.delenv(choices.CAR_MASKING_KEY, raising=False)
    monkeypatch.delenv(choices.CAR_MASKING_PERCENT_KEY, raising=False)

    assert choices.car_sound_masking()
    assert choices.car_masking_percent() == 100.0
    assert choices.car_masking_gain_db() == 0.0
    assert choices.car_masking_active()
    graph = edition_bake.aac_filter("loud", 48000, 2, 10.0, True)
    assert f"volume={edition_bake.noise_gain_db('brown'):.2f}dB" in graph


def test_car_masking_percent_scales_the_noise(monkeypatch):
    monkeypatch.setenv(choices.CAR_MASKING_PERCENT_KEY, "50")

    assert abs(choices.car_masking_gain_db() - (-6.0206)) < 0.01
    assert choices.car_masking_active()
    assert "pct=50" in edition_bake.aac_settings(noise=True)
    graph = edition_bake.aac_filter("loud", 48000, 2, 10.0, True)
    gain = edition_bake.noise_gain_db("brown") + choices.car_masking_gain_db()
    assert f"volume={gain:.2f}dB" in graph


def test_car_masking_off_drops_the_noise(monkeypatch):
    monkeypatch.setenv(choices.CAR_MASKING_KEY, "no")

    assert not choices.car_sound_masking()
    assert not choices.car_masking_active()
    graph = edition_bake.aac_filter("loud", 48000, 2, 10.0, True)
    assert "anoisesrc" not in graph
    assert "noise" not in edition_bake.aac_settings(noise=False)

    monkeypatch.setenv(choices.CAR_MASKING_KEY, "yes")
    monkeypatch.setenv(choices.CAR_MASKING_PERCENT_KEY, "0")
    assert not choices.car_masking_active()
    assert "anoisesrc" not in edition_bake.aac_filter("loud", 48000, 2, 10.0, True)


def test_car_masking_percent_is_clamped_and_checked(monkeypatch):
    monkeypatch.setenv(choices.CAR_MASKING_PERCENT_KEY, "999")
    assert choices.car_masking_percent() == choices.CAR_MASKING_PERCENT_MAX
    monkeypatch.setenv(choices.CAR_MASKING_PERCENT_KEY, "-5")
    assert choices.car_masking_percent() == 0.0
    monkeypatch.setenv(choices.CAR_MASKING_PERCENT_KEY, "lots")
    assert choices.car_masking_percent() == choices.CAR_MASKING_PERCENT_DEFAULT


def test_playlist_filter_defaults_to_studio(monkeypatch):
    monkeypatch.delenv(choices.PLAYLIST_FILTER_KEY, raising=False)
    assert choices.playlist_filter() == "studio"
    monkeypatch.setenv(choices.PLAYLIST_FILTER_KEY, "ALL")
    assert choices.playlist_filter() == "all"
    monkeypatch.setenv(choices.PLAYLIST_FILTER_KEY, "something-else")
    assert choices.playlist_filter() == "studio"


def test_unset_flags_keep_the_current_behavior(monkeypatch):
    for key in (
        choices.LOSSLESS_LOSSY_KEY,
        choices.ARTIST_PICTURE_SIZE_KEY,
        choices.ALBUM_FILL_KEY,
        choices.QUARANTINE_HOLD_KEY,
        choices.CURATOR_NOISE_KEY,
        choices.BATCH_FOLDERS_KEY,
        choices.ONE_GENRE_KEY,
        choices.PLAYLIST_GENRES_KEY,
        choices.SHAREABLE_REPORT_KEY,
    ):
        monkeypatch.delenv(key, raising=False)
    assert choices.lossless_include_lossy()
    assert choices.artist_picture_min_size()
    assert choices.album_fill_enabled()
    assert choices.quarantine_hold_enabled()
    assert choices.curator_noise_enabled()
    assert not choices.batch_folders_enabled()
    assert choices.one_genre_per_artist()
    assert choices.playlist_genres()
    assert choices.shareable_report()
