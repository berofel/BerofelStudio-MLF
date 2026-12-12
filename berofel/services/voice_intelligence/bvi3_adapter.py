"""Adapters from the supplied BVI 3 motor to the existing narration pipeline.

This module deliberately reports the distinction between the Pure C voice
conditioning selected before synthesis and the acoustic operations applied
afterwards. It never claims sentence-level neural control from the current
resident Pure C HTTP API.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import uuid
import wave

import numpy as np

from .narrative_interpreter import sentence_spans
from .bvi3.director import STYLES, plan as plan_bvi3, tokens
from .bvi3.pipeline import process_raw

_STYLE_ALIASES = {"serenity": "calm", "melancholy": "sadness",
                  "terror": "fear", "indignation": "anger",
                  "enthusiasm": "joy", "publicity": "advertising",
                  "documentary": "documentary", "educational": "educational"}


def make_plan(text: str, *, mode: str, style: str, intensity: int) -> dict | None:
    """Create the supplied deterministic director plan using exact source spans."""
    if mode == "off":
        return None
    if mode not in {"automatic", "manual"}:
        raise ValueError("Modo de interpretação BVI 3 inválido.")
    selected = _STYLE_ALIASES.get(str(style or "neutral").casefold(),
                                  str(style or "neutral").casefold())
    if selected not in STYLES:
        raise ValueError(f"Estilo não suportado pelo motor BVI 3: {style}.")
    spans = [(start, end) for start, end, _sentence in sentence_spans(text)]
    sentences = plan_bvi3(text, spans=spans, mode="auto" if mode == "automatic" else "manual",
                          style=selected, intensity=max(0, min(100, int(intensity))) / 100.0)
    if not sentences:
        return {"version": "3.0.0-alpha.1", "status": "empty",
                "sentences": [], "effective_style": "neutral",
                "effective_emotion": "neutral", "conditioning_scope": "none"}
    if mode == "manual":
        chosen = sentences[0]
    else:
        # Select one profile for this resident Pure C session. Per-sentence
        # emotional x-vector switching is unsupported by its current API.
        chosen = max(sentences, key=lambda item: (item.intensity * item.confidence,
                                                  -item.index))
    result_style = chosen.style
    result_emotion = STYLES[result_style][0]
    return {
        "version": "3.0.0-alpha.1", "status": "planned",
        "method": "deterministic_pt_br_rules", "effective_style": result_style,
        "effective_emotion": result_emotion,
        "effective_sentence_index": chosen.index,
        "effective_intensity": round(chosen.intensity, 4),
        "conditioning_scope": "global_per_generation",
        "neural_per_sentence_supported": False,
        "confidence_is_calibrated": False,
        "sentences": [sentence.to_dict() for sentence in sentences],
    }


def apply_to_wav(path: str | Path, sentence_plan: dict | None, *,
                 allow_dynamic_pitch: bool = False,
                 ffmpeg: str | None = None, control=None) -> dict:
    """Apply conservative BVI 3 residual DSP to a supported PCM WAV.

    Current Pure C produces mono PCM16. Other WAV layouts are left intact with
    a concrete unsupported-format status instead of silently re-encoding.
    The original file is always preserved.
    """
    source = Path(path).expanduser().resolve()
    if control:
        control.checkpoint()
    if not sentence_plan:
        return {"status": "disabled", "mechanism": "none", "operations": []}
    sentences = sentence_plan.get("sentences") or []
    style = str(sentence_plan.get("effective_style") or "neutral")
    selected_index = sentence_plan.get("effective_sentence_index")
    selected = next((item for item in sentences
                     if item.get("index") == selected_index), None)
    if selected is None:
        selected = next((item for item in sentences
                         if item.get("style") == style), sentences[0] if sentences else None)
    if selected is None or style == "neutral" or float(selected.get("intensity", 0)) <= 0:
        return {"status": "bypass", "mechanism": "neutral", "operations": []}
    try:
        with wave.open(str(source), "rb") as wav:
            params = wav.getparams()
            if (params.comptype != "NONE" or params.nchannels != 1 or
                    params.sampwidth != 2 or params.nframes <= 0):
                return {"status": "unavailable", "mechanism": "none", "operations": [],
                        "reason": "BVI 3 DSP requer WAV PCM16 mono; o arquivo original foi preservado."}
            pcm = wav.readframes(params.nframes)
    except (OSError, wave.Error) as exc:
        return {"status": "unavailable", "mechanism": "none", "operations": [],
                "reason": f"Não foi possível ler o WAV PCM: {exc}"}
    audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    # BVI3 Sentence is reconstructed from the serialized plan, avoiding an
    # additional inference or duplicate linguistic analysis.
    from .bvi3.director import Sentence
    try:
        sentence = Sentence(**{**selected,
            "evidence": dict(selected.get("evidence") or {}),
            "focus": tuple(selected.get("focus") or ())})
        processed = process_raw(sentence, audio, params.framerate,
            [item[0] for item in tokens(str(selected.get("text") or ""))],
            ffmpeg=ffmpeg, allow_dynamic_pitch=allow_dynamic_pitch)
        if control:
            control.checkpoint()
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        return {"status": "unavailable", "mechanism": "none", "operations": [],
                "reason": f"BVI 3 DSP não foi aplicado: {exc}"}
    report = dict(processed.report)
    if not report.get("operations"):
        return {"status": report.get("status", "bypass"),
                "mechanism": "acoustic_analysis_no_change", "operations": [],
                "report": report}
    output = source.with_name(source.stem + "_bvi3_" + uuid.uuid4().hex[:8] + ".wav")
    fd, temporary = tempfile.mkstemp(prefix=".bvi3-", suffix=".wav", dir=source.parent)
    os.close(fd)
    try:
        with wave.open(temporary, "wb") as wav:
            wav.setnchannels(params.nchannels)
            wav.setsampwidth(params.sampwidth)
            wav.setframerate(params.framerate)
            wav.setcomptype("NONE", "not compressed")
            values = np.clip(np.rint(processed.audio * 32768.0), -32768, 32767).astype("<i2")
            wav.writeframes(values.tobytes())
        with wave.open(temporary, "rb") as check:
            if check.getparams()[:4] != params[:4] or check.getnframes() != params.nframes:
                raise wave.Error("A saída BVI 3 alterou o formato ou a duração do WAV.")
        os.replace(temporary, output)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return {"status": "applied", "mechanism": "acoustic_dsp",
            "path": str(output), "operations": report.get("operations", []),
            "report": report}


def json_safe_plan(plan: dict | None) -> dict | None:
    """Return a canonical JSON-compatible copy suitable for a local sidecar."""
    if plan is None:
        return None
    return json.loads(json.dumps(plan, ensure_ascii=False, allow_nan=False))
