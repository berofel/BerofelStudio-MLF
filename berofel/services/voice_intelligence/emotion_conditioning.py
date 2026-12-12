"""Resolve and cache compatible Pure C 0.6B emotional x-vector profiles.

Vectors stay in a private local cache. A resulting vector is a synthesis
conditioning choice, not proof of perceived emotion or identity fidelity.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import struct
import tempfile

from .speaker_fingerprint import (
    EMOTION_DIRECTION_FORMAT, VECTOR_DIMENSION, VECTOR_FORMAT,
    apply_emotion_direction_with_metrics, interpolate_emotion_profile,
    read_purec_emotion_direction, read_purec_xvector,
)

ALGORITHM_VERSION = 1
EMOTION_BASE_STRENGTH = {
    "neutral": 0.0, "joy": 0.25, "euphoria": 0.25,
    "sadness": 0.20, "fear": 0.20, "anger": 0.20,
    "surprise": 0.20, "disgust": 0.15,
}
_DIRECTION_FILES = {
    "joy": ("dir_joy.bin",),
    "sadness": ("dir_sad.bin",),
    "anger": ("dir_ang.bin",),
    "fear": ("dir_fear.bin",),
    "surprise": ("dir_surprise.bin",),
    "disgust": ("dir_disgust.bin",),
    "euphoria": ("dir_joy.bin",),
}


def fidelity_cosine_floor(priority: int | float) -> float:
    """Map the UI's 0–100 fidelity preference to its specified cosine floor."""
    value = float(priority)
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise ValueError("Prioridade de fidelidade deve ficar entre 0 e 100.")
    return 0.94 + 0.05 * (value / 100.0)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                     dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def resolve_emotional_profile(neutral_profile: str | Path, *,
                              emotion: str, intensity: int | float,
                              fidelity_priority: int | float,
                              cache_root: str | Path,
                              direction_dir: str | Path | None = None,
                              dedicated_profile: str | Path | None = None,
                              encoder_revision: str = "qwen3-tts-0.6b-base",
                              model_revision: str = "") -> dict:
    """Return a private cached `.bin` suitable for `--load-voice`.

    Dedicated same-speaker profiles take precedence over generic direction
    files. With no compatible source, the neutral profile is returned exactly
    and the caller can use acoustic prosody instead.
    """
    emotion = str(emotion or "neutral").strip().casefold()
    if emotion not in EMOTION_BASE_STRENGTH:
        raise ValueError(f"Emoção Pure C não reconhecida: {emotion}.")
    requested_intensity = float(intensity)
    if not math.isfinite(requested_intensity) or not 0 <= requested_intensity <= 100:
        raise ValueError("Intensidade emocional deve ficar entre 0 e 100.")
    fidelity_floor = fidelity_cosine_floor(fidelity_priority)
    neutral_path = Path(neutral_profile).expanduser().resolve()
    neutral = read_purec_xvector(neutral_path)
    strength = EMOTION_BASE_STRENGTH[emotion] * (requested_intensity / 100.0)
    if strength == 0.0:
        return {"path": str(neutral_path), "mode": "neutral",
                "emotion": emotion, "requested_intensity": requested_intensity,
                "applied_intensity": 0.0, "applied_strength": 0.0,
                "conditioning_cosine": 1.0, "source_type": "neutral",
                "cache_hit": True, "cache_key": ""}

    dedicated_path = (Path(dedicated_profile).expanduser().resolve()
                      if dedicated_profile else None)
    direction_path = None
    if dedicated_path is None and direction_dir:
        folder = Path(direction_dir).expanduser().resolve()
        for filename in _DIRECTION_FILES.get(emotion, ()):
            candidate = folder / filename
            if candidate.is_file():
                direction_path = candidate
                break
    if dedicated_path is None and direction_path is None:
        return {"path": str(neutral_path), "mode": "neutral_fallback",
                "emotion": emotion, "requested_intensity": requested_intensity,
                "applied_intensity": 0.0, "applied_strength": 0.0,
                "conditioning_cosine": 1.0, "source_type": "unavailable",
                "reason": "Nenhum perfil emocional dedicado ou vetor compatível foi encontrado.",
                "cache_hit": False, "cache_key": ""}

    source_path = dedicated_path or direction_path
    assert source_path is not None
    source_hash = _sha256(source_path)
    neutral_hash = _sha256(neutral_path)
    profile_format = VECTOR_FORMAT
    if dedicated_path:
        dedicated = read_purec_xvector(dedicated_path)
        result, applied_amount, cosine = interpolate_emotion_profile(
            neutral, dedicated, intensity=requested_intensity / 100.0,
            min_cosine=fidelity_floor)
        applied_intensity = applied_amount * 100.0
        applied_strength = applied_amount
        mode = "neural_global_dedicated_profile"
        source_type = "same_speaker_emotional_profile"
    else:
        direction = read_purec_emotion_direction(source_path)
        result, applied_strength, cosine = apply_emotion_direction_with_metrics(
            neutral, direction, strength=strength, min_cosine=fidelity_floor)
        applied_intensity = (applied_strength / EMOTION_BASE_STRENGTH[emotion]
                             if EMOTION_BASE_STRENGTH[emotion] else 0.0)
        mode = "neural_global_generic_direction"
        source_type = "upstream_emotion_direction"

    identity = {
        "schema_version": 1,
        "algorithm_version": ALGORITHM_VERSION,
        "emotion": emotion,
        "neutral_profile_sha256": neutral_hash,
        "emotion_source_sha256": source_hash,
        "source_type": source_type,
        "requested_intensity": requested_intensity,
        "applied_intensity": applied_intensity,
        "applied_strength": applied_strength,
        "fidelity_priority": float(fidelity_priority),
        "min_cosine": fidelity_floor,
        "encoder_revision": str(encoder_revision),
        "model_revision": str(model_revision),
        "profile_format": profile_format,
        "direction_format": EMOTION_DIRECTION_FORMAT if direction_path else None,
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, allow_nan=False).encode("utf-8")
    cache_key = hashlib.sha256(canonical).hexdigest()
    root = Path(cache_root).expanduser().resolve() / "emotional_conditioning"
    vector_path = root / f"{cache_key}.bin"
    metadata_path = root / f"{cache_key}.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if (metadata.get("cache_identity") == identity and
                metadata.get("conditioning_cosine") is not None and
                len(read_purec_xvector(vector_path)) == VECTOR_DIMENSION and
                metadata.get("vector_sha256") == _sha256(vector_path)):
            return {"path": str(vector_path), "mode": mode, "emotion": emotion,
                    "requested_intensity": requested_intensity,
                    "applied_intensity": applied_intensity,
                    "applied_strength": applied_strength,
                    "conditioning_cosine": float(metadata["conditioning_cosine"]),
                    "source_type": source_type, "cache_hit": True,
                    "cache_key": cache_key}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass

    packed = struct.pack("<1024f", *result)
    _write_atomic(vector_path, packed)
    # Read back the exact float32 payload so metadata describes the artifact
    # actually passed to Pure C, not only the pre-serialization Python tuple.
    serialized = read_purec_xvector(vector_path)
    from .speaker_fingerprint import cosine_similarity
    cosine = cosine_similarity(neutral, serialized)
    metadata = {"schema_version": 1, "cache_identity": identity,
                "conditioning_cosine": cosine, "vector_sha256": _sha256(vector_path),
                "cache_key": cache_key}
    _write_atomic(metadata_path, json.dumps(
        metadata, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False).encode("utf-8"))
    return {"path": str(vector_path), "mode": mode, "emotion": emotion,
            "requested_intensity": requested_intensity,
            "applied_intensity": applied_intensity,
            "applied_strength": applied_strength,
            "conditioning_cosine": cosine, "source_type": source_type,
            "cache_hit": False, "cache_key": cache_key}
