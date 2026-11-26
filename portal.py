"""Persistent project and recording intake for the local rehearsal portal."""

import csv
import fcntl
import hashlib
import hmac
import io
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from flask import (
    Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for,
)
import requests
from werkzeug.exceptions import RequestEntityTooLarge

from audio import FloatWav
from review import Project, read_json, review_routes, write_json

JIBS_URLS = {"https://jibs.band/repertoire", "https://www.jibs.band/repertoire"}
FORM_LIMIT = 1024 * 1024
UPLOAD_CHUNK = 8 * FORM_LIMIT
EXPORT_BATCH = re.compile(r"review-\d+-[0-9a-f]{8}")


def playlist_tracks(folder, source_identity):
    if not EXPORT_BATCH.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
        return []
    manifest = folder / "manifest.json"
    if manifest.is_symlink():
        return []
    try:
        batch = read_json(manifest)
    except (OSError, ValueError):
        return []
    if not isinstance(batch, dict) or batch.get("source") != source_identity:
        return []
    takes = batch.get("takes")
    if not isinstance(takes, list):
        return []
    tracks = []
    for take in takes:
        if not isinstance(take, dict):
            continue
        filename = take.get("mp3_filename") or take.get("filename")
        if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".mp3"):
            continue
        path = folder / filename
        if path.is_file() and not path.is_symlink():
            tracks.append({"filename": filename, "title": take.get("title") or path.stem})
    return tracks


class RepertoirePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_heading = False
        self.title = None
        self.titles = []

    def handle_starttag(self, tag, attrs):
        if tag == "div" and "repertoire-song-heading" in (dict(attrs).get("class") or "").split():
            self.in_heading = True
        if tag == "h2" and self.in_heading:
            self.title = []

    def handle_data(self, data):
        if self.title is not None:
            self.title.append(data)

    def handle_endtag(self, tag):
        if tag == "h2" and self.title is not None:
            self.titles.append("".join(self.title))
            self.title = None
        if tag == "div":
            self.in_heading = False


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def jibs_titles(url):
    if url not in JIBS_URLS:
        raise ValueError("Use the public JIBS URL https://jibs.band/repertoire.")
    try:
        with build_opener(NoRedirect()).open(url, timeout=10) as response:
            body = response.read(2 * FORM_LIMIT + 1)
            if len(body) > 2 * FORM_LIMIT:
                raise ValueError("The JIBS repertoire page exceeds the import limit.")
            parser = RepertoirePage()
            parser.feed(body.decode(response.headers.get_content_charset() or "utf-8"))
    except (URLError, OSError, UnicodeError) as error:
        raise ValueError("Could not read the public JIBS repertoire.") from error
    if not parser.titles:
        raise ValueError("No song titles were found on the JIBS repertoire page.")
    return parser.titles


def repertoire_titles():
    titles = request.form.get("titles", "").splitlines()
    file = request.files.get("title_file")
    if file and file.filename:
        try:
            raw = file.stream.read(FORM_LIMIT + 1)
            if len(raw) > FORM_LIMIT:
                raise ValueError("Title files must be smaller than 1 MiB.")
            content = raw.decode("utf-8-sig")
            if file.filename.lower().endswith(".csv"):
                rows = csv.reader(io.StringIO(content), strict=True)
                imported = [row[0] for row in rows if row]
                if imported and imported[0].strip().casefold() in {"title", "song"}:
                    imported.pop(0)
                titles.extend(imported)
            elif file.filename.lower().endswith(".txt"):
                titles.extend(content.splitlines())
            else:
                raise ValueError("Upload a UTF-8 TXT or CSV file.")
        except (UnicodeError, csv.Error) as error:
            raise ValueError("Could not read the title file as UTF-8 text or CSV.") from error
    link = request.form.get("jibs_url", "").strip()
    if link:
        titles.extend(jibs_titles(link))
    titles = list(dict.fromkeys(title.strip() for title in titles if title.strip()))
    if not titles or len(titles) > 5000 or any(len(title) > 300 for title in titles):
        raise ValueError("Enter 1 to 5,000 song titles of up to 300 characters each.")
    return titles


def create_app():
    app = Flask(__name__)
    upload_limit = int(os.environ.get("REHEARSAL_UPLOAD_LIMIT", 5_000_000_000))
    app.config.update(
        SECRET_KEY=os.environ["REHEARSAL_SECRET_KEY"],
        SESSION_COOKIE_SECURE=os.environ.get("REHEARSAL_SECURE_COOKIE", "1") == "1",
        SESSION_COOKIE_SAMESITE="Lax",
        TRUSTED_HOSTS=[os.environ.get("REHEARSAL_HOST", "rehearsal.localhost"), "localhost", "127.0.0.1"],
        MAX_CONTENT_LENGTH=upload_limit + FORM_LIMIT,
        MAX_FORM_PARTS=16,
    )
    data = Path(os.environ.get("REHEARSAL_DATA", "/data"))
    uploads = data / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    analysis = data / "analysis"
    analysis.mkdir(exist_ok=True)
    exports = Path(os.environ.get("REHEARSAL_EXPORTS", "/exports")).resolve()
    mac_exports = Path(os.environ.get("REHEARSAL_MAC_EXPORT_DIR", "./local-exports"))
    jibs_upload = os.environ.get("REHEARSAL_JIBS_UPLOAD_ENABLED", "false").lower() == "true"
    jibs_origin = os.environ.get("REHEARSAL_JIBS_URL", "https://jibs.band").rstrip("/")
    jibs_token = os.environ.get("REHEARSAL_JIBS_UPLOAD_TOKEN", "")
    host_source = Path(os.environ.get("REHEARSAL_MAC_SOURCE_DIR", "/Volumes"))
    local_path_enabled = os.environ.get("REHEARSAL_LOCAL_PATH_ENABLED", "false").strip().lower() == "true"
    source = Path(os.environ.get("REHEARSAL_SOURCE", "/recordings")).resolve()
    username = os.environ.get("REHEARSAL_USERNAME", "ibuetlerr")
    password = os.environ.get("REHEARSAL_PASSWORD", "gugus")
    credentials = (username + "\0" + password).encode()
    login_stamp = hmac.new(app.secret_key.encode(), credentials, hashlib.sha256).hexdigest()

    def db():
        if "db" not in g:
            g.db = sqlite3.connect(data / "portal.sqlite3")
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(error):
        review_lock = g.pop("review_lock", None)
        if review_lock is not None:
            review_lock.close()
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    with app.app_context():
        with db() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS repertoires (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    titles TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    repertoire_id INTEGER REFERENCES repertoires(id)
                );
                CREATE TABLE IF NOT EXISTS recordings (
                    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
                    name TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL,
                    bytes INTEGER NOT NULL, frames INTEGER NOT NULL,
                    UNIQUE(project_id, kind, path)
                );
            """)

    @app.before_request
    def authenticate():
        if session.get("user") and session.get("login_stamp") != login_stamp:
            session.clear()
        if request.endpoint not in {"login", "static"} and not session.get("user"):
            if request.endpoint == "upload_wav_chunk":
                return jsonify(error="Your session expired. Sign in again and retry the upload."), 401
            return redirect(url_for("login"))
        if request.method == "POST":
            if request.blueprint == "review":
                request.max_content_length = 8 * FORM_LIMIT
                return
            if request.endpoint == "upload_wav_chunk":
                request.max_content_length = UPLOAD_CHUNK
                supplied = request.headers.get("X-Upload-Token", "")
            else:
                if request.endpoint != "add_recording":
                    request.max_content_length = FORM_LIMIT + 64 * 1024
                supplied = request.form.get("csrf", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
                if request.endpoint == "upload_wav_chunk":
                    return jsonify(error="This upload form expired. Reload the page and try again."), 403
                abort(400, "This form expired. Reload the page and try again.")

    @app.context_processor
    def form_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return {"csrf": session["csrf"], "mac_source": host_source, "local_path_enabled": local_path_enabled,
                "upload_limit": upload_limit, "upload_chunk": UPLOAD_CHUNK}

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; form-action 'self'; frame-ancestors 'none'; "
            "object-src 'none'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(error):
        if request.endpoint == "upload_wav_chunk":
            return jsonify(error="The upload chunk exceeds the server limit."), 413
        return render_template("portal/error.html", message="The upload exceeds the size limit."), 413

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("user"):
            return redirect(url_for("projects"))
        if request.method == "POST":
            valid_user = hmac.compare_digest(request.form.get("username", "").encode(), username.encode())
            valid_password = hmac.compare_digest(request.form.get("password", "").encode(), password.encode())
            if valid_user and valid_password:
                session.clear()
                session["user"] = username
                session["login_stamp"] = login_stamp
                return redirect(url_for("projects"))
            return render_template("portal/login.html", error="Incorrect username or password."), 401
        return render_template("portal/login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    def name_field():
        name = request.form.get("name", "").strip()
        if not 1 <= len(name) <= 120:
            raise ValueError("Enter a name of up to 120 characters.")
        return name

    def repertoire_id():
        selection = request.form.get("repertoire_id", "")
        if not selection:
            return None
        row = db().execute("SELECT id FROM repertoires WHERE id = ?", (selection,)).fetchone()
        if row is None:
            raise ValueError("Choose an existing repertoire.")
        return row["id"]

    def all_repertoires():
        return db().execute("SELECT * FROM repertoires ORDER BY name COLLATE NOCASE").fetchall()

    @app.route("/", methods=["GET", "POST"])
    def projects():
        if request.method == "POST":
            try:
                with db() as connection:
                    result = connection.execute(
                        "INSERT INTO projects (name, repertoire_id) VALUES (?, ?)",
                        (name_field(), repertoire_id()),
                    )
                return redirect(url_for("project", project_id=result.lastrowid))
            except ValueError as error:
                flash(str(error), "error")
        rows = db().execute("""
            SELECT p.*, r.name AS repertoire, COUNT(a.id) AS recording_count
            FROM projects p LEFT JOIN repertoires r ON r.id = p.repertoire_id
            LEFT JOIN recordings a ON a.project_id = p.id
            GROUP BY p.id ORDER BY p.id DESC
        """).fetchall()
        return render_template("portal/projects.html", projects=rows, repertoires=all_repertoires())

    def get_project(project_id):
        row = db().execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            abort(404)
        return row

    def analysis_status(recording_id):
        folder = analysis / str(recording_id)
        session_file = folder / "review/session.json"
        marker = folder / "status.json"
        if not marker.is_file():
            return {"label": "Added"}
        with (folder / "analysis.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"label": "Analyzing…", "running": True}
            if session_file.is_file():
                count = len(read_json(session_file)["takes"])
                return {"label": "Analyzed", "detail": f"{count} candidate take{'s' if count != 1 else ''}", "complete": True}
            return {"label": "Analysis failed", "detail": read_json(marker)["detail"], "retry": True}

    def get_recording(project_id, recording_id):
        row = db().execute(
            "SELECT * FROM recordings WHERE project_id = ? AND id = ?", (project_id, recording_id),
        ).fetchone()
        if row is None:
            abort(404)
        return row

    def load_review():
        project_id = request.view_args["project_id"]
        recording_id = request.view_args["recording_id"]
        get_recording(project_id, recording_id)
        folder = analysis / str(recording_id) / "review"
        if not (folder / "session.json").is_file():
            abort(404)
        if request.method == "POST":
            lock = (folder / ".review.lock").open("a")
            g.review_lock = lock
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("Another review update is running. Try again in a moment.") from error
        try:
            return Project(folder, allow_unavailable_source=True)
        except OSError as error:
            raise ValueError("Could not read the saved review files.") from error

    def export_batches(identity):
        batches = []
        for folder in exports.glob("review-*"):
            tracks = playlist_tracks(folder, identity)
            if tracks:
                batches.append((folder.stat().st_mtime_ns, folder.name, tracks))
        return sorted(batches, reverse=True)

    def review_export_links(project, batch=None):
        latest = batch is None
        if latest:
            batches = export_batches(project.state["source"])
            if not batches:
                return None
            batch = batches[0][1]
        links = {
            "playlist_url": url_for("playlists", batch=batch, **request.view_args),
            "download_url": url_for("playlist_download", batch=batch, **request.view_args),
            "jibs_url": url_for("jibs_upload_form", batch=batch, **request.view_args) if jibs_upload else None,
        }
        if latest:
            links["directory"] = str(mac_exports / batch)
        return links

    app.register_blueprint(review_routes(
        load_review, lambda: form_token()["csrf"] if request.method == "GET" else session.get("csrf", ""),
        export_dir=exports, mp3_only=True,
        export_display_dir=mac_exports,
        back_url=lambda: url_for("project", project_id=request.view_args["project_id"]),
        export_links=review_export_links,
    ), url_prefix="/projects/<int:project_id>/recordings/<int:recording_id>/review")

    def playlist_recording(project_id, recording_id):
        recording = get_recording(project_id, recording_id)
        review = analysis / str(recording_id) / "review/session.json"
        if not review.is_file():
            abort(404)
        return recording, read_json(review)["source"]

    @app.get("/projects/<int:project_id>/recordings/<int:recording_id>/playlists")
    def playlists(project_id, recording_id):
        recording, identity = playlist_recording(project_id, recording_id)
        batches = export_batches(identity)
        selected = request.args.get("batch")
        if batches and not any(batch == selected for _, batch, _ in batches):
            selected = batches[0][1]
        return render_template(
            "portal/playlists.html", project_id=project_id, recording=recording, batches=batches,
            selected_batch=selected,
        )

    @app.get("/projects/<int:project_id>/recordings/<int:recording_id>/playlists/<batch>/<filename>")
    def playlist_audio(project_id, recording_id, batch, filename):
        _, identity = playlist_recording(project_id, recording_id)
        folder = exports / batch
        if not any(track["filename"] == filename for track in playlist_tracks(folder, identity)):
            abort(404)
        return send_file(folder / filename, mimetype="audio/mpeg", conditional=True)

    @app.get("/projects/<int:project_id>/recordings/<int:recording_id>/playlists/<batch>/download.zip")
    def playlist_download(project_id, recording_id, batch):
        _, identity = playlist_recording(project_id, recording_id)
        folder = exports / batch
        tracks = playlist_tracks(folder, identity)
        if not tracks:
            abort(404)
        archive = tempfile.TemporaryFile()
        try:
            with ZipFile(archive, "w", compression=ZIP_STORED) as bundle:
                for track in tracks:
                    filename = track["filename"]
                    bundle.write(folder / filename, arcname=filename)
            size = archive.tell()
            archive.seek(0)
            response = send_file(
                archive, mimetype="application/zip", as_attachment=True,
                download_name=f"{batch}.zip", conditional=False,
            )
            response.content_length = size
            return response
        except FileNotFoundError:
            archive.close()
            abort(404)
        except Exception:
            archive.close()
            raise

    def jibs_request(method, path, **kwargs):
        origin = urlsplit(jibs_origin)
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.path or origin.query or origin.fragment or len(jibs_token) < 32):
            raise ValueError("Configure a JIBS HTTPS origin and an upload token in .env.")
        try:
            result = requests.request(
                method, f"{jibs_origin}/api/v1/rehearsals/{path}", allow_redirects=False,
                headers={"Authorization": f"Bearer {jibs_token}"}, timeout=(10, 150), **kwargs,
            )
        except requests.RequestException as error:
            raise ValueError("Could not reach the JIBS upload API.") from error
        return result

    def jibs_batch(project_id, recording_id, batch):
        if not jibs_upload:
            abort(404)
        recording, identity = playlist_recording(project_id, recording_id)
        folder = exports / batch
        tracks = playlist_tracks(folder, identity)
        if not tracks:
            abort(404)
        return recording, folder, tracks

    @app.get("/projects/<int:project_id>/recordings/<int:recording_id>/playlists/<batch>/jibs")
    def jibs_upload_form(project_id, recording_id, batch):
        recording, _, tracks = jibs_batch(project_id, recording_id, batch)
        target = None
        rehearsal_options = None
        try:
            listing = jibs_request("GET", "recording-targets")
            if listing.status_code == 200:
                rehearsal_options = listing.json()["rehearsals"]
        except (ValueError, KeyError, TypeError):
            pass
        rehearsal = request.args.get("rehearsal", "").strip()
        if rehearsal:
            try:
                match = re.fullmatch(
                    r"(?:[1-9][0-9]{0,17}|"
                    + re.escape(jibs_origin)
                    + r"/mitglieder/proben/([1-9][0-9]{0,17})(?:/aufnahmen/hochladen)?/?)",
                    rehearsal,
                )
                if not match:
                    raise ValueError("Enter a JIBS rehearsal number or paste its rehearsal upload link.")
                rid = int(match.group(1) or rehearsal)
                response = jibs_request("GET", f"{rid}/recording-target")
                if response.status_code != 200:
                    raise ValueError(
                        f"JIBS could not open rehearsal {rid} (HTTP {response.status_code}). "
                        "Check the rehearsal number and the upload API configuration."
                    )
                target = response.json()
                for track in tracks:
                    matches = [
                        song["id"] for song in target["songs"]
                        if song["title"].strip().casefold() == track["title"].strip().casefold()
                    ]
                    track["song_id"] = matches[0] if len(matches) == 1 else None
            except (ValueError, KeyError, TypeError) as error:
                target = None
                flash(str(error), "error")
        return render_template(
            "portal/jibs_upload.html", project_id=project_id, recording=recording, batch=batch,
            tracks=tracks, rehearsal=rehearsal, target=target, rehearsal_options=rehearsal_options,
        )

    @app.post("/projects/<int:project_id>/recordings/<int:recording_id>/playlists/<batch>/jibs/<int:rid>")
    def jibs_upload_track(project_id, recording_id, batch, rid):
        _, folder, tracks = jibs_batch(project_id, recording_id, batch)
        filename = request.form.get("filename")
        song_id = request.form.get("song_id", type=int)
        if not song_id or not any(track["filename"] == filename for track in tracks):
            return jsonify(error="Select a song for a track in this export batch."), 400
        path = folder / filename
        try:
            with path.open("rb") as audio:
                if os.fstat(audio.fileno()).st_size > 100 * 1024**2:
                    return jsonify(error="JIBS accepts recordings up to 100 MB."), 422
                key = hashlib.sha256(f"{rid}/{batch}/{filename}".encode()).hexdigest()[:32]
                result = jibs_request(
                    "POST", f"{rid}/recordings/{song_id}",
                    data={"upload_key": key}, files={"audio": (filename, audio, "audio/mpeg")},
                )
        except (OSError, ValueError) as error:
            return jsonify(error=str(error)), 502
        if result.status_code == 204:
            return "", 204
        try:
            error = result.json().get("error")
        except (ValueError, AttributeError):
            error = None
        return jsonify(error=error or f"JIBS rejected the upload (HTTP {result.status_code})."), 422

    @app.post("/projects/<int:project_id>/recordings/<int:recording_id>/analyze")
    def analyze_recording(project_id, recording_id):
        project = get_project(project_id)
        recording = get_recording(project_id, recording_id)
        folder = analysis / str(recording_id)
        folder.mkdir(exist_ok=True)
        lock = (folder / "analysis.lock").open("a")
        target = folder / "review"
        marker = folder / "status.json"
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return redirect(url_for("project", project_id=project_id))

        def run():
            with lock:
                try:
                    mounted = recording["kind"] == "Mounted source"
                    root = (source if mounted else uploads).resolve()
                    base = source if mounted else data
                    path = (base / recording["path"]).resolve(strict=True)
                    if not path.is_relative_to(root) or not path.is_file():
                        raise ValueError("The source WAV is outside its storage folder or unavailable.")
                    Project.create(target, path, songs)
                except FileNotFoundError:
                    write_json(marker, {"detail": "The source WAV or FFmpeg is unavailable."})
                except ValueError as error:
                    write_json(marker, {"detail": str(error)})
                except Exception:
                    app.logger.exception("Recording analysis failed for recording %s", recording_id)
                    write_json(marker, {"detail": "Could not analyze the WAV. Check the container logs and available disk space."})

        try:
            if (target / "session.json").is_file():
                lock.close()
                return redirect(url_for("project", project_id=project_id))
            repertoire = db().execute(
                "SELECT titles FROM repertoires WHERE id = ?", (project["repertoire_id"],),
            ).fetchone()
            titles = repertoire["titles"].splitlines() if repertoire else []
            songs = [
                dict(id=index, title=title, artist="", in_setlist=False)
                for index, title in enumerate(titles, 1)
            ]
            # Project.create publishes a finished review atomically.
            if target.is_dir():
                target.rmdir()
            write_json(marker, {"detail": "Analysis was interrupted. Click Retry to start again."})
            threading.Thread(target=run, daemon=True, name=f"analysis-{recording_id}").start()
        except Exception:
            lock.close()
            raise
        return redirect(url_for("project", project_id=project_id))

    @app.get("/projects/<int:project_id>")
    def project(project_id):
        row = get_project(project_id)
        recordings = db().execute(
            "SELECT * FROM recordings WHERE project_id = ? ORDER BY id", (project_id,),
        ).fetchall()
        statuses = {recording["id"]: analysis_status(recording["id"]) for recording in recordings}
        template = "portal/_recordings.html" if request.args.get("recordings_only") == "1" else "portal/project.html"
        return render_template(template, project=row, recordings=recordings, statuses=statuses)

    @app.route("/projects/<int:project_id>/edit", methods=["GET", "POST"])
    def edit_project(project_id):
        row = get_project(project_id)
        if request.method == "POST":
            try:
                with db() as connection:
                    connection.execute(
                        "UPDATE projects SET name = ?, repertoire_id = ? WHERE id = ?",
                        (name_field(), repertoire_id(), project_id),
                    )
                flash("Project saved.")
                return redirect(url_for("project", project_id=project_id))
            except ValueError as error:
                flash(str(error), "error")
        return render_template("portal/edit_project.html", project=row, repertoires=all_repertoires())

    def save_recording(project_id, name, kind, path, wav):
        with db() as connection:
            connection.execute("""
                INSERT INTO recordings (project_id, name, kind, path, bytes, frames)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (project_id, name, kind, str(path), wav.identity["bytes"], wav.frames))

    @app.post("/projects/<int:project_id>/wav-uploads/<uuid:upload_id>")
    def upload_wav_chunk(project_id, upload_id):
        get_project(project_id)
        offset = request.args.get("offset", type=int)
        total = request.args.get("total", type=int)
        length = request.content_length
        if total is not None and total > upload_limit:
            return jsonify(error=f"WAV files must be at most {upload_limit / 1e9:g} GB."), 413
        if offset is None or total is None or length is None or not (
            0 <= offset < total and 0 < length <= UPLOAD_CHUNK and offset + length <= total
        ):
            return jsonify(error="Invalid upload chunk."), 400

        folder = uploads / str(project_id)
        folder.mkdir(exist_ok=True)
        if offset == 0:
            cutoff = time.time() - 86400
            for old in folder.glob(".*.part"):
                try:
                    if old.stat().st_mtime < cutoff:
                        with old.open("rb") as stream:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            if os.fstat(stream.fileno()).st_mtime < cutoff:
                                old.unlink(missing_ok=True)
                except (FileNotFoundError, BlockingIOError):
                    continue
        partial = folder / f".{upload_id.hex}.part"
        destination = folder / f"{upload_id.hex}.wav"
        complete = offset + length == total
        try:
            with partial.open("xb" if offset == 0 else "r+b") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if stream.seek(0, os.SEEK_END) != offset:
                    return jsonify(error="Upload chunks arrived out of order."), 409
                try:
                    remaining = length
                    # A read after the final byte can hit Werkzeug's exact request limit.
                    while remaining:
                        block = request.stream.read(min(FORM_LIMIT, remaining))
                        if not block:
                            raise ValueError("The WAV upload was interrupted.")
                        stream.write(block)
                        remaining -= len(block)
                    stream.flush()
                    if complete:
                        wav = FloatWav(partial)
                        name = Path(request.args.get("filename", "").replace(chr(92), "/")).name
                        os.link(partial, destination)
                        try:
                            save_recording(project_id, (name or "recording.wav")[:255],
                                           "Upload", destination.relative_to(data), wav)
                        except Exception:
                            destination.unlink()
                            raise
                except Exception:
                    partial.unlink(missing_ok=True)
                    raise
                if complete:
                    partial.unlink()
        except (FileExistsError, FileNotFoundError, BlockingIOError):
            return jsonify(error="This upload is unavailable. Start the upload again."), 409
        except ValueError as error:
            return jsonify(error=str(error)), 422
        except (OSError, sqlite3.Error):
            app.logger.exception("WAV upload failed")
            return jsonify(error="Could not store the WAV. Check available disk space."), 500
        if complete:
            flash("Recording added.")
            return jsonify(url=url_for("project", project_id=project_id)), 201
        return "", 204

    @app.post("/projects/<int:project_id>/recordings")
    def add_recording(project_id):
        get_project(project_id)
        pasted = request.form.get("path", "").strip()
        upload = request.files.get("wav")
        uploaded = None
        try:
            if upload and upload.filename:
                folder = uploads / str(project_id)
                folder.mkdir(exist_ok=True)
                destination = folder / f"{uuid4().hex}.wav"
                with tempfile.NamedTemporaryFile(dir=folder) as staged:
                    shutil.copyfileobj(upload.stream, staged)
                    staged.flush()
                    wav = FloatWav(staged.name)
                    if wav.identity["bytes"] > upload_limit:
                        raise ValueError(f"WAV files must be at most {upload_limit / 1e9:g} GB.")
                    # Publish only after the complete upload passes validation.
                    os.link(staged.name, destination)
                    uploaded = destination
                name = Path(upload.filename.replace(chr(92), "/")).name
                kind, path = "Upload", destination.relative_to(data)
            else:
                if not local_path_enabled:
                    raise ValueError("Upload a WAV file. Import by local path is disabled.")
                if not pasted:
                    raise ValueError("Choose a WAV file or enter its macOS path.")
                try:
                    relative = Path(pasted).relative_to(host_source)
                    resolved = (source / relative).resolve(strict=True)
                    path = resolved.relative_to(source)
                except (OSError, ValueError, RuntimeError) as error:
                    raise ValueError("Choose an available file inside the configured source mount.") from error
                if not resolved.is_file():
                    raise ValueError("The path must point to a WAV file.")
                wav = FloatWav(resolved)
                name, kind = resolved.name, "Mounted source"
            save_recording(project_id, name, kind, path, wav)
        except (ValueError, OSError, sqlite3.IntegrityError) as error:
            if uploaded is not None:
                uploaded.unlink(missing_ok=True)
            if isinstance(error, sqlite3.IntegrityError):
                message = "This recording is already in the project."
            elif isinstance(error, OSError):
                app.logger.exception("Recording intake failed")
                message = "Could not read or store the WAV. Check the mount and available space."
            else:
                message = str(error)
            flash(message, "error")
        else:
            flash("Recording added.")
        return redirect(url_for("project", project_id=project_id))

    @app.get("/repertoires")
    def repertoires():
        return render_template("portal/repertoires.html", repertoires=all_repertoires())

    @app.route("/repertoires/new", methods=["GET", "POST"])
    @app.route("/repertoires/<int:entry_id>", methods=["GET", "POST"])
    def edit_repertoire(entry_id=None):
        row = None
        if entry_id is not None:
            row = db().execute("SELECT * FROM repertoires WHERE id = ?", (entry_id,)).fetchone()
            if row is None:
                abort(404)
        if request.method == "POST":
            try:
                name = name_field()
                titles = "\n".join(repertoire_titles())
                with db() as connection:
                    if row is None:
                        connection.execute("INSERT INTO repertoires (name, titles) VALUES (?, ?)", (name, titles))
                    else:
                        connection.execute("UPDATE repertoires SET name = ?, titles = ? WHERE id = ?", (name, titles, entry_id))
                flash("Repertoire saved.")
                return redirect(url_for("repertoires"))
            except sqlite3.IntegrityError:
                flash("A repertoire with this name already exists.", "error")
            except ValueError as error:
                flash(str(error), "error")
        return render_template("portal/repertoire.html", entry=row)

    return app
