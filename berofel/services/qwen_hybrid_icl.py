"""Experimental local composition of Qwen Base identity and ICL prompts.

The upstream API prepares both fields from one reference. Combining an
identity embedding from one recording with codes/text from another is a
Berofel experiment, not a Qwen-supported quality guarantee.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Mapping

SCHEMA_VERSION = 1
MODE = "hybrid-icl-experimental"
SUPPORTED_AUDIO_SUFFIXES = {".wav", ".mp3", ".flac", ".ogg", ".m4a"}


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_hybrid_inputs(*, identity_audio: str | Path, guide_audio: str | Path,
                           guide_text: str, guide_reviewed: bool,
                           guide_authorized: bool, same_speaker_confirmed: bool,
                           language: str, guide_language: str,
                           guide_window_start: float | None,
                           guide_window_duration: float | None,
                           expected_guide_sha256: str = "") -> tuple[Path, Path]:
    """Fail closed on missing consent, stale window, or incomplete guide data."""
    identity = Path(identity_audio).expanduser().resolve()
    guide = Path(guide_audio).expanduser().resolve()
    if not identity.is_file() or identity.stat().st_size <= 44:
        raise ValueError("A gravação do perfil de identidade não é um áudio válido.")
    if not guide.is_file() or guide.stat().st_size <= 44:
        raise ValueError("A gravação do guia de atuação não é um áudio válido.")
    if guide.suffix.lower() not in SUPPORTED_AUDIO_SUFFIXES:
        raise ValueError("O guia precisa ser WAV, MP3, FLAC, OGG ou M4A local.")
    if not guide_authorized:
        raise PermissionError("O perfil do guia não tem autorização local registrada.")
    if not same_speaker_confirmed:
        raise PermissionError("Confirme que o guia autorizado é da mesma pessoa do perfil de identidade.")
    if not guide_reviewed or not str(guide_text or "").strip():
        raise ValueError("Revise e confirme a transcrição literal do guia antes do ICL híbrido.")
    if str(language or "").casefold() != str(guide_language or "").casefold():
        raise ValueError("O idioma do perfil-guia precisa corresponder ao idioma da narração.")
    try:
        start = float(guide_window_start)
        duration = float(guide_window_duration)
    except (TypeError, ValueError) as exc:
        raise ValueError("Analise o guia e selecione uma janela vocal verificável.") from exc
    if not math.isfinite(start) or not math.isfinite(duration) or start < 0 or duration <= 0:
        raise ValueError("A janela do guia contém offsets inválidos.")
    if duration > 30.0:
        raise ValueError("A janela ICL do guia não pode ultrapassar 30 segundos.")
    if expected_guide_sha256 and sha256_file(guide) != expected_guide_sha256:
        raise ValueError("O áudio do guia mudou desde a análise da janela; analise-o novamente.")
    return identity, guide


def hybrid_prompt_key(*, model_fingerprint: Mapping[str, Any] | str,
                      runtime_revision: str, identity_sha256: str,
                      guide_sha256: str, guide_text: str,
                      identity_window: tuple[float, float],
                      guide_window: tuple[float, float]) -> str:
    """Canonical, private cache identity for one composed prompt."""
    payload = {
        "schema": SCHEMA_VERSION,
        "mode": MODE,
        "model_fingerprint": model_fingerprint,
        "runtime_revision": str(runtime_revision),
        "identity_sha256": str(identity_sha256),
        "identity_window": [float(identity_window[0]), float(identity_window[1])],
        "identity_conditioning": "x-vector-only",
        "guide_sha256": str(guide_sha256),
        "guide_text_sha256": hashlib.sha256(
            str(guide_text).strip().encode("utf-8")).hexdigest(),
        "guide_window": [float(guide_window[0]), float(guide_window[1])],
        "guide_conditioning": "icl-audio-plus-reviewed-text",
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _values(value: Any):
    """Read tensor values without importing NumPy or enabling pickle."""
    if hasattr(value, "detach"):
        value = value.detach()
    if hasattr(value, "cpu"):
        value = value.cpu()
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _values(item)
    else:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return
        yield number


def _require_finite_nonzero(value: Any, label: str) -> None:
    count = 0
    nonzero = False
    try:
        for number in _values(value):
            count += 1
            if not math.isfinite(number):
                raise ValueError(f"{label} contém NaN ou infinito.")
            nonzero = nonzero or number != 0.0
    except (RuntimeError, TypeError) as exc:
        raise ValueError(f"Não foi possível validar {label}.") from exc
    if count == 0 or not nonzero:
        raise ValueError(f"{label} está vazio ou zerado.")


def _one_item(items: Any, label: str):
    if not isinstance(items, (list, tuple)) or len(items) != 1:
        raise ValueError(f"Qwen não preparou exatamente um prompt para {label}.")
    return items[0]


def compose_hybrid_prompt(identity_items: Any, guide_items: Any, *,
                          prompt_item_type: Callable,
                          expected_guide_text: str) -> list:
    """Use identity x-vector and guide codes/text in an actual Qwen prompt item."""
    identity = _one_item(identity_items, "identidade")
    guide = _one_item(guide_items, "guia ICL")
    embedding = getattr(identity, "ref_spk_embedding", None)
    if embedding is None or not bool(getattr(identity, "x_vector_only_mode", False)):
        raise ValueError("O prompt de identidade não contém um x-vector-only válido.")
    codes = getattr(guide, "ref_code", None)
    guide_text = str(getattr(guide, "ref_text", "") or "").strip()
    if codes is None or not bool(getattr(guide, "icl_mode", False)) or \
            bool(getattr(guide, "x_vector_only_mode", True)):
        raise ValueError("O prompt do guia não contém códigos ICL.")
    if not guide_text or guide_text != str(expected_guide_text).strip():
        raise ValueError("O texto do prompt ICL não corresponde à transcrição revisada do guia.")
    _require_finite_nonzero(embedding, "O embedding do perfil de identidade")
    _require_finite_nonzero(codes, "Os códigos acústicos ICL do guia")
    try:
        combined = prompt_item_type(ref_code=codes,
            ref_spk_embedding=embedding, x_vector_only_mode=False,
            icl_mode=True, ref_text=guide_text)
    except Exception as exc:
        raise RuntimeError("A versão instalada do Qwen recusou o VoiceClonePromptItem híbrido.") from exc
    if (getattr(combined, "ref_spk_embedding", None) is not embedding or
            getattr(combined, "ref_code", None) is not codes or
            getattr(combined, "ref_text", None) != guide_text or
            bool(getattr(combined, "x_vector_only_mode", True)) or
            not bool(getattr(combined, "icl_mode", False))):
        raise RuntimeError("O VoiceClonePromptItem híbrido não preservou as fontes solicitadas.")
    return [combined]
