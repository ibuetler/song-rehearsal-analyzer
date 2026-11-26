import itertools
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np

from audio import FloatWav, RATE
from matching import LIKELY, compare, fingerprint, suggestions
from review import Project, new_take
from test_review import write_wav


def performance(notes, seconds, scale, harmonics):
    time = np.arange(round(seconds * RATE)) / RATE
    envelope = np.minimum(1, np.minimum(time, seconds - time) * 45).clip(0) * np.exp(-.6 * time)
    notes_wave = []
    for root in notes:
        pitch = 440 * 2 ** ((root - 69) / 12)
        wave = sum((np.sin(2 * np.pi * pitch * harmonic * time) / harmonic
                    for harmonic in harmonics)) + .30 * np.sin(2 * np.pi * pitch * 1.5 * time)
        notes_wave.append(wave * envelope * scale)
    mono = np.concatenate(notes_wave)
    return np.column_stack((mono, np.roll(mono, 12) * .85))


class RepeatTests(unittest.TestCase):
    def test_different_tempo_level_timbre_and_same_duration_distractor(self):
        notes = [48, 51, 58, 56, 52, 55, 49, 57, 53, 50, 54, 59, 52, 48, 57, 49, 54, 55, 51, 53]
        with tempfile.TemporaryDirectory() as tmp:
            wave = Path(tmp) / "TrMic.WAV"
            audio = [
                performance(notes, .52, .06, (1, 2, 3)),
                performance(notes[1:-1], .7, .025, (1, 2, 4)),
                performance(list(reversed(notes)), .52, .06, (1, 2, 3)),
            ]
            offsets = list(itertools.accumulate((0, *(len(clip) for clip in audio))))
            write_wav(wave, np.concatenate(audio))
            source = FloatWav(wave)
            takes = [new_take(start, end) for start, end in zip(offsets, offsets[1:])]
            result = suggestions(source, takes)
            groups = result["groups"]
            self.assertEqual([group["members"] for group in groups], [[take["id"] for take in takes[:2]]])
            a, _, c = [fingerprint(source, t["start"], t["end"]) for t in takes]
            self.assertLess(compare(a, c)["score"], LIKELY)
            self.assertGreater(abs(result["levels"][takes[0]["id"]] - result["levels"][takes[1]["id"]]), 4)

            project = Project.create(Path(tmp) / "review", wave, [
                {"id": 2, "title": "Wicked Game", "artist": "James", "in_setlist": False},
            ])
            for take in takes[:2]:
                take.update(match_reviewed=True, match_group="approved", song_id=2)
            takes[2]["match_reviewed"] = True
            state = project.save({"revision": 0, "takes": takes})
            rescanned = project.match(state["revision"], rescan=True)
            self.assertEqual(rescanned["matching"]["groups"], [])
            self.assertEqual(Project(project.folder).state["takes"], takes)

    def test_jibs_acoustic_guitar_pair(self):
        default = Path(__file__).resolve().parents[2] / "rehearsal-exports/review-1-cc30880e"
        fixture = Path(os.environ.get("JIBS_GUITAR_FIXTURE", default))
        paths = [fixture / f"{number:03d}_Unknown.wav" for number in (1, 2)]
        if not all(path.is_file() for path in paths):
            self.skipTest("Set JIBS_GUITAR_FIXTURE to the private pair directory.")
        first, second = (FloatWav(path) for path in paths)
        a, b = (fingerprint(source, 0, source.frames) for source in (first, second))
        result = compare(a, b)
        self.assertGreaterEqual(result["score"], LIKELY, result)
        self.assertGreater(result["coverage"], .85, result)


if __name__ == "__main__":
    unittest.main()
