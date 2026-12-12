"""BVI 3.1 adapters for exact source spans and non-destructive PCM prosody."""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
import uuid
import wave

import numpy as np

from ..narrative_interpreter import sentence_spans
from ..bvi3 import acoustic, director
from . import performance, pitch_render

VERSION = "3.1.0-alpha.1"


def _directive(value):
    if isinstance(value, performance.Directive):
        return value
    if not isinstance(value, dict):
        raise TypeError("Diretiva BVI 3.1 precisa ser Directive ou objeto JSON.")
    fields = dict(value)
    for key in ("contour", "focus_offsets", "intensity_curve"):
        if fields.get(key) is not None:
            fields[key] = tuple(tuple(x) for x in fields[key])
    return performance.Directive(**fields)


def plan_script(text: str, *, mode: str, style: str = "neutral", intensity: int = 50,
                directives=(), split_contrast: bool = True) -> dict | None:
    """Plan exact source units; manual ranges override and never inject spoken tags."""
    if mode == "off":
        return None
    if mode not in {"automatic", "manual"}:
        raise ValueError("Modo de atuação BVI 3.1 inválido.")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("O roteiro da atuação está vazio.")
    if not 0 <= int(intensity) <= 100:
        raise ValueError("A intensidade precisa ficar entre 0 e 100.")
    aliases = {"serenity": "calm", "melancholy": "sadness", "terror": "terror",
               "indignation": "indignation", "enthusiasm": "enthusiasm",
               "publicity": "advertising", "documentary": "documentary",
               "educational": "educational"}
    style = aliases.get(str(style or "neutral").casefold(), str(style or "neutral").casefold())
    if style not in performance.STYLES:
        raise ValueError(f"Estilo não suportado pelo BVI 3.1: {style}.")
    parsed = [_directive(item) for item in (directives or ())]
    if mode == "manual" and not parsed and style != "neutral":
        parsed = [performance.Directive(0, len(text), style, int(intensity) / 100.0)]
    spans = [(start, end) for start, end, _ in sentence_spans(text)]
    planned = performance.plan_units(text, director.plan, spans, parsed,
        automatic=(mode == "automatic"), intensity=int(intensity) / 100.0,
        split_contrast=split_contrast)
    units = []
    for sentence, directive in planned:
        act = performance.resolve_act(sentence, directive)
        neural = performance.neural_request(sentence.style, sentence.intensity,
            sentence.confidence, manual=(mode == "manual" or directive is not None),
            emotion=sentence.emotion)
        units.append({"index": sentence.index, "start": sentence.start,
            "end": sentence.end, "text": sentence.text, "style": sentence.style,
            "emotion": sentence.emotion, "intensity": float(sentence.intensity),
            "confidence": float(sentence.confidence), "act": act,
            "manual": bool(sentence.manual or directive is not None),
            "focus_offsets": [list(x) for x in (directive.focus_offsets if directive else ())],
            "directive": asdict(directive) if directive else None,
            "neural_request": neural, "pause_target_ms": int(sentence.pause_ms),
            "evidence": dict(sentence.evidence)})
    covered = "".join(text[a:b] for a, b in sorted((u["start"], u["end"]) for u in units))
    if "".join(covered.split()) != "".join(text.split()):
        raise ValueError("O planejamento BVI 3.1 não preservou todo o texto não branco.")
    script_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {"version": VERSION, "status": "planned", "mode": mode,
        "source_sha256": script_hash, "text_length": len(text),
        "units": units, "confidence_is_calibrated": False,
        "neural_conditioning_scope": "per_unit_profile_restart_or_group",
        "notes": ["Pontuações e prosódia são heurísticas; escuta humana pendente."]}


def process_unit_wav(path: str | Path, unit: dict, *, ffmpeg: str,
                     capabilities: dict, output_path: str | Path | None = None,
                     baseline: dict | None = None, alignment: dict | None = None,
                     control=None) -> dict:
    """Apply a measured contour to one synthesized unit, then gain once.

    Pitch is retained only when the supplied FFmpeg capability is measured and
    the BVI YIN before/after proxy verifies the requested direction. The input
    WAV is never overwritten. Static fallback is explicitly identified.
    """
    source = Path(path).expanduser().resolve()
    if control:
        control.checkpoint()
    try:
        with wave.open(str(source), "rb") as wav:
            params = wav.getparams()
            if (params.comptype != "NONE" or params.nchannels != 1 or
                    params.sampwidth != 2 or params.framerate != 24000 or
                    params.nframes <= 0):
                return {"status": "unavailable", "reason": "requires_pcm16_mono_24k",
                        "raw_path": str(source), "operations": []}
            raw = wav.readframes(params.nframes)
    except (OSError, wave.Error) as exc:
        return {"status": "unavailable", "reason": f"wav_read:{exc}",
                "raw_path": str(source), "operations": []}
    audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if not np.isfinite(audio).all() or not len(audio):
        return {"status": "unavailable", "reason": "invalid_pcm",
                "raw_path": str(source), "operations": []}
    directive = _directive(unit["directive"]) if unit.get("directive") else None
    curves = acoustic.analyze(audio, params.framerate, hop_ms=10.0)
    pitch_plan = performance.make_curve(curves, style=unit["style"], act=unit["act"],
        intensity=float(unit["intensity"]), manual=directive, focus_regions=(),
        baseline=baseline, off=(float(unit["intensity"]) <= 0), max_pitch=2.5,
        max_gain=3.0, strength=0.70)
    processed = audio.copy()
    operations = []
    pitch_report = {"applied": False, "reason": "no_requested_contour"}
    dynamic = dict(capabilities.get("dynamic") or {})
    static = dict(capabilities.get("static_phrase") or {})
    if np.max(np.abs(pitch_plan["pitch_st"]), initial=0.0) >= 0.06:
        candidate, render_report = pitch_render.render_pitch(audio, params.framerate,
            pitch_plan, ffmpeg, capability=dynamic)
        if render_report.get("applied"):
            candidate_curves = acoustic.analyze(candidate, params.framerate, hop_ms=10.0)
            measurement = pitch_render.measure_effect(curves, candidate_curves, pitch_plan)
            if measurement.get("verified"):
                processed = candidate
                pitch_report = {**render_report, **measurement,
                                "mode": "dynamic_contour_verified"}
                operations.append({"type": "dynamic_pitch", "mode": "dynamic_contour_verified"})
            else:
                pitch_report = {**render_report, "verification": measurement,
                                "applied": False, "reason": "effect_not_measured_raw_preserved"}
        else:
            pitch_report = render_report
        # Static phrase is used only when the dynamic waveform probe itself failed.
        if not dynamic.get("supported") and static.get("supported"):
            voiced_pitch = np.asarray(pitch_plan["pitch_st"])[np.asarray(pitch_plan["voiced"], bool)]
            phrase_st = float(np.median(voiced_pitch)) if len(voiced_pitch) else 0.0
            if abs(phrase_st) >= 0.06:
                candidate, static_report = pitch_render.static_pitch(audio, params.framerate,
                                                                      phrase_st, ffmpeg)
                if static_report.get("applied"):
                    candidate_curves = acoustic.analyze(candidate, params.framerate, hop_ms=10.0)
                    before_f0 = curves.f0[curves.voiced & (curves.confidence >= .8)]
                    after_f0 = candidate_curves.f0[candidate_curves.voiced &
                                                    (candidate_curves.confidence >= .8)]
                    shift = (float(12 * np.log2(np.median(after_f0) / np.median(before_f0)))
                             if len(before_f0) >= 5 and len(after_f0) >= 5 else None)
                    verified = shift is not None and shift * phrase_st > 0 and abs(shift) >= .05
                    pitch_report = {**static_report, "mode": "static_phrase",
                                    "measured_median_shift_st": shift,
                                    "verified": bool(verified)}
                    if verified:
                        processed = candidate
                        operations.append({"type": "static_phrase_pitch"})
    if control:
        control.checkpoint()
    gained, peak_protection_db = performance.apply_gain(processed, params.framerate,
                                                         pitch_plan)
    if not np.array_equal(gained, processed):
        processed = gained
        operations.append({"type": "gain_envelope", "peak_protection_db": peak_protection_db})
    report = {"status": "processed" if operations else "no_change",
        "style": unit["style"], "act": unit["act"],
        "intensity": unit["intensity"], "neural_request": unit["neural_request"],
        "neural_conditioning": "unresolved_by_renderer",
        "pitch": pitch_report, "requested_rate": float(pitch_plan["rate"]),
        "rate_applied": False, "rate_reason": "no_comparable_rate_baseline",
        "pause_target_ms": int(directive.pause_ms if directive and
            directive.pause_ms is not None else pitch_plan["pause_ms"] or 0),
        "analysis_before": acoustic.summary(curves),
        "analysis_after": acoustic.summary(acoustic.analyze(processed,
                                                params.framerate, hop_ms=10.0)),
        "alignment": alignment or {"status": "not_supplied", "word_timestamps_used": False},
        "operations": operations, "raw_frames": len(audio), "final_frames": len(processed),
        "time_mapping": {"kind": "identity_sample_count_only"}}
    if not operations:
        return {"status": report["status"], "path": str(source), "raw_path": str(source),
                "report": report, "operations": []}
    destination = Path(output_path).resolve() if output_path else source.with_name(
        source.stem + "_bvi31_" + uuid.uuid4().hex[:8] + ".wav")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".bvi31-", suffix=".wav", dir=destination.parent)
    os.close(fd)
    try:
        with wave.open(temporary, "wb") as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(params.framerate)
            wav.writeframes(np.clip(np.rint(processed * 32768.0), -32768,
                                    32767).astype("<i2").tobytes())
        with wave.open(temporary, "rb") as check:
            if check.getparams()[:4] != params[:4] or check.getnframes() != params.nframes:
                raise wave.Error("BVI 3.1 alterou o formato ou a duração da frase.")
        if destination.exists():
            raise FileExistsError(f"A saída BVI 3.1 já existe; nenhum WAV foi sobrescrito: {destination}")
        os.replace(temporary, destination)
    except Exception:
        try: os.unlink(temporary)
        except FileNotFoundError: pass
        raise
    return {"status": report["status"], "path": str(destination), "raw_path": str(source),
            "report": report, "operations": operations}


def assemble_unit_wavs(units: list[dict], destination: str | Path, *, sample_rate: int = 24000,
                       control=None) -> tuple[float, list[dict]]:
    """Join phrase WAVs in source order and add only missing inter-unit pauses."""
    if not units:
        raise ValueError("Não há unidades BVI 3.1 para montar.")
    audio_parts = []
    for item in units:
        if control: control.checkpoint()
        with wave.open(str(item["path"]), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, sample_rate, "NONE"):
                raise wave.Error("Todos os trechos precisam ser PCM16 mono com sample rate igual.")
            data = wav.readframes(wav.getnframes())
        audio_parts.append(np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0)
    chunks = []
    manifest = []
    cursor = 0
    for index, (item, audio) in enumerate(zip(units, audio_parts)):
        if control: control.checkpoint()
        start = cursor
        chunks.append(audio); cursor += len(audio)
        speech_end = cursor
        added = 0
        if index + 1 < len(units):
            from ..bvi3.prosody import append_missing_pause, edge_quiet
            next_head = edge_quiet(audio_parts[index + 1], sample_rate, tail=False)
            padded, added = append_missing_pause(audio, sample_rate,
                int(item.get("pause_target_ms", 0)), next_head_samples=next_head,
                cap_ms=1500 if item.get("manual") else 600)
            added = len(padded) - len(audio)
            if added:
                chunks.append(np.zeros(added, np.float32)); cursor += added
        manifest.append({"index": item.get("index", index), "start_frame": start,
            "speech_end_frame": speech_end, "end_frame": cursor,
            # These are the exact synthesized/post-prosody samples. Any
            # inter-unit zero padding starts after real_end_frame.
            "real_start_frame": start, "real_end_frame": speech_end,
            "added_pause_frames": added, "source_start": item.get("start"),
            "source_end": item.get("end"), "text": item.get("text"),
            "style": item.get("style"), "emotion": item.get("emotion"),
            "act": item.get("act"), "intensity": item.get("intensity"),
            "neural_request": item.get("neural_request"),
            "conditioning": item.get("conditioning"),
            "raw_path": item.get("raw_path"), "final_path": item.get("path"),
            "processing": item.get("processing")})
    combined = np.concatenate(chunks) if chunks else np.array([], np.float32)
    destination = Path(destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".bvi31-assembled-", suffix=".wav", dir=destination.parent)
    os.close(fd)
    try:
        with wave.open(temporary, "wb") as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(sample_rate)
            wav.writeframes(np.clip(np.rint(combined * 32768.0), -32768,
                                    32767).astype("<i2").tobytes())
        if destination.exists():
            raise FileExistsError(f"A narração BVI 3.1 já existe: {destination}")
        os.replace(temporary, destination)
    except Exception:
        try: os.unlink(temporary)
        except FileNotFoundError: pass
        raise
    return len(combined) / sample_rate, manifest
