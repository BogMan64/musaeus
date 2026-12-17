# Album names

Two programs. One proposes, one writes, and they are separate on purpose.

    propose_album_names.py   read-only; asks three services, writes a CSV
    apply_album_names.py     writes the catalogue; dry run unless --live

## The usual run

```bash
# 1. see the size of the job without touching anything
python3 scripts/album_names/propose_album_names.py --dry-run

# 2. ask. Resumable -- answers are cached, so an interrupted run
#    costs nothing to restart. --path-prefix narrows it to one tree.
python3 scripts/album_names/propose_album_names.py --rate 2.5

# 3. review the CSV, then apply only the tier you trust
python3 scripts/album_names/apply_album_names.py ~/Desktop/MUSAEUS_album_names_PROPOSED.csv
python3 scripts/album_names/apply_album_names.py ~/Desktop/MUSAEUS_album_names_PROPOSED.csv --live
```

## Confidence tiers

| tier | meaning |
|---|---|
| `1-AGREED` | two or more sources named the same album — the only tier applied by default |
| `2-<SOURCE> ONLY` | one source answered; plausible, unreviewed |
| `3-SOURCES DISAGREE` | they named different albums; a person has to choose |
| `4-NO ANSWER` | nobody knew |

## Two things this file exists to stop you re-learning

**Ask in the natural form.** The library stores `Beatles, The`; no service has
heard of that string. Measured 2026-09-14: 1,072 rows in the proposal CSV had
a trailing-article artist and 1,071 of them — 99.9% — came back
`4-NO ANSWER`. Re-asking 25 of them as `The Beatles` resolved 19, five
straight to `1-AGREED`. This is why the script is in the repository: it can
import `musaeus.artist_form`, and on the Desktop it could not.

**A proposal never overwrites an album that is already set.** It answers
"what goes in this empty field", not "what should this be". Re-running a CSV
against rows a later pass already filled would otherwise replace real album
names with guesses.

## Retrying only the rows a service failed to answer

A transport failure is not an answer: the row is still written to the CSV, but
that source's lookup is not cached, so a later healthy run asks again instead
of reading a poisoned "nothing here" forever. When the rows that hit such a
failure are known exactly, `--only-file` narrows the run to them:

```bash
python3 scripts/album_names/propose_album_names.py --only-file /tmp/to_ask.txt --rate 2.5
```

One archive id or one file path per line; blank lines and `#` comments are
ignored. Measured 2026-11-30: MusicBrainz answered 503 for two hours and left
79 blank-album rows unstamped in album fill. Re-asking all 258 blank rows
would have put back the 177 a source had already answered, which album fill
is careful never to do.

## Proposing release years for blank-year rows

`propose_years.py` is the read-only companion for rows that already have an
album name but no `year`. It asks MusicBrainz release groups, iTunes album
search, Deezer album search plus album details, and Discogs releases by
artist and album. Last.fm is not asked because its track endpoint has no
release date. Local album siblings are shown as a hint only because their
years are edition years and often reissues.

```bash
python3 scripts/album_names/propose_years.py --dry-run
python3 scripts/album_names/propose_years.py
```

The default CSV is `~/Desktop/MUSAEUS_years_PROPOSED.csv`. Tiers are
`1-AGREED` (two or more sources give the same year), `2-<SOURCE> ONLY`,
`3-SOURCES DISAGREE` (the earliest year is proposed; review the conflict), `4-NO ANSWER`, and `NO ALBUM NAME`
(not searched). Transport failures go in `source_errors`, are not cached,
and are retried on the next run.

## Sources

iTunes, Deezer and MusicBrainz need no API key. Discogs needs
`DISCOGS_CONSUMER_KEY` and `DISCOGS_CONSUMER_SECRET`; the year proposal drops
Discogs and says so when they are missing. Last.fm is used only by the
album-name proposal (`LASTFM_API_KEY`); its track endpoint has no release date.

Spotify was the third source until 2026-09-14 and cannot be: it issues a
token and then answers `/v1/search` with HTTP 403 *"Active premium
subscription required for the owner of the app"*. A token is not permission
to search, and no code change fixes an account requirement.

MusicBrainz's own relevance score is not trusted — a search for Fleetwood
Mac's "Dreams" returns "Mac dreams" at score 100 — so all sources are
matched by the same strict artist/title folding.
