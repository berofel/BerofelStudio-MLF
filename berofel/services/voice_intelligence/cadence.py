"""Timing utilities for continuous multivoice dialogue (durations in seconds)."""
from __future__ import annotations

import re
import wave
from pathlib import Path


def quiet_edges(path: Path) -> tuple[float, float]:
    """Measure PCM16 quiet edges, examining at most 500 ms per edge."""
    import numpy as np

    with wave.open(str(path), "rb") as source:
        if source.getsampwidth() != 2 or source.getcomptype() != "NONE":
            return 0.0, 0.0
        rate, channels = source.getframerate(), source.getnchannels()
        hop = max(1, round(rate * 0.005))
        count = min(source.getnframes() // hop, max(1, round(rate * 0.5 / hop))) * hop
        if not count:
            return 0.0, 0.0

        def measure(start: int, reverse: bool = False) -> float:
            source.setpos(start)
            pcm = np.frombuffer(source.readframes(count), dtype="<i2")
            if pcm.size != count * channels:
                raise ValueError("WAV incompleto ao medir a pausa.")
            frames = pcm.reshape(-1, hop, channels).astype(np.float32)
            quiet = ((np.mean(frames * frames, axis=1).max(axis=1) <= 32.768**2)
                     & (np.abs(frames).max(axis=(1, 2)) <= 65.536))
            active = np.flatnonzero(~(quiet[::-1] if reverse else quiet))
            return (int(active[0]) if active.size else len(quiet)) * hop / rate

        return measure(0), measure(source.getnframes() - count, reverse=True)


def missing_pause(target: float, tail: float, head: float) -> float:
    """Return the missing gap; never trim existing PCM."""
    return max(0.0, float(target) - float(tail) - float(head))


def internal_pause(text: str) -> float:
    """Short pause target when a long utterance must cross a request boundary."""
    ending = str(text).rstrip().rstrip('”’"\'»)]}').rstrip()
    if ending.endswith(("...", "…")):
        return 0.12
    if ending.endswith((".", "!", "?")):
        return 0.09
    if ending.endswith((":", ";", "—")):
        return 0.06
    if ending.endswith(","):
        return 0.04
    return 0.0


_DEPENDENT = frozenset({"o", "a", "os", "as", "um", "uma", "uns", "umas", "de", "da", "do", "das", "dos", "no", "na", "nos", "nas", "ao", "aos", "à", "às", "com", "sem", "por", "pelo", "pela", "para", "pra", "em", "entre", "que", "se", "seu", "sua", "seus", "suas", "e", "ou"})
_CLAUSE_START = frozenset({"mas", "porém", "contudo", "entretanto", "enquanto", "quando", "porque", "embora"})


def portuguese_break(text: str, limit: int) -> int:
    """Choose a linguistically safer word boundary for an overlong PT-BR sentence."""
    spaces = list(re.finditer(r"\s+", text[:limit + 1]))
    if not spaces:
        raise ValueError("Uma palavra excede o limite seguro do motor de voz.")
    candidates = []
    for match in spaces:
        at = match.start()
        if at < 0.65 * limit:
            continue
        left = text[max(0, at - 48):at].rstrip('”’"\'»)]}').casefold()
        previous = re.search(r"(\w+)$", left)
        next_word = re.match(r"\w+", text[match.end():match.end() + 32].casefold())
        score = at / limit
        if left.endswith((";", ":", "—")):
            score += 0.85
        elif left.endswith(","):
            score += 0.55
        if next_word and next_word[0] in _CLAUSE_START:
            score += 0.30
        if previous and previous[0] in _DEPENDENT:
            score -= 1.0
        candidates.append((score, at))
    return max(candidates)[1] if candidates else spaces[-1].start()
