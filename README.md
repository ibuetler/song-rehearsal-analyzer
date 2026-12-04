# Song Rehearsal Analyzer

## Local web app

The web app supports signing in, creating and reopening projects, managing shared repertoires, and adding recordings. Click **Analyze** beside a recording to run waveform extraction, candidate detection, and repeat matching in the background. The recordings table checks for results every 10 seconds while analysis is running. Analysis data and the listening copy are saved to the app data mount. Click **Open review** on an analyzed recording to listen, edit takes, and save your review. Click **Create MP3** to save pending edits and write flagged takes to the configured macOS export directory.

1. Copy `.env.example` to `.env`. Set `REHEARSAL_SECRET_KEY` to a random value, for example from `openssl rand -hex 32`.
2. Set the data and export folders if you want to store them elsewhere. WAV upload is enabled by default. To also add recordings by path on your Mac, set `REHEARSAL_LOCAL_PATH_ENABLED=true`, `COMPOSE_FILE=compose.yaml:compose.macos.yaml`, and `REHEARSAL_MAC_SOURCE_DIR` to the directory Docker Desktop can read. On Jupiter, leave the flag at `false` and omit the macOS Compose override.
3. Set the Traefik network and TLS entrypoint if your instance differs from the defaults in `.env.example`. The network must already exist. On Jupiter, set `TRAEFIK_CERTRESOLVER=letsencrypt` so Traefik obtains a certificate for the analyzer hostname.
4. Set `REHEARSAL_USERNAME` and `REHEARSAL_PASSWORD` in `.env` to choose the sign-in credentials. The defaults are `ibuetlerr` and `gugus` for local development. Set your own credentials before deploying to Jupiter.
5. Run `docker compose up --build -d` and open [rehearsal.localhost](https://rehearsal.localhost). After changing credentials, recreate the container with `docker compose up -d` and sign in again.

Mounted source WAVs are referenced in place. Uploads and SQLite project data are written to the app data bind mount. Each export batch is saved to the Mac export bind mount. Browser uploads display progress and send WAV or RF64 files in 8 MiB chunks. The default file limit is 5 GB (`REHEARSAL_UPLOAD_LIMIT=5000000000`). Allow enough free space on the data mount for the recording and its analysis files.

Create a repertoire by entering titles, uploading UTF-8 TXT or CSV, or importing the public JIBS repertoire at `https://jibs.band/repertoire`. Pick a saved repertoire when creating or editing a project.

### Optional JIBS uploads

JIBS uploads are disabled by default. Deploy the matching JIBS upload API first. In the JIBS deployment, set `JIBS_REHEARSAL_UPLOAD_TOKEN` to a dedicated random token of at least 32 characters and `JIBS_REHEARSAL_UPLOAD_MEMBER` to the ID of an active, verified member whose account will own these uploads. Use the same token as `REHEARSAL_JIBS_UPLOAD_TOKEN` in the analyzer's `.env`, set `REHEARSAL_JIBS_URL` to the JIBS HTTPS origin, and set `REHEARSAL_JIBS_UPLOAD_ENABLED=true`. Recreate the containers after changing their configuration.

From the review page, click **Upload to JIBS** below the export location. Choose a rehearsal by date and title. If the list is unavailable, enter a rehearsal number or paste its JIBS upload link. Verify the rehearsal date and song assignments, then click **Upload MP3s to JIBS**. You can retry failed tracks without duplicating successful uploads to the same rehearsal. Leave the feature flag set to `false` for independent use.

For security refreshes, update the pinned Python packages and rebuild with `docker compose build --pull --no-cache rehearsal` to pick up available Debian patches.

## Existing terminal workflow

Review continuous Zoom H4essential recordings on the Mac after rehearsal. The browser app serves only on the Mac's loopback interface. It needs no website session, internet connection at runtime, or recording-time computer.

## Install and start

Use native arm64 Python and FFmpeg. From the JIBS checkout:

```sh
brew install python@3.15 ffmpeg
cd /opt/git/jibs/tools/rehearsal-analyzer
./setup
```

Setup installs Flask and NumPy in a dedicated virtual environment in macOS Application Support. Start a review with one command:

```sh
./jibs-rehearsal-analyzer "/path/to/TrMic.WAV" --project "$HOME/Music/JIBS/rehearsal-01"
```

For a fresh review with WAV and MP3 export to the checkout's Git-ignored `rehearsal-exports/` folder, pass just the recording to the convenience launcher:

```sh
./analyze-rehearsal "/path/to/TrMic.WAV"
```

It creates a separate temporary review for each run. The terminal prints the project path, which you can use with the resume command below.

The project directory is created during import. Keep it on a local disk with space for a 128 kbps seekable listening copy (about 173 MB for three hours) plus exported WAVs (about 23 MB per selected minute). RIFF and RF64 inputs must be stereo 48 kHz IEEE 32-bit float. An optional `--database /path/to/jibs.sqlite3` selects a repertoire database. The default uses the checkout's `data/jibs.sqlite3` in read-only mode and falls back to the seed catalog when the database is absent. Add `--rehearsal ID` to prioritize that rehearsal's setlist.

Pass the same project path without a WAV argument to resume. The source must still be accessible at its original path. Stop the server with Ctrl-C.

```sh
./jibs-rehearsal-analyzer --project "$HOME/Music/JIBS/rehearsal-01"
```

Use `--no-browser` to print a local URL, or `--scan-only` to import without serving. Change `--minimum` (default 8 seconds) or `--bridge` (default 2 seconds) on a new import if needed. The detector can bridge longer gaps when quieter audio still has similar changing spectral texture and only brief drops in activity. It also checks for a tonal lead-in before each start. Set `--bridge 0` to disable gap bridging and lead-in recovery. Existing projects retain their saved takes.

## Review and export

1. Click the overview to seek. Zoom around the playhead for closer editing. Drag on the waveform to select a time range, or enter a time in seconds or as `HH:MM:SS.ssssss`.
2. Add a take from the range. Select an existing take to trim it to the range, split at the playhead, merge with the next take, or delete it. Start and end can also be edited in the table.
3. Assign the same repertoire song to group repeated takes. Leave the song Unknown when unsure, and optionally give several Unknown takes the same group label. Mark an incomplete take and add notes where needed.
4. Save the review. To export, check the takes you want and click **Export selected WAVs**. Export also saves pending edits. Each batch gets a fresh directory under the project, with a manifest and CSV. It contains only selected WAVs. The WAV audio-data bytes are copied directly from the source for the selected half-open sample range. The playback copy is an MP3 with attenuation and stays inside the local project.

Candidate boundaries combine sustained level, frequency-band movement, spectral spread, and flatness. Loud speech can be proposed as music. Quiet intros, tuning, and brief fragments may need manual edits. Candidate performance on a full JIBS rehearsal has not been established.

To export WAV and MP3 directly from the browser into the JIBS checkout, open your review with:

```sh
./jibs-rehearsal-analyzer --project "/path/to/review" \
  --export-dir /opt/git/jibs/rehearsal-exports --mp3
```

Click **Export selected WAV + MP3**. Each batch gets a new subdirectory. The MP3s use stereo 44.1 kHz at 192 kbps with peak limiting for playback. The WAVs preserve the source sample bytes.

## Test with the Zoom card

```sh
project="$(mktemp -d)/zoom-review"
./jibs-rehearsal-analyzer \
  /Volumes/ZOOM_H4E/261119_224559/261119_224559_TrMic.WAV --project "$project"
```

Confirm the overview spans 3:26. Play an automatic candidate or add one if needed. Split it at an interior playhead, merge it again, and trim its boundary by editing the seconds fields. Add a second non-overlapping range and assign both takes the same repertoire song. Mark one incomplete and select the other for export. Save and verify only the selected WAV appears in the export. Stop the server, run the resume command with `--project "$project"`, and verify both edits and the selection. Repeat with the 8-second `261119_231705_TrMic.WAV` to exercise manual review of a short test recording.

Run automated tests from this directory:

```sh
"${JIBS_REVIEW_VENV:-$HOME/Library/Application Support/JIBS Rehearsal Review/venv}/bin/python" -B -m unittest -v
```

## Project data

Versioned `session.json` stores source identity, the repertoire snapshot, original candidate bounds, and the editable takes. Each take has a stable ID, integer sample boundaries, nullable repertoire song ID, Unknown group, selection, completeness flag, and notes. Future matching and measurements can store results keyed by take ID and its source range. Preview and waveform assets are derived separately. Session saves use atomic replacement and revision checks. The analyzer reads the source and repertoire without writing to either.

## Repeat matching

### What a similarity score means

The analyzer derives octave-folded chroma and a separate bass chroma profile from spectral peaks in both channels. It normalizes feature vectors to reduce the effect of level and uses local dynamic time warping to align phrases at different tempos and with different start points. Each take contributes at most 240 analysis frames. In larger sessions, a coarse chroma profile narrows the candidate pairs.

The displayed confidence index is 84% pitch-class agreement plus 16% bass agreement, multiplied by alignment coverage to the power of 0.4. Coverage is the geometric mean of the fraction of each take spanned by the alignment. Pairs at 72% or higher qualify, and every pair within a suggested group must qualify. The card shows the weakest pair's evidence. This index is a heuristic similarity score. Different songs with similar harmonic sequences can match, and key changes, major rearrangements, weak harmony, or very short fragments can cause misses.

The private JIBS guitar fixture test uses `001_Unknown.wav` and `002_Unknown.wav` in the existing `rehearsal-exports/review-1-cc30880e/` directory. If stored elsewhere, set `JIBS_GUITAR_FIXTURE` to that directory before running the tests. The fixture remains local.
