# Song Rehearsal Analyzer requirements

## Purpose

Run the rehearsal analyzer as a standalone web app behind the existing local Traefik instance on macOS. Reuse the analyzer and review workflow copied from JIBS. Bands can use the app with their own song titles.

## Login

- Require sign-in before opening the project or repertoire pages.
- Use the dummy account `ibuetlerr` with password `gugus` for the local prototype.
- Defer Keycloak integration to a later stage. Decide separately whether public use means publishing the source for self-hosting or operating a hosted service. The dummy account is for local use.

## Projects and recordings

1. After signing in, show a list of saved projects and an option to create a new one.
2. Let the user select an existing repertoire for the project or leave it empty.
3. In the project, let the user upload a WAV through a browser form or paste the macOS path to a WAV accessible through the configured source bind mount. Translate pasted paths to the corresponding container paths and read those WAVs in place. Show a clear error when the file is outside the mount or unavailable.
4. List recordings in a table with their analysis status and an **Analyze** button for each recording. Adding a recording makes it ready for analysis. Clicking **Analyze** runs the existing analyzer and shows whether it is running, complete, or failed.
5. Let the user open a completed review and use the existing waveform playback, take editing, repeat comparison, song assignment, and export features.
6. Let the user save their work and return to the project later. Persist recordings, analysis results, review edits, and export selections across container restarts and replacements.

The initial input format is the one supported by the existing analyzer, including RIFF and RF64 recordings with stereo 48 kHz, 32-bit float audio. The upload route through Traefik should accommodate multi-gigabyte rehearsal recordings.

## Shared repertoires

- Provide a global **Repertoires** page for configuring named lists of song titles. A repertoire can be reused by multiple projects.
- Allow users to enter or paste titles in a form, upload a title list, or import from a supported JIBS website URL.
- Use the selected repertoire in the review’s song picker. Save a snapshot with each analyzed recording so changes to a shared repertoire preserve the song assignments in saved reviews.

## Exports

- Let the user export selected takes as WAV, MP3, or both.
- Preserve the original sample data in WAV exports and reuse the existing 192 kbps MP3 encoder.
- Save each batch in the configured macOS export folder. The user can open the exported files in Finder while the container is stopped.

## Container and storage

The image contains the app and its runtime dependencies. Use configurable macOS bind mounts for all runtime data.

| Mount | Access | Contents |
| --- | --- | --- |
| Source recordings | Read-only | Existing WAVs referenced in place by their mapped container paths |
| App data | Read-write | Projects, shared repertoires, uploaded WAVs, waveform data, and playback previews |
| Exports | Read-write | Export batches with WAV and MP3 files and their metadata |

Use the existing local Traefik instance. `https://rehearsal.localhost` is the proposed address, with the router configured to match the local Traefik network and entrypoint. When a mounted source is unavailable, keep the saved review accessible and report which operations require reconnecting the source.

## Open decisions

- Confirm the JIBS repertoire URL and the title-list upload format. CSV was proposed.
- Confirm the macOS directories for the three mounts and the Traefik hostname, network, and entrypoint.
- Decide whether to offer browser downloads in addition to exports in Finder.
- Decide how the app will be made public before planning authentication beyond the local prototype.
