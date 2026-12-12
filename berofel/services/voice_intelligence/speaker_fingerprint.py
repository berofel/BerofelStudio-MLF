"""Strict validation and comparison for compatible Pure C speaker x-vectors.

The score is a diagnostic similarity, not a calibrated probability or proof of
speaker identity. The current Pure C profile format is 1024 little-endian f32s.
"""
from __future__ import annotations

from pathlib import Path
import math
import struct


VECTOR_DIMENSION = 1024
VECTOR_FORMAT = "qwen3-tts-purec-xvector-1024-f32-le-v1"
EMOTION_DIRECTION_FORMAT = "qwen3-tts-purec-emotion-direction-1024-f32-le-v1"
_EMOTION_TOKENS = {"ang", "disgust", "fear", "joy", "sad", "surprise"}
_EMOTION_ALIASES = {
    "anger": {"anger", "ang"},
    "disgust": {"disgust"},
    "fear": {"fear"},
    "joy": {"joy"},
    "sadness": {"sadness", "sad"},
    "surprise": {"surprise"},
}


def read_purec_xvector(path: str | Path) -> tuple[float, ...]:
    """Read a Pure C profile only when its byte length and values are valid."""
    raw = Path(path).read_bytes()
    expected = VECTOR_DIMENSION * 4
    if len(raw) != expected:
        raise ValueError(f"x-vector inválido: esperado {expected} bytes, recebido {len(raw)}.")
    values = struct.unpack("<1024f", raw)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("x-vector contém NaN ou infinito.")
    norm = math.sqrt(sum(value * value for value in values))
    if norm <= 1e-8:
        raise ValueError("x-vector possui norma zero ou inválida.")
    return values


def read_purec_emotion_direction(path: str | Path) -> tuple[float, ...]:
    """Read a named upstream 0.6B direction asset after strict validation.

    This only validates the 1024 little-endian float format. It does not prove
    that the installed runtime consumes the asset or that applying it improves
    perceived emotion or preserves speaker identity.
    """
    source = Path(path)
    token = source.stem.casefold().removeprefix("dir_")
    if token not in _EMOTION_TOKENS and not any(
            token in aliases for aliases in _EMOTION_ALIASES.values()):
        raise ValueError("Arquivo de direção emocional com nome não reconhecido.")
    raw = source.read_bytes()
    expected = VECTOR_DIMENSION * 4
    if len(raw) != expected:
        raise ValueError(f"Direção emocional inválida: esperado {expected} bytes, recebido {len(raw)}.")
    values = struct.unpack("<1024f", raw)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Direção emocional contém NaN ou infinito.")
    norm = math.sqrt(sum(value * value for value in values))
    if norm <= 1e-8:
        raise ValueError("Direção emocional possui norma zero ou inválida.")
    return values


def apply_emotion_direction_with_metrics(
        xvector: tuple[float, ...], direction: tuple[float, ...], *,
        strength: float = 0.25, min_cosine: float = 0.98
        ) -> tuple[tuple[float, ...], float, float]:
    """Return a norm-preserving experimental 0.6B x-vector displacement.

    ``strength`` is the direct low-level alpha described by the Pure C
    0.6B recipe (its documented default is 0.25; 0.35 is a stronger setting).
    The function is deliberately not wired into narration: only a one-shot
    local CLI path has been observed to change audio; the installed resident
    HTTP path did not. The bounded strength prevents uncalibrated extreme
    displacements. Returned values remain Python floats until the caller
    explicitly serializes a compatible profile.
    """
    if len(xvector) != VECTOR_DIMENSION or len(direction) != VECTOR_DIMENSION:
        raise ValueError("x-vector e direção emocional precisam ter 1024 dimensões.")
    if not math.isfinite(strength) or not 0.0 <= strength <= 0.35:
        raise ValueError("A intensidade experimental precisa ficar entre 0 e 0,35.")
    if not math.isfinite(min_cosine) or not 0.0 <= min_cosine <= 1.0:
        raise ValueError("O limite de similaridade precisa ficar entre 0 e 1.")
    if not all(math.isfinite(value) for value in (*xvector, *direction)):
        raise ValueError("x-vector ou direção emocional contém NaN ou infinito.")
    x_norm = math.sqrt(sum(value * value for value in xvector))
    d_norm = math.sqrt(sum(value * value for value in direction))
    if x_norm <= 1e-8 or d_norm <= 1e-8:
        raise ValueError("x-vector e direção precisam ter norma não nula.")
    if strength == 0.0:
        result = tuple(float(value) for value in xvector)
        return result, 0.0, 1.0

    def candidate(alpha: float) -> tuple[float, ...]:
        scale = alpha * x_norm / d_norm
        shifted = tuple(float(value) + scale * float(delta)
                        for value, delta in zip(xvector, direction))
        shifted_norm = math.sqrt(sum(value * value for value in shifted))
        if not math.isfinite(shifted_norm) or shifted_norm <= 1e-8:
            return tuple(float(value) for value in xvector)
        restore = x_norm / shifted_norm
        return tuple(value * restore for value in shifted)

    applied_strength = float(strength)
    result = candidate(applied_strength)
    similarity = cosine_similarity(tuple(xvector), result)
    if similarity < min_cosine:
        low, high = 0.0, applied_strength
        for _ in range(16):
            middle = (low + high) / 2.0
            test = candidate(middle)
            if cosine_similarity(tuple(xvector), test) >= min_cosine:
                low = middle
            else:
                high = middle
        applied_strength = low
        result = candidate(applied_strength)
        similarity = cosine_similarity(tuple(xvector), result)
    if not all(math.isfinite(value) for value in result):
        raise ValueError("O x-vector resultante contém NaN ou infinito.")
    return result, applied_strength, similarity


def apply_emotion_direction(xvector: tuple[float, ...],
                            direction: tuple[float, ...], *,
                            strength: float = 0.25,
                            min_cosine: float = 0.98) -> tuple[float, ...]:
    """Return a conservative norm-preserving emotional x-vector.

    The cosine gate limits geometric displacement only; it is not a measure
    of perceived identity or a calibrated emotion strength.
    """
    result, _applied, _similarity = apply_emotion_direction_with_metrics(
        xvector, direction, strength=strength, min_cosine=min_cosine)
    return result


def interpolate_emotion_profile(neutral: tuple[float, ...],
                               dedicated: tuple[float, ...], *,
                               intensity: float,
                               min_cosine: float | None = None
                               ) -> tuple[tuple[float, ...], float, float]:
    """Blend authorized same-speaker vectors without rewriting either source.

    At 0 and 1 the exact source vector is returned. Intermediate identity
    gating is optional because a dedicated emotional profile naturally differs
    from the neutral one.
    """
    if not math.isfinite(intensity) or not 0.0 <= intensity <= 1.0:
        raise ValueError("A intensidade do perfil emocional precisa ficar entre 0 e 1.")
    if min_cosine is not None and (not math.isfinite(min_cosine) or
                                   not 0.0 <= min_cosine <= 1.0):
        raise ValueError("O limite de similaridade precisa ficar entre 0 e 1.")
    if len(neutral) != VECTOR_DIMENSION or len(dedicated) != VECTOR_DIMENSION:
        raise ValueError("Perfis emocionais precisam ter 1024 dimensões.")
    if not all(math.isfinite(value) for value in (*neutral, *dedicated)):
        raise ValueError("Perfil emocional contém NaN ou infinito.")
    neutral_norm = math.sqrt(sum(value * value for value in neutral))
    dedicated_norm = math.sqrt(sum(value * value for value in dedicated))
    if neutral_norm <= 1e-8 or dedicated_norm <= 1e-8:
        raise ValueError("Perfil emocional possui norma zero ou inválida.")
    if intensity == 0.0:
        return tuple(float(value) for value in neutral), 0.0, 1.0
    if intensity == 1.0:
        result = tuple(float(value) for value in dedicated)
        return result, 1.0, cosine_similarity(neutral, result)

    def candidate(amount: float) -> tuple[float, ...]:
        return tuple((1.0 - amount) * float(left) + amount * float(right)
                     for left, right in zip(neutral, dedicated))

    applied = float(intensity)
    result = candidate(applied)
    if min_cosine is not None and cosine_similarity(neutral, result) < min_cosine:
        low, high = 0.0, applied
        for _ in range(16):
            middle = (low + high) / 2.0
            if cosine_similarity(neutral, candidate(middle)) >= min_cosine:
                low = middle
            else:
                high = middle
        applied = low
        result = candidate(applied)
    return result, applied, cosine_similarity(neutral, result)


def cosine_similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    """Return cosine similarity for compatible finite nonzero vectors."""
    if len(left) != len(right) or not left:
        raise ValueError("x-vectors têm dimensões incompatíveis.")
    if not all(math.isfinite(value) for value in (*left, *right)):
        raise ValueError("x-vector contém NaN ou infinito.")
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm <= 1e-8 or right_norm <= 1e-8:
        raise ValueError("x-vector possui norma zero ou inválida.")
    score = sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)
    return max(-1.0, min(1.0, score))
