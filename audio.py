"""Block-based WAV I/O, waveform extraction, and candidate segmentation."""

import struct
from pathlib import Path

import numpy as np

RATE = 48000
FRAME_BYTES = 8
STEP = RATE // 4


class FloatWav:
    """Read Zoom RIFF or RF64 WAVs without decoding or mapping the entire file."""

    def __init__(self, path):
        self.path = Path(path).resolve(strict=True)
        info = self.path.stat()
        self.identity = dict(path=str(self.path), bytes=info.st_size, mtime_ns=info.st_mtime_ns)
        with self.path.open("rb") as stream:
            container, _, wave = struct.unpack("<4sI4s", stream.read(12).ljust(12, b"\0"))
            if container not in (b"RIFF", b"RF64") or wave != b"WAVE":
                raise ValueError("Expected a RIFF or RF64 WAVE file.")
            fmt = None
            rf64_size = None
            while header := stream.read(8):
                if len(header) != 8:
                    break
                name, size = struct.unpack("<4sI", header)
                start = stream.tell()
                if name == b"ds64" and size >= 28:
                    _, rf64_size = struct.unpack("<QQ", stream.read(16))
                elif name == b"fmt " and size >= 16:
                    fmt = stream.read(min(size, 40))
                elif name == b"data":
                    self.offset = start
                    self.size = rf64_size if container == b"RF64" and size == 0xffffffff else size
                    break
                stream.seek(start + size + size % 2)
            else:
                raise ValueError("WAV data chunk is missing.")
        if not fmt or len(fmt) < 16 or not hasattr(self, "size"):
            raise ValueError("WAV format or data chunk is missing.")
        code, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", fmt)
        if code == 0xfffe and len(fmt) >= 40 and fmt[24:40] == bytes.fromhex(
            "0300000000001000800000aa00389b71"
        ):
            code = 3
        if (code, channels, rate, byte_rate, align, bits) != (3, 2, RATE, RATE * FRAME_BYTES, FRAME_BYTES, 32):
            raise ValueError("Expected 48 kHz stereo IEEE 32-bit float WAV.")
        if not self.size or self.size % FRAME_BYTES or self.offset + self.size > info.st_size:
            raise ValueError("WAV audio is empty, truncated, or misaligned.")
        self.frames = self.size // FRAME_BYTES

    def verify(self):
        info = self.path.stat()
        if (info.st_size, info.st_mtime_ns) != (self.identity["bytes"], self.identity["mtime_ns"]):
            raise ValueError("The source WAV changed. Reopen the original recording.")

    def blocks(self, start=0, end=None, frames=STEP * 80):
        end = self.frames if end is None else end
        if not 0 <= start < end <= self.frames or frames <= 0:
            raise ValueError("Invalid sample bounds.")
        with self.path.open("rb") as stream:
            stream.seek(self.offset + start * FRAME_BYTES)
            for offset in range(start, end, frames):
                count = min(frames, end - offset) * FRAME_BYTES
                data = stream.read(count)
                if len(data) != count:
                    raise ValueError("Source ended during processing.")
                yield data

    def export(self, destination, start, end):
        self.verify()
        with open(destination, "xb") as stream:
            stream.write(wav_header(end - start))
            for data in self.blocks(start, end):
                stream.write(data)
        self.verify()


def wav_header(frames):
    data_bytes = frames * FRAME_BYTES
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 3, 2, RATE, RATE * FRAME_BYTES, FRAME_BYTES, 32)
    fact = b"fact" + struct.pack("<II", 4, min(frames, 0xffffffff))
    riff_size = 4 + len(fmt) + len(fact) + 8 + data_bytes
    if riff_size <= 0xffffffff:
        return (b"RIFF" + struct.pack("<I", riff_size) + b"WAVE" + fmt + fact
                + b"data" + struct.pack("<I", data_bytes))
    return (b"RF64\xff\xff\xff\xffWAVEds64" + struct.pack("<IQQQI", 28, riff_size + 36,
            data_bytes, frames, 0) + fmt + fact + b"data\xff\xff\xff\xff")


def features(source):
    """Keep four summaries per second plus a stereo peak envelope."""
    count = (source.frames + STEP - 1) // STEP
    summary = np.zeros((count, 4), dtype=np.float32)
    waveform = np.zeros((count, 4), dtype=np.float32)
    window = np.hanning(4096)
    hz = np.fft.rfftfreq(4096, 1 / RATE)
    edges = np.searchsorted(hz, [45, 90, 180, 350, 700, 1400, 2800, 5600, 10000, 16000])
    previous = np.zeros((1, len(edges) - 1))
    row = 0
    for data in source.blocks():
        samples = np.frombuffer(data, dtype="<f4").reshape(-1, 2)
        if not np.isfinite(samples).all():
            raise ValueError("The WAV contains nonfinite samples.")
        if not np.any(samples):
            row += (len(samples) + STEP - 1) // STEP
            previous.fill(0)
            continue
        padded = np.pad(samples, ((0, (-len(samples)) % STEP), (0, 0)))
        frames = padded.reshape(-1, STEP, 2)
        stop = row + len(frames)
        waveform[row:stop, :2] = frames.min(axis=1)
        waveform[row:stop, 2:] = frames.max(axis=1)
        summary[row:stop, 0] = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=(1, 2)))
        # Three spectral snapshots per quarter second limit sensitivity to a single hit.
        spectra = sum(np.abs(np.fft.rfft(frames[:, offset:offset + 4096] * window[:, None], axis=1)) ** 2
                      for offset in (0, 3900, 7800)).sum(axis=2)
        bands = np.add.reduceat(spectra, edges, axis=1)[:, :-1]
        profile = bands / np.maximum(bands.sum(axis=1, keepdims=True), 1e-18)
        summary[row:stop, 1] = .5 * np.abs(np.diff(np.vstack((previous, profile)), axis=0)).sum(axis=1)
        summary[row:stop, 2] = 1 / np.maximum((profile ** 2).sum(axis=1), 1e-12)
        region = spectra[:, edges[0]:edges[-2]]
        summary[row:stop, 3] = np.exp(np.log(region + 1e-16).mean(axis=1)) / np.maximum(region.mean(axis=1), 1e-16)
        previous = profile[-1:]
        row = stop
    source.verify()
    return summary, waveform


def smooth(values, width):
    padding = (width // 2, width - 1 - width // 2)
    return np.convolve(np.pad(values, padding, mode="edge"), np.ones(width) / width, mode="valid")


def runs(mask):
    boundaries = np.r_[0, np.flatnonzero(mask[1:] != mask[:-1]) + 1, len(mask)]
    return zip(boundaries[:-1], boundaries[1:])


def candidates(summary, frames, minimum=8, bridge=2):
    """Suggest sustained, changing material, with room for manual recovery of short takes."""
    level, flux, spread, flatness = summary.T
    # Use the quieter part of the actual session without requiring silence.
    noise = np.percentile(level, 15)
    strong = np.percentile(level, 90)
    threshold = max(10 ** (-78 / 20), min(noise * 2.5, strong * .25))
    active = level > threshold
    movement = smooth(flux * active, 12)
    bandwidth = smooth(spread * active, 12)
    texture = smooth(flatness * active, 12)
    evidence = active & (smooth(active, 12) >= .70) & (
        ((movement > .024) & (bandwidth > 1.3)) | ((movement > .014) & (texture > .028))
    )
    for a, b in list(runs(evidence)):
        if not evidence[a] and a > 0 and b < len(evidence) and b - a <= bridge * RATE / STEP:
            evidence[a:b] = True
    proposals = []
    for a, b in runs(evidence):
        if not evidence[a] or (b - a) * STEP < minimum * RATE:
            continue
        start = max(0, (a - 2) * STEP, proposals[-1][1] if proposals else 0)
        end = min(frames, (b + 2) * STEP)
        proposals.append((int(start), int(end)))
    if bridge == 0:
        return proposals

    # Recover quiet passages between sustained candidates. Compare the gap
    # against the adjoining music so speech or a quiet stop can remain a cut.
    joined = []
    for start, end in proposals:
        if joined:
            previous_start, previous_end = joined[-1]
            left = previous_end // STEP - 2
            right = start // STEP + 2
            if 0 < right - left <= 8 * bridge * RATE / STEP:
                gap = slice(left, right)
                flank_texture = np.median(np.r_[flatness[max(0, left - 12):left],
                                                flatness[right:right + 12]])
                texture_limit = max(.004, 3 * flank_texture)
                gap_seconds = (right - left) * STEP / RATE
                short_gap = (gap_seconds <= 3 * bridge and active[gap].mean() >= .5
                             and np.median(flatness[gap]) <= texture_limit)
                tonal_activity = (level[gap] > .65 * threshold) & (flatness[gap] <= texture_limit)
                longest_drop = max((b - a for a, b in runs(tonal_activity) if not tonal_activity[a]),
                                   default=0)
                sustained_gap = tonal_activity.mean() >= .68 and longest_drop * STEP / RATE <= 1.5
                if np.median(flux[gap]) > .024 and (short_gap or sustained_gap):
                    joined[-1] = (previous_start, end)
                    continue
        joined.append((start, end))
    # The sustained gate confirms a song after its first notes. Walk back
    # through a contiguous tonal lead-in, stopping at a break or prior take.
    refined = []
    for start, end in joined:
        first = start // STEP
        floor = max(0, first - round(2 * RATE / STEP),
                    (refined[-1][1] + STEP - 1) // STEP if refined else 0)
        texture_limit = max(.004, 3 * np.median(flatness[first:first + 12]))
        while first > floor and level[first - 1] > .65 * threshold and flatness[first - 1] <= texture_limit:
            first -= 1
        refined.append((int(first * STEP), end))
    return refined


def detail_peaks(source, start, end):
    """Read only the zoomed interval and summarize it into at most 1,800 bins."""
    if not 0 <= start < end <= source.frames or end - start > 45 * RATE:
        raise ValueError("Waveform detail is limited to 45 seconds inside the source.")
    source.verify()
    step = (end - start + 1799) // 1800
    data = next(source.blocks(start, end, frames=end - start))
    samples = np.frombuffer(data, dtype="<f4").reshape(-1, 2)
    bins = np.arange(0, len(samples), step)
    low = np.minimum.reduceat(samples, bins, axis=0)
    high = np.maximum.reduceat(samples, bins, axis=0)
    return dict(start=start, end=end, step=step, peaks=np.column_stack((low, high)).tolist())
