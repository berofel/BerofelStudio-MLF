"""Phrase-by-phrase BVI 3.1 coordination on the existing Qwen/Parakeet services."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import uuid
import wave

from .adapter import assemble_unit_wavs, plan_script, process_unit_wav
from .performance import group_jobs
from .pitch_probe import probe_pitch_capabilities
from ..emotion_conditioning import EMOTION_BASE_STRENGTH
from ..vocal_architecture import group_adjacent_units, profile_review
from ...ai_cache import file_sha256


def _atomic_json(path: Path, value: dict) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".bvi31-manifest-", suffix=".tmp",
                                     dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2,
                      sort_keys=True, allow_nan=False)
            stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try: os.unlink(temporary)
        except FileNotFoundError: pass


def _safe_title(value: str) -> str:
    result = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value.strip())
    return result[:48] or "Narracao"


def _unit_seed(seed: int | None, unit: dict) -> int | None:
    if seed is None:
        return None
    identity = f"{seed}:{unit['start']}:{unit['end']}:{unit['index']}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(identity).digest()[:4], "little") & 0x7fffffff


def _profile_metadata(generated: dict) -> dict:
    conditioning = dict(generated.get("emotion_conditioning") or {})
    profile_path = Path(str(conditioning.get("path") or ""))
    profile_hash = None
    try:
        if profile_path.is_file():
            profile_hash = file_sha256(profile_path)
    except OSError:
        pass
    mode = str(conditioning.get("mode") or "unavailable")
    effective = ("neutral_fallback" if mode == "neutral_fallback" else
                 "dedicated_profile" if "dedicated" in mode else
                 "neural_conditioned_unrated" if mode.startswith("neural_") else
                 "neutral" if mode == "neutral" else "unavailable")
    # Persist hashes and effective choices only. Never write profile paths or bytes.
    return {"mode": mode, "effective_mode": effective,
        "emotion": conditioning.get("emotion"),
        "requested_intensity": conditioning.get("requested_intensity"),
        "applied_intensity": conditioning.get("applied_intensity"),
        "applied_strength": conditioning.get("applied_strength"),
        "conditioning_cosine": conditioning.get("conditioning_cosine"),
        "source_type": conditioning.get("source_type"),
        "profile_sha256": profile_hash,
        "cache_hit": bool(conditioning.get("cache_hit")),
        "reason": conditioning.get("reason")}


def generate_bvi31_narration(request, *, progress=None, runner=None, control=None,
                             stage=None, audio_chunk=None,
                             apply_acoustic: bool = True) -> dict:
    """Generate, act, assemble and manifest source-ordered phrase units.

    The existing Pure C server, profile resolver, PT-BR normalizer, project
    media folder, and cancellation path remain the only inference pipeline.
    The BVI 3.1 renderer adds measured pitch/gain and explicit pauses afterward.
    """
    from ...narration_service import (NarrationRequest, generate_narration,
        persistent_folder, validate_purec_seed, _segment_request_signature)
    from ...ffmpeg import ffmpeg_path

    source_text = str(request.text or "")
    if request.language != "portuguese":
        raise ValueError("A atuação BVI 3.1 está validada somente para português brasileiro.")
    plan = plan_script(source_text, mode=request.interpretation_mode,
        style=request.style, intensity=request.emotion_intensity,
        directives=request.acting_directives)
    if not plan or not plan.get("units"):
        raise ValueError("O BVI 3.1 não encontrou unidades de fala para sintetizar.")
    if request.seed is not None:
        validate_purec_seed(request.seed)
    output_folder = persistent_folder(request.project_path)
    output_folder.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:8]
    unit_records: dict[int, dict] = {}
    source_units = list(plan["units"])
    synthesis_groups = group_adjacent_units(source_units, source_text)
    generation_order = group_jobs([
        (unit["index"], (unit["neural_request"].get("emotion", "neutral"),
                          round(float(unit["intensity"]), 3),
                          request.engine, str(request.emotion_profile_path or "")))
        for unit in synthesis_groups], independent=True)
    units_by_index = {unit["index"]: unit for unit in synthesis_groups}
    total_generation = 0.0
    total_wall_start = time.perf_counter()
    unit_count = len(source_units)
    request_count = len(synthesis_groups)
    part_number = 0

    profile_snapshot = None
    try:
        from ...voice_profiles import VoiceProfileManager
        from ...audio_reference import inspect_voice_reference
        selected_voice = Path(request.voice).expanduser().resolve()
        manager = VoiceProfileManager()
        saved_profile = next((item for item in manager.list_profiles()
            if Path(item["sample_path"]).resolve() == selected_voice), None)
        if saved_profile:
            report = inspect_voice_reference(selected_voice, cancel_event=(
                getattr(control, "cancel_event", None) if control else None))
            profile_snapshot = profile_review(
                report, sample_sha256=saved_profile.get("sample_sha256", ""))
            profile_snapshot["profile_id"] = saved_profile["id"]
    except (OSError, RuntimeError, ValueError, KeyError):
        profile_snapshot = None

    for _profile_key, indexes in generation_order:
        for unit_index in indexes:
            if control: control.checkpoint()
            unit = units_by_index[unit_index]
            part_number += 1
            neural = dict(unit["neural_request"])
            emotion = str(neural.get("emotion") or "neutral")
            strength = float(EMOTION_BASE_STRENGTH.get(emotion, 0.0))
            # The director's discrete request is the neural amount. Its UI
            # intensity is only a ceiling; do not apply a hidden confidence
            # multiplier or re-derive a different strength.
            neural_strength = float(neural.get("strength") or 0.0)
            ceiling = strength * float(unit["intensity"])
            effective_strength = min(neural_strength, ceiling) if strength else 0.0
            effective_intensity = (int(round(100 * effective_strength / strength))
                                   if strength > 0 else 0)
            profile_path = ""
            profile_authorized = False
            if (request.emotion_profile_path and request.emotion_profile_authorized and
                    emotion == str(request.emotion or "neutral")):
                profile_path = request.emotion_profile_path
                profile_authorized = True
            part_title = (f"{request.title}_bvi31_u{unit_index + 1:03d}_{run_id}")
            part_seed = _unit_seed(request.seed, unit)
            inner = replace(request, text=unit["text"], title=part_title,
                engine=request.engine, seed=part_seed,
                interpretation_mode="off", style="neutral", emotion=emotion,
                emotion_intensity=effective_intensity,
                emotion_profile_path=profile_path,
                emotion_profile_authorized=profile_authorized,
                bvi31_enabled=False, acting_directives=(),
                adaptive_mastering=False, auto_correct_errors=False)
            if stage:
                stage(f"BVI 3.1 · síntese {part_number}/{request_count} · "
                      f"{unit.get('source_unit_count', 1)} frase(s) · {unit['style']}")
            part_progress = (lambda _done, _total, idx=part_number:
                progress(idx, request_count) if progress and _total else None)
            generated = generate_narration(inner, progress=part_progress,
                runner=runner, control=control, stage=stage, audio_chunk=audio_chunk,
                _prepared_text=False, _defer_mastering=True)
            raw_path = Path(generated["path"]).resolve()
            if not raw_path.is_file() or raw_path.stat().st_size <= 44:
                raise RuntimeError(f"A síntese BVI 3.1 do grupo iniciado na unidade {unit_index + 1} não criou WAV válido.")
            total_generation += float(generated.get("generation_seconds") or 0.0)
            conditioning = _profile_metadata(generated)
            unit_records[unit_index] = {**unit,
                "conditioning": conditioning,
                "raw_path": str(raw_path), "path": str(raw_path),
                "spoken_text": str(generated.get("spoken_text") or unit["text"]),
                "generation_seconds": float(generated.get("generation_seconds") or 0.0),
                "model_load_seconds": float(generated.get("model_load_seconds") or 0.0),
                "profile_seconds": float(generated.get("profile_seconds") or 0.0),
                "profile_cache_hit": bool(conditioning.get("cache_hit")),
                "engine": generated.get("engine", request.engine)}

    if apply_acoustic:
        try:
            ffmpeg = ffmpeg_path()
            capabilities = probe_pitch_capabilities(ffmpeg)
        except (OSError, RuntimeError, ValueError) as exc:
            ffmpeg = ""
            capabilities = {"dynamic": {"supported": False, "reason": str(exc)},
                            "static_phrase": {"supported": False, "reason": str(exc)}}
    else:
        ffmpeg = ""
        capabilities = {"dynamic": {"supported": False, "reason": "neural_only_comparison"},
                        "static_phrase": {"supported": False, "reason": "neural_only_comparison"}}

    for unit_index in sorted(unit_records):
        if control: control.checkpoint()
        item = unit_records[unit_index]
        if not apply_acoustic:
            processing = {"status": "not_applied", "reason": "neural_only_comparison",
                          "raw_path": item["raw_path"], "operations": []}
        elif not ffmpeg:
            processing = {"status": "unavailable", "reason": "ffmpeg_unavailable",
                          "raw_path": item["raw_path"], "operations": []}
        else:
            processing = process_unit_wav(item["raw_path"], item, ffmpeg=ffmpeg,
                capabilities=capabilities, control=control)
        item["processing"] = processing.get("report") or {
            "status": processing.get("status"), "reason": processing.get("reason"),
            "operations": processing.get("operations", [])}
        item["path"] = str(processing.get("path") or item["raw_path"])
        item["pause_target_ms"] = (int((processing.get("report") or {}).get(
            "pause_target_ms", item.get("pause_target_ms", 0))) if apply_acoustic else 0)
        item["operations"] = list(processing.get("operations") or [])
        if stage:
            stage(f"BVI 3.1 · atuação acústica da unidade {unit_index + 1}/{unit_count} · "
                  f"{item['processing'].get('status')}")

    ordered = [unit_records[index] for index in sorted(unit_records)]
    spoken_text = " ".join(str(item["spoken_text"]).strip() for item in ordered).strip()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    signature = hashlib.sha256((source_text + request.engine + str(request.seed or "")).encode("utf-8")).hexdigest()[:8]
    destination = output_folder / f"{_safe_title(request.title)}_{stamp}_{signature}_bvi31.wav"
    duration, segments = assemble_unit_wavs(ordered, destination, control=control)
    elapsed = time.perf_counter() - total_wall_start
    manifest_path = destination.with_suffix(".segments.json")
    try:
        with wave.open(str(destination), "rb") as wav:
            total_frames = wav.getnframes(); sample_rate = wav.getframerate()
            channels = wav.getnchannels(); sample_width = wav.getsampwidth()
        segment_payload = []
        for item, frame_span in zip(ordered, segments):
            # Segment sidecar v2 remains readable by existing editor tools.
            segment_payload.append({
                "index": int(item["index"]) + 1,
                "spoken_text": str(item["spoken_text"]),
                "spoken_text_start": None, "spoken_text_end": None,
                "source_text_start": int(item["start"]),
                "source_text_end": int(item["end"]),
                "source_unit_indices": [int(value) + 1 for value in
                    item.get("source_unit_indices", [item["index"]])],
                "start_frame": int(frame_span["start_frame"]),
                "end_frame": int(frame_span["end_frame"]),
                "start_seconds": round(frame_span["start_frame"] / sample_rate, 6),
                "end_seconds": round(frame_span["end_frame"] / sample_rate, 6),
                "bvi31": {"style": item["style"], "emotion": item["emotion"],
                    "act": item["act"], "manual": item["manual"],
                    "intensity": item["intensity"],
                    "neural_request": item["neural_request"],
                    "conditioning": item["conditioning"],
                    "operations": item["operations"],
                    "processing": item["processing"],
                    "raw_frames": item["processing"].get("raw_frames"),
                    "final_frames": item["processing"].get("final_frames"),
                    "raw_wav_sha256": file_sha256(item["raw_path"]),
                    "final_wav_sha256": file_sha256(item["path"]),
                    "quality": {"status": "pending_parakeet_or_manual_review"}}})
        source_offsets_available = all(
            item["text"] == item["spoken_text"] for item in ordered)
        manifest = {"schema_version": 2,
            "audio_sha256": file_sha256(destination),
            "request_signature": _segment_request_signature(request),
            "source_text_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
            "spoken_text_sha256": hashlib.sha256(spoken_text.encode("utf-8")).hexdigest(),
            "source_offsets_available": source_offsets_available,
            "engine": request.engine, "language": request.language,
            "seed": request.seed, "sample_rate": sample_rate, "channels": channels,
            "sample_width_bytes": sample_width, "total_frames": total_frames,
            "segments": segment_payload,
            "bvi31": {"version": plan["version"], "mode": plan["mode"],
                "source_sha256": plan["source_sha256"], "pitch_capabilities": capabilities,
                "source_unit_count": unit_count,
                "synthesis_request_count": request_count,
                "grouping_schema": "adjacent-synthesis-groups-v1",
                "voice_profile_review": profile_snapshot,
                "neural_per_unit": True,
                "human_perceptual_approval": "pending"}}
        _atomic_json(manifest_path, manifest)
    except (OSError, ValueError, wave.Error, TypeError) as exc:
        manifest_path = None
        manifest_warning = f"Manifesto BVI 3.1 não foi salvo: {exc}"
    else:
        manifest_warning = ""

    conditioning_modes = {item["conditioning"].get("effective_mode") for item in ordered}
    neural_conditioning_active = any(item["conditioning"].get("effective_mode") in {
        "neural_conditioned_unrated", "dedicated_profile"} for item in ordered)
    neural_conditioning_requested = any(
        float(item.get("neural_request", {}).get("strength") or 0.0) > 0
        for item in ordered)
    conditioning_mode = (next(iter(conditioning_modes)) if len(conditioning_modes) == 1
                         else "mixed_per_unit")
    plan["pitch_capabilities"] = capabilities
    plan["units"] = [{key: value for key, value in item.items()
                       if key not in {"raw_path", "path"}} for item in source_units]
    plan["synthesis_groups"] = [{
        "index": int(item["index"]),
        "source_unit_indices": [int(value) for value in
            item.get("source_unit_indices", [item["index"]])],
        "start": int(item["start"]), "end": int(item["end"]),
        "request_characters": len(str(item["text"])),
        "style": item["style"], "act": item["act"],
        "conditioning": item.get("conditioning", {}).get("effective_mode"),
    } for item in ordered]
    plan["source_unit_count"] = unit_count
    plan["synthesis_request_count"] = request_count
    plan["voice_profile_review"] = profile_snapshot
    plan["status"] = "generated"
    plan["neural_per_unit_supported"] = neural_conditioning_active
    plan["neural_per_unit_requested"] = neural_conditioning_requested
    plan["human_perceptual_approval"] = "pending"
    result = {"path": str(destination), "raw_path": str(destination),
        "duration": duration, "engine": request.engine,
        "threads": request.thread_count, "title": request.title,
        "voice": request.voice, "language": request.language,
        "seed": request.seed, "cache_hit": False,
        "prompt_cache_hit": all(item["profile_cache_hit"] for item in ordered),
        "conditioning_mode": conditioning_mode,
        "source_text": source_text, "spoken_text": spoken_text,
        "generation_seconds": total_generation,
        "wall_seconds": elapsed, "chunk_count": len(ordered),
        "source_unit_count": unit_count,
        "synthesis_request_count": request_count,
        "continuous_wav": True,
        "segment_manifest_path": str(manifest_path) if manifest_path else "",
        "segment_manifest_warning": manifest_warning,
        "bvi31_interpretation": plan,
        "bvi31_segments": segments,
        "bvi31_unit_audio": [{"index": int(item["index"]),
            "raw_path": item["raw_path"], "final_path": item["path"]}
            for item in ordered],
        "bvi31_timing": {"generation_seconds": total_generation,
            "model_load_seconds": sum(float(item.get("model_load_seconds") or 0.0)
                                       for item in ordered),
            "profile_preparation_seconds": sum(float(item.get("profile_seconds") or 0.0)
                                                for item in ordered),
            "acting_render_seconds": max(0.0, elapsed - total_generation),
            "wall_seconds": elapsed, "unit_count": unit_count,
            "synthesis_request_count": request_count},
        "bvi3_interpretation": None,
        "narrative_interpretation": None,
        "bvi_postprocessing_applied": any(item["operations"] for item in ordered),
        "bvi31_render_mode": "acoustic_acting" if apply_acoustic else "neural_only_comparison",
        "bvi_postprocessing_warning": "",
        "emotion_conditioning": {"mode": conditioning_mode,
            "per_unit": [item["conditioning"] for item in ordered]},
        "bvi31_quality": {"asr": "not_run",
            "note": "ASR é executado apenas quando solicitado por verificação/correção; escuta humana pendente."}}
    auto_studio_applied = False
    if request.auto_studio_enabled:
        try:
            from ...ffmpeg import ffmpeg_path
            try:
                resolved_ffmpeg = ffmpeg_path()
            except (OSError, RuntimeError, ValueError):
                resolved_ffmpeg = None
            voice_hash = file_sha256(request.voice) if request.voice else ""
            version = str(getattr(request, 'auto_studio_version', '3.2') or '3.2')
            if version == '3.3':
                from ..bvi33_integration import process_completed_narration
                auto_result = process_completed_narration(
                    destination, segments, ordered, output_folder,
                    voice_identity_hash=voice_hash, engine=request.engine,
                    ffmpeg=resolved_ffmpeg, control=control, stage=stage,
                    verify_content=bool(getattr(request, 'auto_studio_verify_content', False)),
                    expected_text=spoken_text)
                result['bvi33_auto_studio'] = auto_result
            else:
                from ..bvi32.integration import process_completed_narration
                auto_result = process_completed_narration(
                    destination, segments, ordered, output_folder,
                    voice_identity_hash=voice_hash, engine=request.engine,
                    ffmpeg=resolved_ffmpeg, control=control, stage=stage)
                result["bvi32_auto_studio"] = auto_result
            if auto_result.get("path"):
                result["raw_path"] = str(destination)
                result["path"] = str(auto_result["path"])
                result["duration"] = duration
                result['bvi33_postprocessing_applied' if version == '3.3'
                       else 'bvi32_postprocessing_applied'] = True
                auto_studio_applied = True
                if (manifest_path and Path(manifest_path).is_file() and
                        not Path(result["path"]).with_suffix(".segments.json").exists()):
                    mastered_manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
                    mastered_manifest["audio_sha256"] = file_sha256(result["path"])
                    mastered_sidecar = Path(result["path"]).with_suffix(".segments.json")
                    _atomic_json(mastered_sidecar, mastered_manifest)
                    result["segment_manifest_path"] = str(mastered_sidecar)
            else:
                # A failed/review BVI 3.3 leaves the BVI 3.1 narration intact;
                # do not silently cascade the older Auto Studio onto it.
                auto_studio_applied = version == '3.3'
                result["bvi_postprocessing_warning"] = (
                    f"BVI {version} não publicou saída; WAV BVI 3.1 preservado: " +
                    str(auto_result.get("reason") or auto_result.get("status") or "revisão necessária"))
        except Exception as exc:
            if control and control.cancelled:
                raise
            error_version = str(getattr(request, 'auto_studio_version', '3.2') or '3.2')
            result['bvi33_auto_studio' if error_version == '3.3'
                   else 'bvi32_auto_studio'] = {
                "status": "fallback", "path": None,
                "reason": f"{type(exc).__name__}: {str(exc)[:240]}",
                "cache_hit": False}
            auto_studio_applied = error_version == '3.3'
            result["bvi_postprocessing_warning"] = (
                f"BVI {error_version} falhou; WAV BVI 3.1 preservado: " +
                f"{type(exc).__name__}: {str(exc)[:240]}")
    if request.adaptive_mastering and not auto_studio_applied:
        # Preserve the existing one-pass final mastering option, after phrase
        # acting and assembly. It does not rerun TTS or alter the source WAV.
        from ...voice_dsp import apply_narration_prosody
        from ...prosody_planner import plan_prosody
        mastered = apply_narration_prosody(str(destination),
            plan_prosody("neutral", 0), adaptive_mastering=True,
            control=control, runner=runner, stage=stage)
        if mastered.get("path"):
            result["raw_path"] = result["path"]
            result["path"] = str(mastered["path"])
            result["bvi_mastering"] = mastered.get("mastering")
            result["duration"] = float(mastered.get("duration") or duration)
            if manifest_path and Path(manifest_path).is_file():
                mastered_manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
                mastered_manifest["audio_sha256"] = file_sha256(result["path"])
                mastered_sidecar = Path(result["path"]).with_suffix(".segments.json")
                _atomic_json(mastered_sidecar, mastered_manifest)
                result["segment_manifest_path"] = str(mastered_sidecar)
    if request.auto_correct_errors:
        from ...narration_service import _attempt_one_automatic_retry
        result.update(_attempt_one_automatic_retry(result, request, spoken_text,
            progress=progress, runner=runner, control=control, stage=stage,
            audio_chunk=audio_chunk))
    return result
