"""Session persistence, repertoire adapter, and loopback review server."""

import argparse
from contextlib import closing
import csv
import fcntl
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid
import webbrowser

import numpy as np
from flask import Blueprint, Flask, abort, jsonify, render_template, request, send_file, url_for
from werkzeug.serving import make_server
from werkzeug.utils import secure_filename

from audio import FloatWav, RATE, STEP, candidates, detail_peaks, features
from matching import suggestions

ROOT = Path(__file__).resolve().parents[2]


def repertoire(db, catalog, rehearsal):
    if db is None and not (ROOT / "data/jibs.sqlite3").is_file():
        songs = json.loads(catalog.read_text(encoding="utf-8"))
        return [dict(id=s["id"], title=s["title"], artist=s["artist"], in_setlist=False) for s in songs]
    db = (db or ROOT / "data/jibs.sqlite3").resolve(strict=True)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if rehearsal is not None and not conn.execute(
            "SELECT 1 FROM rehearsals WHERE id=?", (rehearsal,),
        ).fetchone():
            raise ValueError(f"Rehearsal ID {rehearsal} is absent from the repertoire database.")
        rows = conn.execute("""
            SELECT s.id,s.title,s.artist,rs.song_id IS NOT NULL AS in_setlist
            FROM songs s LEFT JOIN rehearsal_songs rs
              ON rs.song_id=s.id AND rs.rehearsal_id=?
            WHERE s.archived=0
            ORDER BY in_setlist DESC,s.title COLLATE NOCASE,s.artist COLLATE NOCASE
        """, (rehearsal,)).fetchall()
    return [dict(row) for row in rows]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def new_take(start, end):
    return dict(id=str(uuid.uuid4()), start=int(start), end=int(end), song_id=None, group="",
                selected=False, incomplete=False, notes="", match_group="", match_reviewed=False)


def validate(rows, frames, song_ids):
    if not isinstance(rows, list) or len(rows) > 20000:
        raise ValueError("Expected a list of takes.")
    clean = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid take.")
        key, start, end, song = (row.get(k) for k in ("id", "start", "end", "song_id"))
        if not isinstance(key, str) or not key or len(key) > 80 or key in seen:
            raise ValueError("Take IDs must be unique.")
        seen.add(key)
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= frames:
            raise ValueError("Each take must have valid sample boundaries inside the recording.")
        if song is not None and (type(song) is not int or song not in song_ids):
            raise ValueError("Choose a song from this repertoire or Unknown.")
        strings = {k: row.get(k, "") for k in ("group", "notes", "match_group")}
        options = {k: row.get(k, False) for k in ("selected", "incomplete", "match_reviewed")}
        if any(not isinstance(v, str) or len(v) > 2000 for v in strings.values()):
            raise ValueError("Group labels and notes must be text of at most 2,000 characters.")
        if any(type(v) is not bool for v in options.values()):
            raise ValueError("Invalid take selection or completeness flag.")
        if strings["match_group"] and not options["match_reviewed"]:
            raise ValueError("A manual group requires reviewed takes.")
        clean.append(dict(id=key, start=start, end=end, song_id=song, **strings, **options))
    clean.sort(key=lambda row: (row["start"], row["end"]))
    if any(a["end"] > b["start"] for a, b in zip(clean, clean[1:])):
        raise ValueError("Takes overlap. Trim or merge them before saving.")
    return clean


class Project:
    def __init__(self, folder, *, allow_unavailable_source=False):
        self.folder = Path(folder).resolve(strict=True)
        self.path = self.folder / "session.json"
        self.state = read_json(self.path)
        if self.state.get("version") != 1:
            raise ValueError("Unsupported review project version.")
        try:
            self.audio = FloatWav(self.state["source"]["path"])
            if self.state["source"] != self.audio.identity:
                raise ValueError("The original source has changed since this project was created.")
        except (OSError, ValueError):
            if not allow_unavailable_source:
                raise
            self.audio = None
        self.songs = {song["id"]: song for song in self.state["songs"]}
        self.state["takes"] = validate(self.state["takes"], self.state["frames"], self.songs)
        self.lock = threading.Lock()

    def require_audio(self):
        if self.audio is None:
            raise ValueError("Reconnect the original WAV to use source audio.")
        return self.audio

    @classmethod
    def create(cls, folder, source, songs, rehearsal=None, minimum=8, gap=2):
        folder = Path(folder).resolve()
        if folder.exists():
            raise ValueError("Project directory already exists. Open it without a source argument to resume.")
        audio = FloatWav(source)
        folder.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".jibs-import-", dir=folder.parent) as staging:
            root = Path(staging) / "project"
            root.mkdir()
            print("Scanning the WAV for waveform and candidate takes…", flush=True)
            summary, waveform = features(audio)
            proposals = candidates(summary, audio.frames, minimum, gap)
            peak = float(np.max(np.abs(waveform)))
            playback_gain = min(-6., -3. - 20 * math.log10(peak)) if peak else -6.
            write_json(root / "waveform.json", dict(step=STEP, peaks=waveform.clip(-1, 1).round(5).tolist()))
            print("Creating the seekable local listening copy…", flush=True)
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                "-f", "wav", "-c:a", "pcm_f32le", "-i", str(audio.path), "-map", "0:a:0",
                "-map_metadata", "-1", "-af", f"volume={playback_gain}dB", "-c:a", "libmp3lame", "-b:a", "128k",
                str(root / "playback.mp3"),
            ], check=True)
            audio.verify()
            takes = [new_take(a, b) for a, b in proposals]
            print("Looking for repeated performances…", flush=True)
            matching = suggestions(audio, takes)
            write_json(root / "session.json", dict(
                version=1, source=audio.identity, frames=audio.frames, sample_rate=RATE,
                rehearsal_id=rehearsal, songs=songs, revision=0,
                detector=dict(minimum=minimum, gap=gap, candidates=[
                    dict(start=a, end=b) for a, b in proposals
                ]),
                takes=takes, matching=matching,
            ))
            folder.mkdir()
            try:
                os.replace(root, folder)
            except OSError:
                folder.rmdir()
                raise
        return cls(folder)

    def save(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("Expected review state as an object.")
        with self.lock:
            if payload.get("revision") != self.state["revision"]:
                raise ValueError("The review changed in another tab. Reload before editing again.")
            takes = validate(payload.get("takes"), self.state["frames"], self.songs)
            state = dict(self.state, revision=self.state["revision"] + 1, takes=takes)
            write_json(self.path, state)
            self.state = state
            return state

    def match(self, revision, rescan=False):
        with self.lock:
            if revision != self.state["revision"]:
                raise ValueError("The review changed in another tab. Reload before matching.")
            original = self.state
        self.require_audio().verify()
        detector = original["detector"]
        if rescan:
            summary, _ = features(self.audio)
            fresh = candidates(summary, self.audio.frames, detector["minimum"], detector["gap"])
            detector = dict(detector, candidates=[dict(start=a, end=b) for a, b in fresh])
        matching = suggestions(self.audio, original["takes"])
        with self.lock:
            if self.state is not original:
                raise ValueError("The review changed during matching. Run matching again.")
            state = dict(original, revision=revision + 1, detector=detector, matching=matching)
            write_json(self.path, state)
            self.state = state
            return state

    def export(self, revision, export_dir=None, mp3=False, *, mp3_only=False):
        with self.lock:
            if revision != self.state["revision"]:
                raise ValueError("Save your review before exporting.")
            chosen = [take for take in self.state["takes"] if take["selected"]]
        if not chosen:
            raise ValueError("Select at least one take to export.")
        audio = self.require_audio()
        mp3 = mp3 or mp3_only
        export_root = export_dir or self.folder / "exports"
        export_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".export-", dir=export_root) as staging:
            root = Path(staging) / "takes"
            root.mkdir()
            manifest = []
            for index, take in enumerate(chosen, 1):
                song = self.songs.get(take["song_id"])
                title = song["title"] if song else take["group"] or "Unknown"
                stem = secure_filename(title)[:90] or "take"
                filename = f"{index:03d}_{stem}.wav"
                wav_path = root / filename
                audio.export(wav_path, take["start"], take["end"])
                entry = dict(filename=filename, title=title, **take)
                if mp3:
                    mp3_name = Path(filename).with_suffix(".mp3").name
                    subprocess.run([
                        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                        "-f", "wav", "-c:a", "pcm_f32le", "-i", str(wav_path),
                        "-map_metadata", "-1", "-af", "alimiter=limit=0.89:level=false:latency=true",
                        "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "192k",
                        str(root / mp3_name),
                    ], check=True)
                    if mp3_only:
                        wav_path.unlink()
                        entry["filename"] = mp3_name
                    else:
                        entry["mp3_filename"] = mp3_name
                manifest.append(entry)
            write_json(root / "manifest.json", dict(
                version=1, project_revision=revision, source=audio.identity, sample_rate=RATE,
                rehearsal_id=self.state["rehearsal_id"], takes=manifest,
            ))
            with (root / "takes.csv").open("w", newline="", encoding="utf-8") as stream:
                cells = ["filename", "title", "song_id", "start", "end", "incomplete"]
                if mp3 and not mp3_only:
                    cells.insert(1, "mp3_filename")
                writer = csv.DictWriter(stream, fieldnames=cells, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(manifest)
            destination = export_root / f"review-{revision}-{secrets.token_hex(4)}"
            os.rename(root, destination)
        return destination


def server_app(project, export_dir=None, mp3=False):
    app = Flask(__name__)
    app.config.update(TRUSTED_HOSTS=["127.0.0.1", "localhost"], MAX_CONTENT_LENGTH=8 * 1024 * 1024)
    token = secrets.token_urlsafe(32)

    @app.after_request
    def local_only(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    app.register_blueprint(review_routes(lambda: project, lambda: token, export_dir, mp3))
    return app


def review_routes(
    load_project, token, export_dir=None, mp3=False, *, mp3_only=False,
    export_display_dir=None, back_url=lambda: None, export_links=None,
):
    routes = Blueprint("review", __name__)

    @routes.errorhandler(ValueError)
    def invalid(error):
        return jsonify(error=str(error)), 400

    @routes.errorhandler(subprocess.SubprocessError)
    @routes.errorhandler(OSError)
    def disk_error(error):
        return jsonify(error=str(error)), 500

    @routes.get("/")
    def index(**route_args):
        project = load_project()
        return render_template(
            "review.html", token=token(), mp3=mp3, mp3_only=mp3_only,
            review_url=url_for(".index", **request.view_args), back_url=back_url(),
            export_result=export_links(project) if export_links else None,
            source_available=project.audio is not None,
        )

    @routes.get("/session")
    def session(**route_args):
        return jsonify(load_project().state)

    @routes.get("/waveform")
    def waveform(**route_args):
        return send_file(load_project().folder / "waveform.json", mimetype="application/json")

    @routes.get("/waveform/detail")
    def waveform_detail(**route_args):
        start, end = (request.args.get(key, type=int) for key in ("start", "end"))
        if start is None or end is None:
            raise ValueError("Waveform detail requires start and end samples.")
        return jsonify(detail_peaks(load_project().require_audio(), start, end))

    @routes.get("/audio")
    def audio(**route_args):
        return send_file(load_project().folder / "playback.mp3", mimetype="audio/mpeg", conditional=True)

    def mutation():
        expected = token()
        if not expected or not secrets.compare_digest(request.headers.get("X-Review-Token", "").encode(), expected.encode()):
            abort(403)
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object.")
        return payload

    @routes.post("/session")
    def save(**route_args):
        payload = mutation()
        return jsonify(load_project().save(payload))

    @routes.post("/match")
    def match(**route_args):
        payload = mutation()
        return jsonify(load_project().match(payload.get("revision"), payload.get("rescan") is True))

    @routes.post("/export")
    def export(**route_args):
        payload = mutation()
        project = load_project()
        destination = project.export(payload.get("revision"), export_dir, mp3, mp3_only=mp3_only)
        display = export_display_dir / destination.name if export_display_dir is not None else destination
        links = export_links(project, destination.name) if export_links else {}
        return jsonify(directory=str(display), mp3=mp3 or mp3_only, mp3_only=mp3_only, **links)

    return routes


def main():
    cli = argparse.ArgumentParser(description="Review a Zoom H4essential recording in a local browser.")
    cli.add_argument("source", type=Path, nargs="?", help="Source 48 kHz stereo float WAV (omit to resume)")
    cli.add_argument("--project", type=Path, required=True, help="New or existing local project directory")
    cli.add_argument("--database", type=Path, help="Optional JIBS SQLite path, opened read-only")
    cli.add_argument("--rehearsal", type=int, help="Optional JIBS rehearsal ID for setlist ordering")
    cli.add_argument("--minimum", type=float, default=8, help="Minimum candidate duration in seconds")
    cli.add_argument("--bridge", type=float, default=2, help="Bridge candidate gaps of up to this many seconds")
    cli.add_argument("--export-dir", type=Path, help="Parent directory for browser export batches")
    cli.add_argument("--mp3", action="store_true", help="Export 192 kbps MP3 copies alongside the WAVs")
    run_mode = cli.add_mutually_exclusive_group()
    run_mode.add_argument("--no-browser", action="store_true", help="Print the local URL without opening it")
    run_mode.add_argument("--scan-only", action="store_true", help="Create or validate the project without serving it")
    args = cli.parse_args()
    try:
        if (not math.isfinite(args.minimum) or args.minimum <= 0 or
                not math.isfinite(args.bridge) or args.bridge < 0):
            raise ValueError("Set a positive minimum and a nonnegative bridge duration.")
        if (args.source or args.mp3) and not shutil.which("ffmpeg"):
            raise ValueError("Install FFmpeg and put it on PATH.")
        if args.source:
            if args.rehearsal is not None and args.database is None and not (ROOT / "data/jibs.sqlite3").is_file():
                raise ValueError("--rehearsal requires a repertoire database.")
            project = Project.create(
                args.project, args.source, repertoire(args.database, ROOT / "website/catalog.json", args.rehearsal),
                args.rehearsal, args.minimum, args.bridge,
            )
        else:
            project = Project(args.project)
        print(f"{len(project.state['takes'])} takes in {project.folder}", flush=True)
        if not args.scan_only:
            with (project.folder / ".review.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise ValueError("This project is already open in another analyzer process.") from error
                project = Project(project.folder)
                server = make_server("127.0.0.1", 0, server_app(project, args.export_dir.resolve() if args.export_dir else None, args.mp3),
                                     threaded=True)
                if "matching" not in project.state:
                    print("Looking for repeated performances…", flush=True)
                    project.match(project.state["revision"])
                url = f"http://127.0.0.1:{server.server_port}/"
                print(f"Review at {url} (Ctrl-C to stop)", flush=True)
                if not args.no_browser:
                    threading.Timer(.25, webbrowser.open, args=(url,)).start()
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    server.server_close()
        return 0
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"jibs-rehearsal-analyzer: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
