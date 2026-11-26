"""Tempo-tolerant repeat suggestions for takes from a single rehearsal."""

from dataclasses import dataclass
import math

import numpy as np

from audio import RATE

LIKELY = .72
MAX_FRAMES = 240
HOP = RATE // 8
FFT = 16384
WINDOW = np.hanning(8192)
HZ = np.fft.rfftfreq(FFT, 1 / RATE)
BINS = np.flatnonzero((HZ >= 65) & (HZ <= 2500))
NOTES = np.rint(69 + 12 * np.log2(HZ[BINS] / 440)).astype(int)
CHROMA = np.eye(12)[NOTES % 12]


@dataclass
class Fingerprint:
    chroma: np.ndarray
    bass: np.ndarray
    profile: np.ndarray
    rms: float


def normalized(rows):
    return rows / np.maximum(np.linalg.norm(rows, axis=-1, keepdims=True), 1e-12)


def fingerprint(source, start, end):
    stride = HOP * max(1, math.ceil((end - start) / HOP / MAX_FRAMES))
    size = math.ceil((end - start) / stride)
    chroma = np.zeros((size, 12), dtype=np.float64)
    bass = np.zeros_like(chroma)
    power = 0.
    offset = 0
    # Positions are computed globally. Reads are small even for a multi-hour take.
    with source.path.open("rb") as stream:
        for data in source.blocks(start, end, frames=RATE * 4):
            block = np.frombuffer(data, dtype="<f4").reshape(-1, 2)
            power += np.square(block, dtype=np.float64).sum()
            for i in range(math.ceil(offset / stride), math.ceil((offset + len(block)) / stride)):
                center = i * stride + min(stride // 2, end - start - i * stride - 1)
                a, b = max(0, center - 4096), min(end - start, center + 4096)
                if offset <= a and b <= offset + len(block):
                    frame = block[a - offset:b - offset]
                else:
                    stream.seek(source.offset + (start + a) * 8)
                    frame = np.frombuffer(stream.read((b - a) * 8), dtype="<f4").reshape(-1, 2)
                windowed = frame * WINDOW[:len(frame), None]
                spectrum = np.sqrt(np.sum(np.abs(np.fft.rfft(windowed, n=FFT, axis=0)) ** 2, axis=1))
                energy = spectrum[BINS]
                # Favor sinusoidal peaks over spectral leakage and transients.
                peaks = (energy > spectrum[BINS - 1]) & (energy >= spectrum[BINS + 1])
                weight = np.sqrt(energy * peaks)
                chroma[i] = weight @ CHROMA
                bass[i] = (weight * (HZ[BINS] < 330)) @ CHROMA
            offset += len(block)
    rms = math.sqrt(power / (2 * (end - start)))
    raw = normalized(chroma)
    bass = normalized(bass - bass.mean(axis=1, keepdims=True))
    chroma = normalized(chroma - chroma.mean(axis=1, keepdims=True))
    return Fingerprint(chroma.astype(np.float32), bass.astype(np.float32),
                       normalized(raw.mean(axis=0)).astype(np.float32), rms)


def compare(first, second):
    n, m = len(first.chroma), len(second.chroma)
    if min(n, m) < 24 or min(first.rms, second.rms) < 1e-7:
        return dict(score=0., chroma=0., bass=0., coverage=0., aligned_frames=0)
    pitch = first.chroma @ second.chroma.T
    bass = first.bass @ second.bass.T
    sim = .84 * pitch + .16 * bass
    # Local DTW. A path can start inside either take and stretch time in
    # either direction. Gaps and dissimilar frames lower the accumulated gain.
    dp = np.zeros((n + 2, m + 2), dtype=np.float32)
    prev = np.zeros((n + 2, m + 2), dtype=np.int8)
    for diagonal in range(n + m - 1):
        i = np.arange(max(0, diagonal - m + 1), min(n, diagonal + 1))
        j = diagonal - i
        x, y = i + 2, j + 2
        gain = sim[i, j] - .52
        choices = np.array([dp[x-1, y-1], dp[x-1, y-2] - .07, dp[x-2, y-1] - .07])
        best = choices.argmax(axis=0)
        updated = choices[best, np.arange(len(i))] + gain
        dp[x, y] = np.maximum(updated, 0)
        prev[x, y] = best
    x, y = np.unravel_index(dp.argmax(), dp.shape)
    path = []
    while x >= 2 and y >= 2 and dp[x, y] > 0:
        path.append((x - 2, y - 2))
        dx, dy = ((1, 1), (1, 2), (2, 1))[prev[x, y]]
        x, y = x - dx, y - dy
    if len(path) < 16:
        return dict(score=0., chroma=0., bass=0., coverage=0., aligned_frames=len(path))
    indices = tuple(np.asarray(path).T)
    first_span, second_span = np.ptp(path, axis=0) + 1
    coverage = math.sqrt(first_span / n * second_span / m)
    chroma_agreement = float(pitch[indices].mean())
    bass_agreement = float(bass[indices].mean())
    score = max(0., (.84 * chroma_agreement + .16 * bass_agreement)) * coverage ** .4
    return dict(score=round(score, 4), chroma=round(chroma_agreement, 4),
                bass=round(bass_agreement, 4), coverage=round(coverage, 4),
                aligned_frames=len(path))


def suggestions(source, takes):
    """Complete-link groups keep one weak pair from chaining unrelated songs."""
    eligible = {take["id"] for take in takes if not take.get("match_reviewed") and
                take.get("song_id") is None and not take.get("group")}
    levels = {}
    fingerprints = {}
    for take in takes:
        key = take["id"]
        if key in eligible:
            fp = fingerprint(source, take["start"], take["end"])
            fingerprints[key] = fp
            level = fp.rms
        else:
            squares = sum(np.square(np.frombuffer(block, dtype="<f4"), dtype=np.float64).sum()
                          for block in source.blocks(take["start"], take["end"]))
            level = math.sqrt(squares / (2 * (take["end"] - take["start"])))
        levels[key] = round(20 * math.log10(level), 2) if level > 0 else None
    keys = list(fingerprints)
    pairs = {}
    if keys:
        profiles = np.stack([fingerprints[key].profile for key in keys])
        for i, a in enumerate(keys):
            neighbors = (range(len(keys)) if len(keys) <= 24 else
                         np.argsort(-(profiles @ profiles[i]), kind="stable")[:13])
            for j in neighbors:
                if j == i:
                    continue
                b = keys[j]
                pair = tuple(sorted((a, b)))
                if pair not in pairs:
                    pairs[pair] = compare(fingerprints[a], fingerprints[b])
    accepted = {pair: value for pair, value in pairs.items() if value["score"] >= LIKELY}
    groups = {key: {key} for key in keys}
    for (a, b), _ in sorted(accepted.items(), key=lambda pair: -pair[1]["score"]):
        left, right = groups[a], groups[b]
        if left is not right and all(tuple(sorted((x, y))) in accepted for x in left for y in right):
            merged = left | right
            groups.update((key, merged) for key in merged)
    result = []
    for a in keys:
        members = [key for key in keys if key in groups[a]]
        if len(members) < 2 or a != members[0]:
            continue
        evidence = min((accepted[tuple(sorted((x, y)))] for i, x in enumerate(members)
                        for y in members[i + 1:]), key=lambda value: value["score"])
        result.append(dict(members=members, evidence=evidence))
    source.verify()
    return dict(groups=result, levels=levels,
                bounds={take["id"]: [take["start"], take["end"]] for take in takes})
