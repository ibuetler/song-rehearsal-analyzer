import io
import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path

import numpy as np

from audio import FloatWav, RATE, STEP, candidates, features, wav_header
from review import Project, new_take, repertoire, server_app


def write_wav(path, audio):
    path.write_bytes(wav_header(len(audio)) + np.array(audio, dtype="<f4").tobytes())


class SegmentationTests(unittest.TestCase):
    def test_music_bursts_separated_by_tuning_and_quiet(self):
        seconds = 46
        t = np.arange(seconds * RATE) / RATE
        rng = np.random.default_rng(21)
        wave = rng.normal(0, .00005, len(t))
        wave += .03 * np.sin(2 * np.pi * 440 * t) * ((t >= 2) & (t < 9))
        keys = [110, 220, 155, 311, 131, 262, 175, 349]
        frequency = np.asarray(keys)[(t * 2).astype(int) % len(keys)]
        music = ((t >= 11) & (t < 23)) | ((t >= 29) & (t < 42))
        signal = .06 * np.sin(2 * np.pi * frequency * t)
        signal += .03 * np.sin(2 * np.pi * frequency * 5 * t)
        signal += .012 * np.sin(2 * np.pi * frequency * 19 * t)
        wave += music * (.6 + .4 * np.cos(2 * np.pi * 6 * t)) * signal
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "fixture.wav"
            write_wav(wav, np.column_stack((wave, np.roll(wave, 9) * .8)))
            source = FloatWav(wav)
            summary, peaks = features(source)
            self.assertEqual(peaks.shape, (seconds * RATE // STEP, 4))
            result = candidates(summary, source.frames)
            self.assertEqual(len(result), 2, result)
            for actual, expected in zip(result, ((11, 23), (29, 42))):
                for boundary, seconds in zip(actual, expected):
                    self.assertLess(abs(boundary / RATE - seconds), 1.25)

    def test_quiet_musical_gap_bridges_but_break_stays_separate(self):
        summary = np.tile([.0002, .1, 2, .001], (192, 1))
        for start, end in ((3, 15), (20, 32), (36, 48)):
            summary[start * 4:end * 4, 0] = .003
        # Alternating soft attacks and dips fail the sustained-activity gate.
        summary[15 * 4:20 * 4, 0] = .001
        summary[15 * 4:20 * 4:3, 0] = .0002
        result = candidates(summary, len(summary) * STEP)
        self.assertEqual(len(result), 2, result)
        self.assertLess(result[0][0], 15 * RATE)
        self.assertGreater(result[0][1], 20 * RATE)
        self.assertGreater(result[1][0], 35 * RATE)

    def test_soft_onset_and_long_passage_recover_without_crossing_a_break(self):
        summary = np.tile([.0002, .12, 2, .001], (64 * 4, 1))
        for start, end in ((5, 17), (29, 41), (50, 63)):
            summary[start * 4:end * 4, 0] = .003
        summary[4 * 4:5 * 4, 0] = .0004
        summary[17 * 4:29 * 4, 0] = .0004
        summary[23 * 4:24 * 4, 0] = .0002
        result = candidates(summary, len(summary) * STEP)
        self.assertEqual(len(result), 2, result)
        self.assertEqual(result[0][0], 4 * RATE)
        self.assertGreater(result[0][1], 40 * RATE)
        self.assertGreater(result[1][0], 49 * RATE)

    def test_rf64_can_seek_to_last_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "long.wav"
            n = 4 * 3600 * RATE
            header = wav_header(n)
            self.assertEqual(header[:4], b"RF64")
            original = np.array([[1.35, -.27], [-.94, .74]], dtype="<f4").tobytes()
            with wav.open("wb") as stream:
                stream.write(header)
                stream.seek(len(header) + (n - 2) * 8)
                stream.write(original)
            source = FloatWav(wav)
            self.assertEqual(source.frames, n)
            self.assertEqual(next(source.blocks(n - 2, n)), original)


class ReviewTests(unittest.TestCase):
    def test_save_reopen_and_export_exact_samples(self):
        rng = np.random.default_rng(1)
        stereo = rng.uniform(-1.5, 1.5, (RATE * 2 + 73, 2)).astype("<f4")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / "TrMic.WAV"
            write_wav(wav, stereo)
            source_content = wav.read_bytes()
            with redirect_stdout(io.StringIO()):
                project = Project.create(root / "session", wav, [
                    {"id": 2, "title": "Wicked Game", "artist": "James", "in_setlist": True},
                ])
            app = server_app(project)
            client = app.test_client()
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            token = re.search(rb'<meta name="review-token" content="([^"]+)"', response.data)[1].decode()
            response = client.get("/audio", headers={"Range": "bytes=0-127"})
            self.assertEqual(response.status_code, 206)
            self.assertEqual(len(response.data), 128)
            response.close()
            with client.get("/waveform") as response:
                self.assertEqual(response.json["step"], STEP)
            with client.get("/waveform/detail?start=73&end=74") as response:
                self.assertEqual(response.json["peaks"], [[*stereo[73].tolist(), *stereo[73].tolist()]])
            self.assertEqual(client.get("/", headers={"Host": "untrusted.local"}).status_code, 400)
            first = dict(new_take(73, RATE - 7), song_id=2, selected=True, notes="Check ending")
            second = dict(new_take(RATE + 1, 2 * RATE + 1), song_id=2, incomplete=True)
            third = dict(new_take(2 * RATE + 2, 2 * RATE + 73), group="Unidentified")
            payload = {"revision": 0, "takes": [third, first, second]}
            headers = {"X-Review-Token": token}
            self.assertEqual(client.post("/session", json=payload).status_code, 403)
            self.assertEqual(client.post("/session", json=payload, headers=headers).status_code, 200)
            self.assertEqual(client.post("/session", json=payload, headers=headers).status_code, 400)
            restored = Project(project.folder)
            self.assertEqual(restored.state["revision"], 1)
            self.assertEqual(restored.state["takes"], [first, second, third])
            self.assertEqual(restored.state["songs"][0]["title"], "Wicked Game")
            response = client.post("/export", json={"revision": 1}, headers=headers)
            self.assertEqual(response.status_code, 200, response.data)
            result = Path(response.json["directory"])
            exported, = result.glob("*.wav")
            self.assertEqual(b"".join(FloatWav(exported).blocks()), stereo[73:RATE - 7].tobytes())
            manifest = json.loads((result / "manifest.json").read_text())
            self.assertEqual(manifest["takes"][0]["song_id"], 2)
            self.assertEqual(wav.read_bytes(), source_content)
            with wav.open("ab") as stream:
                stream.write(b"changed")
            with self.assertRaisesRegex(ValueError, "original source has changed"):
                Project(project.folder)

    def test_repertoire_uses_stable_ids_and_prioritizes_setlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "catalog.sqlite3"
            with closing(sqlite3.connect(db)) as conn:
                conn.executescript("""
                  CREATE TABLE songs(id, title, artist, archived);
                  CREATE TABLE rehearsals(id);
                  CREATE TABLE rehearsal_songs(rehearsal_id, song_id);
                  INSERT INTO songs VALUES (5,'A','Artist',0),(12,'B','Other',0),(13,'C','Other',1);
                  INSERT INTO rehearsals VALUES (4);
                  INSERT INTO rehearsal_songs VALUES (4,12),(4,13);
                """)
            before = db.read_bytes()
            songs = repertoire(db, None, 4)
            self.assertEqual([(s["id"], s["in_setlist"]) for s in songs], [(12, True), (5, False)])
            self.assertEqual(db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
