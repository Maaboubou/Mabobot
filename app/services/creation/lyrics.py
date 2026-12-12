"""Fit known lyrics to a local audio track. Never transcribe replacements or fetch models."""

import json
from pathlib import Path
import re
import tempfile
import threading

import numpy as np

from . import media
from .store import CreationError

MODEL = Path(__file__).resolve().parents[3] / "data" / "models" / "lyrics"
_SLOT = threading.Lock()


def embedded(path, check):
    """Only inspect audio already verified and staged by the current project."""
    from app.utils.video_frames import _resolve_media_tools

    _, probe = _resolve_media_tools()
    raw = media._run(
        [probe, "-v", "error", "-show_entries", "format_tags=lyrics", "-of", "json", *media._input(path)],
        path.parent,
        check,
        15,
    )
    words = json.loads(raw).get("format", {}).get("tags", {}).get("lyrics")
    return words if isinstance(words, str) and 0 < len(words) <= 6000 else ""


def lyric_lines(text):
    # Keep sung asides and repeated lines, drop structural cues and stage directions.
    rows = []
    for line in text.splitlines():
        line = " ".join(re.sub(r"\[[^\]]*\]", "", line).split())
        if any(c.isalnum() for c in line):
            rows.append(line)
    return rows


def _mel(audio):
    """16 kHz mono → Whisper's 80-band log mel, 10 ms hop, 30 s context."""
    hz = np.arange(201) * 40
    mels = np.linspace(0, 15 + np.log(8) * 27 / np.log(6.4), 82)
    edges = np.where(mels < 15, mels * (200 / 3), 1000 * np.exp((mels - 15) * np.log(6.4) / 27))
    slopes = hz[None, :] - edges[:, None]
    steps = np.diff(edges)[:, None]
    filters = np.maximum(0, np.minimum(slopes[:-2] / steps[:-1], -slopes[2:] / steps[1:]))
    filters *= 2 / (edges[2:] - edges[:-2])[:, None]
    padded = np.pad(audio, (0, 480000 - len(audio)))
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(padded, 200, mode="reflect"), 400)[:-1:160]
    power = np.abs(np.fft.rfft(frames * np.hanning(401)[:-1])) ** 2
    spec = np.log10(np.maximum(filters @ power.T, 1e-10))
    return np.ascontiguousarray((np.maximum(spec, spec.max() - 8) + 4) / 4, dtype=np.float32)[None]


def _fit(audio, rows, check):
    import ctranslate2 as ct
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(MODEL / "tokenizer.json"))
    model = ct.models.Whisper(str(MODEL), device="cpu", compute_type="int8", intra_threads=4)
    # Encode each line separately, retaining its original printed form and line breaks.
    tokens = [tokenizer.encode(" " + line, add_special_tokens=False).ids for line in rows]
    if any(not row or len(row) > 200 or max(row) >= 50257 for row in tokens):
        return []
    marks = []
    prefix = None
    offset = 0
    # Work in overlapping 30 s windows. Leave the untrusted right edge for the next pass.
    # Never divide the duration evenly: intros, solos and repeated choruses vary in length.
    for _ in range(24):
        check()
        window = audio[offset : offset + 480000]
        if len(window) < 8000:
            return []
        features = ct.StorageView.from_array(_mel(window))
        encoded = model.encode(features)
        if prefix is None:
            lang = model.detect_language(encoded)[0][0][0]
            prefix = [tokenizer.token_to_id(t) for t in ("<|startoftranscript|>", lang, "<|transcribe|>")]
        first = max(0, len(marks) - 1)
        batch = [t for line in tokens[first:] for t in line][:220]
        result = model.align(encoded, prefix, [batch], len(window) // 160)[0]
        times = {}
        for k, frame in result.alignments:
            times.setdefault(k, offset / 16000 + frame * 0.02)
        probs = result.text_token_probs
        previous = len(marks)
        cursor = 0
        for index in range(first, len(rows)):
            end = cursor + len(tokens[index])
            if end not in times or (len(window) == 480000 and times[end] > offset / 16000 + 26):
                break
            if index >= previous:
                # The first token often absorbs the instrumental pause before a new phrase.
                onset = times[cursor]
                if end - cursor > 1:
                    onset = max(onset, times[cursor + 1] - 0.50)
                marks.append((max(0, onset - 0.12), times[end], float(np.mean(probs[cursor:end]))))
            cursor = end
        if len(marks) == len(rows):
            break
        if previous == len(marks) or len(window) < 480000:
            return []
        offset = max(offset + 1600, int((marks[-1][0] - 0.35) * 16000))
    if len(marks) != len(rows) or np.median([x[2] for x in marks]) < 0.22:
        return []
    cues = []
    for i, (start, end, confidence) in enumerate(marks):
        limit = marks[i + 1][0] if i + 1 < len(marks) else len(audio) / 16000
        stop = min(end + 0.35, limit, start + 9)
        if stop - start < 0.42 or confidence < 0.045:
            continue
        cues.append({"start": round(start, 2), "end": round(stop, 2), "text": rows[i]})
    return cues if len(cues) >= 0.9 * len(rows) else []


def align(path, lyrics, check):
    from app.utils.video_frames import _resolve_media_tools

    rows = lyric_lines(lyrics)
    if not rows or len(rows) > 400 or any(len(r) > 200 for r in rows):
        return []
    if not (MODEL / "model.bin").is_file():
        raise CreationError("本机未安装歌词对齐模型")
    ffmpeg, _ = _resolve_media_tools()
    while not _SLOT.acquire(timeout=0.5):
        check()
    try:
        with tempfile.TemporaryDirectory(prefix="mabobot-align-") as tmp:
            audio = Path(tmp) / "audio.f32"
            media._run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    *media._input(path.resolve()),
                    "-map",
                    "0:a:0",
                    "-t",
                    "241",
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-f",
                    "f32le",
                    str(audio),
                ],
                tmp,
                check,
                45,
            )
            wave = np.fromfile(audio, dtype="<f4")
        if not 16000 <= len(wave) <= 240 * 16000:
            return []
        return _fit(wave, rows, check)
    finally:
        _SLOT.release()
