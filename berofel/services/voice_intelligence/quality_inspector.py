"""Optional local speech-text inspection using only Parakeet TDT ONNX INT8.

This must be requested explicitly: ASR adds latency and memory load. Metrics
are diagnostic edit rates, not calibrated perceptual or voice-identity scores.
"""
from __future__ import annotations

from pathlib import Path
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import unicodedata
import wave
from typing import Callable

from ..ai_cache import cache_root, digest, file_sha256
from .text_normalizer import normalize_pt_br

PARAKEET_CHECK_CACHE_VERSION = 1
_PARAKEET_CHECK_LOCK = threading.RLock()


def _normalized_words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", str(text or "").casefold())
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return re.findall(r"[a-z0-9]+", folded)


def _edit_distance(left, right) -> int:
    """Levenshtein distance using O(min(n,m)) memory."""
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, a in enumerate(left, 1):
        current = [i]
        for j, b in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[j] + 1,
                               previous[j - 1] + (a != b)))
        previous = current
    return previous[-1]


def calculate_text_error_rates(expected: str, recognized: str) -> dict:
    """Return WER/CER-like normalized edit rates, unbounded above at 1.0."""
    # Compare numeric forms on the same spoken-text representation, while
    # leaving both displayed source strings untouched for the user.
    expected_comparable = normalize_pt_br(str(expected or "")).spoken
    recognized_comparable = normalize_pt_br(str(recognized or "")).spoken
    expected_words = _normalized_words(expected_comparable)
    recognized_words = _normalized_words(recognized_comparable)
    expected_chars = "".join(expected_words)
    recognized_chars = "".join(recognized_words)
    word_errors = _edit_distance(expected_words, recognized_words)
    char_errors = _edit_distance(expected_chars, recognized_chars)
    edit_counts = _word_edit_counts(expected_words, recognized_words)
    substitutions, deletions, insertions = edit_counts or (None, None, None)
    return {
        "word_error_rate": word_errors / max(1, len(expected_words)),
        "character_error_rate": char_errors / max(1, len(expected_chars)),
        "expected_word_count": len(expected_words),
        "recognized_word_count": len(recognized_words),
        "word_edit_count": word_errors,
        "substitutions": substitutions,
        "deletions": deletions,
        "insertions": insertions,
        "character_edit_count": char_errors,
        "comparison_normalization": "pt-br-deterministic-v2",
    }


def _word_edit_counts(expected: list[str], recognized: list[str]) -> tuple[int, int, int] | None:
    """Return deterministic S/D/I counts from a minimum-edit alignment."""
    rows, columns = len(expected) + 1, len(recognized) + 1
    # Segment-local traceback stays bounded. Long full-narration comparisons
    # retain the row-memory edit-distance metric but omit counts instead of
    # allocating a quadratic Python matrix.
    if rows * columns > 262_144:
        return None
    costs = [[0] * columns for _ in range(rows)]
    back = [[""] * columns for _ in range(rows)]
    for i in range(1, rows):
        costs[i][0] = i
        back[i][0] = "D"
    for j in range(1, columns):
        costs[0][j] = j
        back[0][j] = "I"
    for i in range(1, rows):
        for j in range(1, columns):
            if expected[i - 1] == recognized[j - 1]:
                costs[i][j] = costs[i - 1][j - 1]
                back[i][j] = "M"
                continue
            # Prefer substitutions over a delete+insert pair on ties.
            choices = ((costs[i - 1][j - 1] + 1, "S"),
                       (costs[i - 1][j] + 1, "D"),
                       (costs[i][j - 1] + 1, "I"))
            costs[i][j], back[i][j] = min(choices, key=lambda item: item[0])
    substitutions = deletions = insertions = 0
    i, j = len(expected), len(recognized)
    while i or j:
        operation = back[i][j]
        if operation == "M":
            i -= 1; j -= 1
        elif operation == "S":
            substitutions += 1; i -= 1; j -= 1
        elif operation == "D":
            deletions += 1; i -= 1
        elif operation == "I":
            insertions += 1; j -= 1
        else:
            break
    return substitutions, deletions, insertions


def classify_segment_retry(metrics: dict, *, alignment_reliable: bool = True) -> str:
    """Conservative PASS/REVIEW/RETRY decision; ASR disagreement is not proof."""
    if not bool(metrics.get("audio_valid", True)):
        return "RETRY"
    if not alignment_reliable:
        return "REVIEW"
    expected = max(1, int(metrics.get("expected_word_count", 0) or 0))
    deletions = max(0, int(metrics.get("deletions", 0) or 0))
    if deletions >= 2 and deletions / expected >= 0.25:
        return "RETRY"
    if metrics.get("repeated_word_sequence") and metrics.get("repetition_confirmed"):
        return "RETRY"
    if metrics.get("premature_ending_confirmed"):
        return "RETRY"
    if float(metrics.get("word_error_rate", 0.0) or 0.0) >= 0.15:
        return "REVIEW"
    return "PASS"


def calculate_segment_error_rates(segments, words) -> dict:
    """Localize Parakeet text differences to saved narration segments.

    Words are assigned only from their real timestamps (midpoint within a
    segment). If the ASR adapter has no valid word times, localization is
    unavailable; this function never fabricates proportional timestamps.
    The result recommends listening, never automatic regeneration.
    """
    valid_words = []
    for word in words or ():
        if not isinstance(word, dict) or not str(word.get("text") or "").strip():
            continue
        try:
            start = float(word.get("start"))
            end = float(word.get("end"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(start) and math.isfinite(end) and start >= 0 and end > start:
            valid_words.append((start, end, str(word["text"]).strip()))
    if not valid_words:
        return {"available": False, "method": None, "segments": [],
                "recommended_segment_indexes": [],
                "note": "Parakeet não forneceu timestamps de palavra válidos; localização por trecho indisponível."}

    reports = []
    for position, segment in enumerate(segments or (), 1):
        if not isinstance(segment, dict):
            continue
        try:
            start = float(segment.get("start_seconds"))
            end = float(segment.get("end_seconds"))
        except (TypeError, ValueError):
            continue
        expected = str(segment.get("spoken_text") or "").strip()
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end and expected):
            continue
        # Midpoints avoid assigning a boundary-spanning ASR word to two chunks.
        recognized_words = [text for word_start, word_end, text in valid_words
                            if start <= (word_start + word_end) * 0.5 < end]
        recognized = " ".join(recognized_words)
        rates = calculate_text_error_rates(expected, recognized)
        wer = float(rates["word_error_rate"])
        reports.append({
            "segment_index": int(segment.get("index", position)) - 1,
            "start_seconds": start,
            "end_seconds": end,
            "expected_text": expected,
            "recognized_text": recognized,
            "word_error_rate": wer,
            "character_error_rate": float(rates["character_error_rate"]),
            "expected_word_count": rates["expected_word_count"],
            "recognized_word_count": rates["recognized_word_count"],
            "substitutions": rates["substitutions"],
            "deletions": rates["deletions"],
            "insertions": rates["insertions"],
            "review_recommended": wer > 0.0,
        })
    if not reports:
        return {"available": False, "method": None, "segments": [],
                "recommended_segment_indexes": [],
                "note": "Manifesto sem limites temporais e texto de trecho válidos."}
    suggestions = sorted((item for item in reports if item["review_recommended"]),
                         key=lambda item: (-item["word_error_rate"], item["segment_index"]))
    return {
        "available": True,
        "method": "parakeet_word_timestamp_midpoint_per_saved_segment",
        "segments": reports,
        "recommended_segment_indexes": [item["segment_index"] for item in suggestions],
        "note": ("WER/CER por segmento são pistas para ouvir e revisar; não comprovam erro "
                 "de síntese nem iniciam regeneração automaticamente."),
    }


def _read_verified_segment_manifest(source: Path, expected_text: str,
                                    source_sha256: str | None,
                                    audio_duration: float | None) -> list[dict] | None:
    """Read a sidecar only when its audio/text hashes and frame ranges agree."""
    sidecar = source.with_suffix(".segments.json")
    if not source_sha256 or not sidecar.is_file():
        return None
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        from ..narration_service import NARRATION_SEGMENT_MANIFEST_VERSION
        expected_hash = hashlib.sha256(str(expected_text).encode("utf-8")).hexdigest()
        if (not isinstance(payload, dict) or
                payload.get("schema_version") != NARRATION_SEGMENT_MANIFEST_VERSION or
                payload.get("audio_sha256") != source_sha256 or
                payload.get("spoken_text_sha256") != expected_hash):
            return None
        rate = int(payload.get("sample_rate", 0))
        total_frames = int(payload.get("total_frames", 0))
        segments = payload.get("segments")
        if rate <= 0 or total_frames <= 0 or not isinstance(segments, list) or len(segments) < 2:
            return None
        cursor = 0
        expected_segments = []
        for index, segment in enumerate(segments, 1):
            if not isinstance(segment, dict):
                return None
            start_frame = int(segment.get("start_frame", -1))
            end_frame = int(segment.get("end_frame", -1))
            spoken = str(segment.get("spoken_text") or "").strip()
            if (int(segment.get("index", -1)) != index or start_frame != cursor or
                    end_frame <= start_frame or end_frame > total_frames or not spoken):
                return None
            expected_segments.append({
                "index": index,
                "start_seconds": start_frame / rate,
                "end_seconds": end_frame / rate,
                "spoken_text": spoken,
            })
            cursor = end_frame
        if cursor != total_frames:
            return None
        joined = " ".join(item["spoken_text"] for item in expected_segments)
        if _normalized_words(joined) != _normalized_words(expected_text):
            return None
        if audio_duration is not None and abs(total_frames / rate - float(audio_duration)) > .03:
            return None
        return expected_segments
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None


def calculate_temporal_coverage(words, audio_duration: float | None) -> dict:
    """Report where Parakeet's last word ends; never label it as truncation.

    Word timestamps can include VAD padding and ASR alignment error. A tail gap
    is therefore a listening cue, not proof that synthesis omitted speech.
    """
    valid_ends = []
    for word in words or ():
        try:
            end = float(word.get("end"))
        except (AttributeError, TypeError, ValueError):
            continue
        if end >= 0 and math.isfinite(end):
            valid_ends.append(end)
    if audio_duration is None or not audio_duration or float(audio_duration) <= 0:
        return {"audio_duration_seconds": None,
                "last_recognized_word_end_seconds": max(valid_ends) if valid_ends else None,
                "trailing_gap_seconds": None,
                "review_ending": False,
                "note": "WAV duration or word timestamps unavailable."}
    duration = float(audio_duration)
    last_end = min(duration, max(valid_ends)) if valid_ends else None
    gap = max(0.0, duration - last_end) if last_end is not None else None
    return {
        "audio_duration_seconds": duration,
        "last_recognized_word_end_seconds": last_end,
        "trailing_gap_seconds": gap,
        "review_ending": bool(gap is not None and gap >= 1.5),
        "note": ("Possible long tail pause or unrecognized ending; listen manually."
                 if gap is not None and gap >= 1.5 else
                 "Timing is diagnostic only; it does not prove truncation."),
    }


def calculate_speech_rate(words, audio_duration: float | None) -> dict:
    """Estimate spoken-word rate from real Parakeet word timestamps.

    ``wpm_wall`` uses the complete WAV duration. ``wpm_active`` uses the union
    of valid word intervals, so overlaps in ASR alignment are not double
    counted. These are diagnostics, not a calibrated speaking-style score.
    No timestamps are synthesized when the adapter only provides segments.
    """
    duration = None
    try:
        candidate = float(audio_duration)
        if math.isfinite(candidate) and candidate > 0:
            duration = candidate
    except (TypeError, ValueError):
        pass

    intervals: list[tuple[float, float]] = []
    word_count = 0
    for word in words or ():
        if not isinstance(word, dict) or not str(word.get("text") or "").strip():
            continue
        try:
            start, end = float(word.get("start")), float(word.get("end"))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start) and math.isfinite(end) and end > start):
            continue
        start = max(0.0, start)
        if duration is not None:
            end = min(duration, end)
        if end <= start:
            continue
        word_count += 1
        intervals.append((start, end))

    if not intervals:
        return {"word_count": 0, "active_speech_seconds": None,
                "wpm_wall": None, "wpm_active": None,
                "inter_word_gap_count": 0,
                "inter_word_gap_p50_seconds": None,
                "inter_word_gap_p90_seconds": None,
                "gaps_at_least_0_2_seconds": None,
                "gaps_at_least_0_5_seconds": None,
                "gaps_at_least_1_second": None,
                "timestamp_basis": "parakeet_word_timestamps",
                "note": "No valid Parakeet word timestamps; speech rate unavailable."}

    intervals.sort()
    active = 0.0
    gaps: list[float] = []
    start, end = intervals[0]
    for next_start, next_end in intervals[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            gaps.append(next_start - end)
            active += end - start
            start, end = next_start, next_end
    active += end - start

    def percentile_nearest_rank(values: list[float], fraction: float) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        index = max(0, math.ceil(fraction * len(ordered)) - 1)
        return ordered[index]

    return {
        "word_count": word_count,
        "active_speech_seconds": active,
        "wpm_wall": (60.0 * word_count / duration if duration is not None else None),
        "wpm_active": 60.0 * word_count / active if active > 0 else None,
        "active_fraction": (min(1.0, active / duration) if duration is not None else None),
        "inter_word_gap_count": len(gaps),
        "inter_word_gap_p50_seconds": percentile_nearest_rank(gaps, .50),
        "inter_word_gap_p90_seconds": percentile_nearest_rank(gaps, .90),
        "gaps_at_least_0_2_seconds": sum(gap >= .2 for gap in gaps),
        "gaps_at_least_0_5_seconds": sum(gap >= .5 for gap in gaps),
        "gaps_at_least_1_second": sum(gap >= 1.0 for gap in gaps),
        "timestamp_basis": "parakeet_word_timestamps",
        "note": ("Approximate word-boundary gaps from Parakeet alignment; not confirmed "
                 "silence, emotion, or a calibrated voice-quality score."),
    }


def inspect_pcm16_wav(path: str | Path, *, block_seconds: float = 1.0) -> dict:
    """Measure normalized mono PCM16 in bounded blocks (no whole-file load)."""
    if block_seconds <= 0:
        raise ValueError("block_seconds precisa ser positivo")
    square_sum = 0.0
    peak = clipped = near_silence = count = 0
    with wave.open(str(path), "rb") as wav:
        channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
        if channels != 1 or width != 2 or rate <= 0 or wav.getcomptype() != "NONE":
            raise ValueError("O WAV temporário precisa ser PCM16 mono válido.")
        frame_block = max(1, int(rate * block_seconds))
        while True:
            raw = wav.readframes(frame_block)
            if not raw:
                break
            usable = len(raw) - len(raw) % 2
            if not usable:
                continue
            try:
                import numpy as np
            except ImportError:
                from array import array
                values = array("h")
                values.frombytes(raw[:usable])
                if __import__("sys").byteorder != "little":
                    values.byteswap()
                for sample in values:
                    magnitude = abs(sample)
                    square_sum += sample * sample
                    peak = max(peak, magnitude)
                    clipped += magnitude >= 32760
                    near_silence += magnitude <= 16
                count += len(values)
            else:
                values = np.frombuffer(raw[:usable], dtype="<i2").astype(np.int32)
                magnitude = np.abs(values)
                square_sum += float(np.dot(values.astype(np.float64), values))
                peak = max(peak, int(magnitude.max(initial=0)))
                clipped += int(np.count_nonzero(magnitude >= 32760))
                near_silence += int(np.count_nonzero(magnitude <= 16))
                count += int(values.size)
        if not count:
            raise ValueError("O WAV temporário não contém amostras PCM.")
        duration = count / rate
    rms = math.sqrt(square_sum / count) / 32768.0
    peak_norm = peak / 32768.0
    rms_dbfs = 20 * math.log10(max(rms, 1e-12))
    peak_dbfs = 20 * math.log10(max(peak_norm, 1e-12))
    # Only exact digital silence skips ASR. A very quiet but nonzero voice can
    # still contain useful speech, so low-level audio is warned about, not
    # silently withheld from Parakeet.
    digitally_silent = peak == 0
    warnings = []
    if digitally_silent:
        warnings.append("O WAV contém silêncio digital (todas as amostras são zero).")
    elif peak <= 32:
        warnings.append("O pico do WAV está extremamente baixo; confira o nível e a inteligibilidade.")
    if clipped / count >= .001:
        warnings.append("Há amostras próximas do clipping; confira o áudio manualmente.")
    if rms_dbfs < -45 and not digitally_silent:
        warnings.append("O nível médio está baixo; confira o áudio manualmente.")
    return {
        "audio_duration_seconds": duration,
        "audio_rms_dbfs": rms_dbfs,
        "audio_peak_dbfs": peak_dbfs,
        "audio_clipped_fraction": clipped / count,
        "audio_near_silence_fraction": near_silence / count,
        "audio_sample_count": count,
        "audio_integrity_method": "bounded_pcm16_rms_peak_clip_v1",
        "audio_digitally_silent": digitally_silent,
        "audio_warnings": warnings,
    }


def _parakeet_cache_identity() -> dict:
    """Describe the installed ASR/runtime without loading either model."""
    from .. import parakeet_asr
    from importlib.metadata import PackageNotFoundError, version

    def package_version(name: str) -> str:
        try:
            return version(name)
        except PackageNotFoundError:
            return "not-installed"

    model_files = []
    model_root_identity = "unavailable"
    try:
        from ..model_paths import parakeet_tdt_model_dir
        model_root = Path(parakeet_tdt_model_dir())
        model_root_identity = "available"
        for model in sorted((item for item in model_root.rglob("*") if item.is_file()),
                            key=lambda item: item.relative_to(model_root).as_posix().casefold()):
            try:
                stat = model.stat()
                model_files.append({"name": model.relative_to(model_root).as_posix(),
                                    "size": stat.st_size,
                                    "mtime_ns": stat.st_mtime_ns})
            except OSError:
                continue
    except (OSError, RuntimeError, ValueError):
        # A missing/unreadable model changes the key to an empty inventory;
        # it can never turn a previous cache entry into a hit accidentally.
        model_root_identity = "unavailable"
        model_files = []
    try:
        adapter_source = Path(parakeet_asr.__file__).resolve()
        adapter_hash = file_sha256(adapter_source) if adapter_source.is_file() else None
    except (OSError, TypeError, ValueError):
        adapter_hash = None
    ffmpeg_identity = None
    try:
        from ..ffmpeg import ffmpeg_path
        ffmpeg = Path(ffmpeg_path())
        stat = ffmpeg.stat()
        ffmpeg_identity = {"path": str(ffmpeg.resolve()), "size": stat.st_size,
                           "mtime_ns": stat.st_mtime_ns}
    except (OSError, RuntimeError, ValueError):
        pass
    return {
        "cache_version": PARAKEET_CHECK_CACHE_VERSION,
        "adapter_model": parakeet_asr.MODEL_NAME,
        "adapter_source_sha256": adapter_hash,
        "sample_rate": parakeet_asr.SAMPLE_RATE,
        "adapter_max_speech_seconds": parakeet_asr.MAX_SPEECH_SECONDS,
        "onnx_asr_version": package_version("onnx-asr"),
        "onnxruntime_version": package_version("onnxruntime"),
        "provider": "CPUExecutionProvider",
        "model_inventory": model_root_identity,
        "model_files": model_files,
        "ffmpeg": ffmpeg_identity,
        "normalization": "ffmpeg-mono-16k-pcm16-v1",
        "integrity_method": "bounded_pcm16_rms_peak_clip_v1",
    }


def _parakeet_cache_path(source: Path,
                         directory: str | Path | None,
                         source_sha256: str | None = None) -> tuple[Path, str]:
    identity = {"source_sha256": source_sha256 or file_sha256(source),
                # CPU thread count changes throughput, not the ASR contract;
                # reuse transcript results across thread-count adjustments.
                "pipeline": _parakeet_cache_identity()}
    key = digest(identity)
    root = (Path(directory).expanduser().resolve() if directory is not None else
            cache_root() / "voice_quality" / "parakeet")
    return root / key[:2] / f"{key}.json", key


def _read_parakeet_cache(path: Path, key: str) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        result = payload.get("result") if isinstance(payload, dict) else None
        if (payload.get("schema") != PARAKEET_CHECK_CACHE_VERSION or
                payload.get("key") != key or not isinstance(result, dict) or
                not isinstance(result.get("recognized_text"), str) or
                not isinstance(result.get("words"), list) or
                not isinstance(result.get("audio_metrics"), dict) or
                not isinstance(result.get("backend"), str)):
            return None
        metrics = result["audio_metrics"]
        for field in ("audio_duration_seconds", "audio_rms_dbfs", "audio_peak_dbfs",
                      "audio_clipped_fraction", "audio_near_silence_fraction",
                      "audio_sample_count"):
            value = metrics.get(field)
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                return None
        if (metrics["audio_duration_seconds"] <= 0 or
                metrics["audio_sample_count"] <= 0 or
                not isinstance(metrics.get("audio_digitally_silent"), bool) or
                not isinstance(metrics.get("audio_warnings"), list)):
            return None
        # Do not trust a partially written or manually edited cache payload.
        for word in result["words"]:
            if not isinstance(word, dict):
                return None
            for field in ("start", "end"):
                value = word.get(field)
                if value is not None and (not isinstance(value, (int, float)) or
                                          not math.isfinite(float(value))):
                    return None
        return result
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _write_parakeet_cache(path: Path, key: str, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump({"schema": PARAKEET_CHECK_CACHE_VERSION, "key": key,
                       "result": result}, stream, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def inspect_generated_wav_with_parakeet(
    audio_path: str | Path, expected_spoken_text: str, *,
    transcriber: Callable | None = None, control=None, stage=None,
    ffmpeg: str | None = None, threads: int = 4, runner: Callable | None = None,
    cache_directory: str | Path | None = None,
) -> dict:
    """Transcribe a generated WAV with local Parakeet; never calls another ASR.

    A short temporary 16 kHz mono copy is created for the Parakeet adapter.
    It is deleted on exit. The source WAV is never modified and the check does
    not start playback or regenerate the narration.
    """
    source = Path(audio_path).expanduser().resolve()
    if not source.is_file() or source.stat().st_size <= 44:
        raise ValueError("O WAV para inspeção não existe ou está incompleto.")
    if not str(expected_spoken_text or "").strip():
        raise ValueError("O texto esperado para a verificação está vazio.")
    if control:
        control.checkpoint()
    sidecar = source.with_suffix(".segments.json")
    source_sha256 = None
    if transcriber is None or sidecar.is_file():
        try:
            source_sha256 = file_sha256(source)
        except OSError:
            # The canonical checker will proceed without cache; segment
            # localization also fails closed if file identity is unavailable.
            pass
    cache_file = cache_key = None
    cached = None
    # Injected transcribers are test/custom adapters and are deliberately not
    # mixed with the canonical Parakeet cache namespace.
    if transcriber is None:
        try:
            cache_file, cache_key = _parakeet_cache_path(
                source, cache_directory, source_sha256=source_sha256)
            with _PARAKEET_CHECK_LOCK:
                cached = _read_parakeet_cache(cache_file, cache_key)
        except (OSError, RuntimeError, ValueError, ImportError):
            # Cache/hash/model-inventory problems must not block a manual check.
            cache_file = cache_key = None
    if cached is not None:
        if stage:
            stage("Cache local · reutilizando a verificação Parakeet desta mídia")
        if control:
            control.checkpoint()
        audio_metrics = cached["audio_metrics"]
        result = {"words": cached["words"], "backend": cached["backend"]}
        recognized = cached["recognized_text"]
        verification_skipped_reason = cached.get("verification_skipped_reason")
        cache_hit = True
    else:
        if stage:
            stage("FFmpeg · preparando uma cópia temporária para o Parakeet")
        cache_hit = False
        audio_metrics = None
        result = None
        recognized = ""
        verification_skipped_reason = None
    if cached is None:
        if ffmpeg is None:
            from ..ffmpeg import ffmpeg_path
            ffmpeg = ffmpeg_path()
        with tempfile.TemporaryDirectory(prefix="bfs_parakeet_voice_check_") as folder:
            normalized = Path(folder) / "generated_16k.wav"
            command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                       "-y", "-i", str(source), "-map", "0:a:0", "-vn", "-ac",
                       "1", "-ar", "16000", "-c:a", "pcm_s16le", str(normalized)]
            process_runner = runner or subprocess.run
            try:
                if control:
                    done = control.run(command, timeout=180, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, text=True, encoding="utf-8",
                        errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                else:
                    done = process_runner(command, timeout=180, capture_output=True,
                        text=True, encoding="utf-8", errors="replace",
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("A preparação do WAV para o Parakeet excedeu 180 segundos.") from exc
            if done.returncode or not normalized.is_file() or normalized.stat().st_size <= 44:
                detail = (done.stderr or done.stdout or "").strip()[-500:]
                raise RuntimeError("Não foi possível preparar o WAV para o Parakeet." +
                                   (f" Detalhe: {detail}" if detail else ""))
            if control:
                control.checkpoint()
            audio_metrics = inspect_pcm16_wav(normalized)
            if audio_metrics["audio_digitally_silent"]:
                recognized = ""
                result = {"words": []}
                verification_skipped_reason = "Parakeet não foi iniciado porque o WAV está silencioso."
            else:
                if stage:
                    stage("Parakeet TDT v3 ONNX INT8 · verificando o texto sintetizado")
                if transcriber is None:
                    from ..parakeet_asr import transcribe_file
                    result = transcribe_file(normalized, threads=threads,
                                             control=control)
                else:
                    result = transcriber(normalized)
                if control:
                    control.checkpoint()
                segments = result.get("segments") or []
                recognized = str(result.get("text") or " ".join(
                    str(segment.get("text") or "") for segment in segments)).strip()
                verification_skipped_reason = None
            if cache_file is not None and cache_key is not None:
                cache_result = {"recognized_text": recognized,
                                "words": result.get("words") or [],
                                "audio_metrics": audio_metrics,
                                "verification_skipped_reason": verification_skipped_reason,
                                "backend": str(result.get("backend") or
                                    ("not_run" if verification_skipped_reason else "onnxruntime-cpu"))}
                try:
                    with _PARAKEET_CHECK_LOCK:
                        _write_parakeet_cache(cache_file, cache_key, cache_result)
                except (OSError, TypeError, ValueError):
                    # A read-only cache must not prevent inspection of a WAV.
                    pass
    audio_duration = audio_metrics["audio_duration_seconds"]
    temporal = calculate_temporal_coverage(result.get("words"), audio_duration)
    speech_rate = calculate_speech_rate(result.get("words"), audio_duration)
    rates = calculate_text_error_rates(expected_spoken_text, recognized)
    segment_quality = {"available": False, "method": None, "segments": [],
                       "recommended_segment_indexes": [],
                       "note": "Não há manifesto de segmentos compatível com este WAV."}
    manifest_segments = _read_verified_segment_manifest(
        source, expected_spoken_text, source_sha256, audio_duration)
    if manifest_segments is not None:
        segment_quality = calculate_segment_error_rates(
            manifest_segments, result.get("words"))
    return {
        **rates,
        **temporal,
        "speech_rate": speech_rate,
        "segment_quality": segment_quality,
        **audio_metrics,
        "recognized_text": recognized,
        "verification_skipped_reason": verification_skipped_reason,
        "asr_model": "Parakeet TDT v3 ONNX INT8",
        "provider": (None if verification_skipped_reason else "CPUExecutionProvider"),
        "backend": str(result.get("backend") or
                       ("not_run" if verification_skipped_reason else "onnxruntime-cpu")),
        "cache_hit": cache_hit,
        "review_required": True,
        "metric_note": "Heuristic text edit rates; not a perceptual MOS or identity score.",
    }
