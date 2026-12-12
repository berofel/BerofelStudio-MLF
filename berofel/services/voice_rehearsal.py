"""Private, bounded rehearsal loop for local Qwen narration.

Only one candidate WAV is ever materialized in a rehearsal directory. Accepted
segment PCM is held in memory until the user accepts the assembled preview; it
is never written to the session JSON or retained between editor sessions.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid
import wave
from typing import Callable, Mapping

SCHEMA_VERSION = 1
DEFAULT_MAX_ATTEMPTS = 5
MAX_ATTEMPTS = 8
MAX_AUDIO_SECONDS = 600.0
ALLOWED_SAMPLE_RATES = {16000, 24000, 32000, 44100, 48000}


@dataclass(frozen=True)
class RehearsalSpan:
    index: int
    start: int
    end: int
    text: str


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def split_transcript(text: str) -> list[RehearsalSpan]:
    """Split by the editor's sentence boundaries and retain verified offsets."""
    source = str(text or "")
    if not source.strip():
        raise ValueError("Revise a transcrição antes de iniciar o ensaio.")
    from .voice_intelligence.narrative_interpreter import sentence_spans

    spans = []
    for start, end, sentence in sentence_spans(source):
        start, end = int(start), int(end)
        if not (0 <= start < end <= len(source)):
            raise ValueError("A segmentação retornou offsets inválidos.")
        if source[start:end].strip() != str(sentence).strip():
            raise ValueError("Os offsets da transcrição não correspondem ao texto-fonte.")
        if str(sentence).strip():
            spans.append(RehearsalSpan(len(spans), start, end, str(sentence).strip()))
    if not spans:
        spans = [RehearsalSpan(0, 0, len(source), source.strip())]
    previous = 0
    for span in spans:
        if span.start < previous:
            raise ValueError("Os trechos da transcrição se sobrepõem.")
        previous = span.end
    covered = "".join(source[item.start:item.end] for item in spans)
    if "".join(covered.split()) != "".join(source.split()):
        raise ValueError("A segmentação não cobre todas as palavras da transcrição.")
    return spans


def validate_candidate_wav(path: str | Path, *, max_seconds: float = MAX_AUDIO_SECONDS) -> dict:
    """Validate the uncompressed local PCM attempt without decoding a copy."""
    candidate = Path(path)
    if candidate.is_symlink() or candidate.resolve().parent != candidate.parent.resolve():
        raise ValueError("O WAV temporário precisa ser um arquivo local da pasta de ensaio.")
    if not candidate.is_file() or candidate.stat().st_size <= 44:
        raise ValueError("A tentativa não produziu um WAV completo.")
    try:
        with wave.open(str(candidate), "rb") as wav:
            channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
            frames, compression = wav.getnframes(), wav.getcomptype()
            if channels != 1 or width not in {2, 4} or rate not in ALLOWED_SAMPLE_RATES:
                raise ValueError("WAV incompatível: esperado PCM mono em taxa local suportada.")
            if compression != "NONE" or frames <= 0:
                raise ValueError("WAV vazio ou comprimido não aceito no ensaio.")
            if frames / rate > max_seconds:
                raise ValueError("A tentativa excede o limite de duração do ensaio.")
            expected_bytes = frames * channels * width
            if candidate.stat().st_size < 44 + expected_bytes:
                raise ValueError("O WAV está truncado: dados PCM incompletos.")
            # Integer PCM cannot contain NaN/Inf; float WAV is not accepted.
            if width == 4:
                raise ValueError("PCM float32 requer validador explícito; formato não suportado.")
            return {"sample_rate": rate, "channels": channels,
                    "sample_width_bytes": width, "frames": frames,
                    "duration_seconds": frames / rate,
                    "sha256": _sha256_file(candidate)}
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"WAV inválido: {exc}") from exc


def _atomic_json(path: Path, payload: Mapping) -> None:
    fd, temporary_name = tempfile.mkstemp(prefix=".session-", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def rehearsal_root() -> Path:
    """Use the application's local cache namespace, never the source folder."""
    from .ai_cache import cache_root
    return cache_root().parent / "voice_rehearsals"


def recover_interrupted_sessions(root: str | Path | None = None) -> dict:
    """Remove stale attempt audio, retaining each small local session report."""
    base = Path(root) if root is not None else rehearsal_root()
    base = base.expanduser().resolve()
    if not base.exists():
        return {"removed": 0, "failed": 0}
    removed = failed = 0
    for child in base.iterdir():
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            resolved = child.resolve()
            if resolved.parent != base:
                continue
            lock_file = resolved / "session.lock"
            if lock_file.is_file():
                try:
                    pid = int(lock_file.read_text(encoding="ascii").strip())
                    os.kill(pid, 0)
                    continue
                except PermissionError:
                    continue
                except (OSError, ValueError, ProcessLookupError):
                    pass
                lock_file.unlink(missing_ok=True)
            for name in ("candidate.pending.wav", "candidate.pending.part.wav",
                         "candidate.wav"):
                attempt = resolved / name
                if attempt.is_file() and not attempt.is_symlink():
                    attempt.unlink()
                    removed += 1
            for attempt in resolved.glob("candidate-*.pending.wav"):
                if attempt.is_file() and not attempt.is_symlink() and attempt.resolve().parent == resolved:
                    attempt.unlink()
                    removed += 1
            for transient in resolved.glob(".rehearsal-*"):
                if (transient.is_file() and not transient.is_symlink() and
                        transient.resolve().parent == resolved):
                    transient.unlink()
            manifest = resolved / "session.json"
            if manifest.is_file():
                try:
                    payload = json.loads(manifest.read_text(encoding="utf-8"))
                    if payload.get("status") in {"running", "awaiting_manual_approval"}:
                        payload["status"] = "interrupted_recovered"
                        _atomic_json(manifest, payload)
                except (OSError, ValueError, TypeError):
                    pass
        except OSError:
            failed += 1
    return {"removed": removed, "failed": failed}


class VoiceRehearsal:
    """Run bounded segment retries with explicit audio-file lifecycle.

    ``generate`` must write only to the supplied exclusive pending WAV and
    return JSON-safe runtime metadata. ``evaluate`` must close all file readers
    before returning. Neither callback may play audio or access a network.
    """

    def __init__(self, reference_audio: str | Path, transcript: str, *,
                 engine: str, runtime_fingerprint: str,
                 generate: Callable, evaluate: Callable,
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                 root: str | Path | None = None, cancel: Callable | None = None,
                 on_event: Callable[[dict], None] | None = None,
                 reference_diagnostics: Mapping | None = None,
                 reference_pause_after_seconds: Mapping[int, float] | None = None):
        self.reference = Path(reference_audio).expanduser().resolve()
        if not self.reference.is_file():
            raise FileNotFoundError("O áudio de referência não foi encontrado.")
        if self.reference.stat().st_size <= 44:
            raise ValueError("O áudio de referência está vazio ou incompleto.")
        self.reference_sha256 = _sha256_file(self.reference)
        self.transcript = str(transcript or "")
        self.transcript_hash = hashlib.sha256(self.transcript.encode("utf-8")).hexdigest()
        self.spans = split_transcript(self.transcript)
        self.engine = str(engine)
        self.runtime_fingerprint = str(runtime_fingerprint)
        self.generate = generate
        self.evaluate = evaluate
        self.max_attempts = max(1, min(MAX_ATTEMPTS, int(max_attempts)))
        self.cancel = cancel or (lambda: False)
        self.on_event = on_event
        pauses = {}
        for index, seconds in (reference_pause_after_seconds or {}).items():
            value = float(seconds)
            if not math.isfinite(value) or value < 0:
                raise ValueError("Pausa da referência inválida.")
            pauses[int(index)] = value
        self.reference_pause_after_seconds = pauses
        self.root = (Path(root) if root is not None else rehearsal_root()).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.session_id = uuid.uuid4().hex
        self.folder = (self.root / self.session_id).resolve()
        if self.folder.parent != self.root:
            raise ValueError("Diretório de ensaio fora da raiz privada.")
        self.folder.mkdir(mode=0o700)
        self.pending = self.folder / "candidate.pending.wav"
        self.candidate = self.folder / "candidate.wav"
        self.manifest_path = self.folder / "session.json"
        self.lock_path = self.folder / "session.lock"
        self.lock_path.write_text(str(os.getpid()), encoding="ascii")
        self._segment_pcm: list[tuple[RehearsalSpan, dict, bytes]] = []
        self._assembled_frames = 0
        self._closed = False
        self._metadata = {
            "schema_version": SCHEMA_VERSION, "session_id": self.session_id,
            "reference_sha256": self.reference_sha256,
            "transcript_sha256": self.transcript_hash,
            "transcript": self.transcript,
            "engine": self.engine, "runtime_fingerprint": self.runtime_fingerprint,
            "max_attempts_per_segment": self.max_attempts, "segments": [],
            "reference_diagnostics": _json_safe(reference_diagnostics or {}),
            "reference_pause_after_seconds": {
                str(index): seconds for index, seconds in sorted(pauses.items())},
            "created_unix": time.time(), "status": "running",
        }
        _atomic_json(self.manifest_path, self._metadata)

    def _emit(self, event: dict) -> None:
        if self.on_event:
            self.on_event(dict(event))

    def _checkpoint(self) -> None:
        if self.cancel():
            raise RehearsalCancelled("Ensaio cancelado pelo usuário.")

    def _remove_attempt(self) -> None:
        # Do not unlink arbitrary paths: these two names are fixed children of
        # this newly-created, unique session directory.
        worker_pending = self.folder / "candidate.pending.part.wav"
        for path in (self.pending, worker_pending, self.candidate):
            if path.exists():
                if path.resolve().parent != self.folder:
                    raise RuntimeError("Recusa de limpeza fora da pasta exclusiva do ensaio.")
                path.unlink()
            if path.exists():
                raise OSError(f"Não foi possível liberar o WAV temporário {path.name}.")

    def _save(self) -> None:
        _atomic_json(self.manifest_path, self._metadata)

    def run(self, *, initial_parameters: Mapping | None = None,
            supported_parameters: set[str] | None = None) -> dict:
        parameters = dict(initial_parameters or {})
        supported = set(supported_parameters or ())
        try:
            self._run_segments(parameters, supported)
            self._checkpoint()
            self._assemble_preview()
            if _sha256_file(self.reference) != self.reference_sha256:
                raise RuntimeError("O hash da referência mudou durante o ensaio.")
            self._metadata["status"] = "awaiting_manual_approval"
            self._save()
            return {"session_id": self.session_id, "preview_path": str(self.candidate),
                    "report_path": str(self.manifest_path),
                    "segments": self._metadata["segments"],
                    "reference_unchanged": True}
        except BaseException as exc:
            self._metadata["status"] = (
                "cancelled" if isinstance(exc, RehearsalCancelled) else "failed")
            self.cleanup()
            raise

    def _run_segments(self, parameters: dict, supported: set[str]) -> None:
        from .voice_intelligence.quality_inspector import calculate_text_error_rates

        for span in self.spans:
            self._checkpoint()
            attempt_records = []
            best_pcm = None
            best_info = None
            best_wer = math.inf
            best_diagnosis = None
            current = dict(parameters)
            no_improvement = 0
            segment_record = {"index": span.index, "offset_start": span.start,
                "offset_end": span.end, "text": span.text, "attempts": [],
                "best_attempt": None, "next_adjustment": None}
            self._metadata["segments"].append(segment_record)
            self._save()
            for attempt in range(1, self.max_attempts + 1):
                self._checkpoint()
                self._remove_attempt()
                if self.pending.exists() or self.candidate.exists():
                    raise RuntimeError("Há WAV de tentativa aberto/retido antes da geração.")
                self._emit({"state": "generating", "segment": span.index,
                            "attempt": attempt, "max_attempts": self.max_attempts})
                started = time.perf_counter()
                runtime = self.generate(span, dict(current), self.pending)
                self._checkpoint()
                if not isinstance(runtime, dict):
                    runtime = {}
                if not self.pending.is_file():
                    raise RuntimeError("O gerador não gravou no destino temporário exclusivo.")
                info = validate_candidate_wav(self.pending)
                os.replace(self.pending, self.candidate)
                info["generation_seconds"] = max(0.0, time.perf_counter() - started)
                info["runtime"] = _json_safe(runtime)
                info["segment_index"] = span.index
                self._emit({"state": "evaluating", "segment": span.index,
                            "attempt": attempt, "max_attempts": self.max_attempts})
                # Evaluator contract requires its handles to be closed before it returns.
                metrics = self.evaluate(self.candidate, span.text, info)
                self._checkpoint()
                if not isinstance(metrics, dict):
                    raise RuntimeError("O avaliador retornou um diagnóstico inválido.")
                report = _json_safe(metrics)
                report.setdefault("prosody_status", "não avaliada")
                report.setdefault("identity_status", "não avaliada")
                report.setdefault("confidence", "limitada")
                if metrics.get("recognized_text") is not None:
                    report["text"] = calculate_text_error_rates(
                        span.text, str(metrics.get("recognized_text") or ""))
                    text_available = True
                else:
                    report["text"] = {"available": False,
                        "note": "Verificação local de conteúdo indisponível nesta tentativa."}
                    text_available = False
                wer = (float(report["text"].get("word_error_rate", 1.0))
                       if text_available else 0.0)
                if not math.isfinite(wer):
                    wer = 1.0
                attempt_record = {"attempt": attempt, "parameters": _json_safe(current),
                    "runtime": _json_safe(info.get("runtime", {})),
                    "generation_seconds": info.get("generation_seconds"),
                    "audio": {k: info[k] for k in ("sample_rate", "channels",
                        "sample_width_bytes", "frames", "duration_seconds", "sha256")},
                    "diagnosis": report}
                attempt_records.append(attempt_record)
                segment_record["attempts"].append(attempt_record)
                current_rhythm_error = _rhythm_error(report)
                best_rhythm_error = (_rhythm_error(best_diagnosis)
                                     if best_diagnosis is not None else None)
                content_better = wer < best_wer
                rhythm_better = (wer == best_wer and current_rhythm_error is not None and
                    (best_rhythm_error is None or current_rhythm_error < best_rhythm_error))
                if content_better or rhythm_better:
                    best_wer, best_info = wer, info
                    best_diagnosis = report
                    segment_record["best_attempt"] = attempt
                    with wave.open(str(self.candidate), "rb") as wav:
                        best_pcm = (wav.getparams(), wav.readframes(wav.getnframes()))
                    no_improvement = 0
                else:
                    no_improvement += 1
                adjustment = _next_adjustment(current, supported, self.engine, wer,
                    best_wer, no_improvement, diagnosis=report) if text_available else None
                segment_record["next_adjustment"] = adjustment
                self._save()
                if adjustment is None or attempt == self.max_attempts:
                    break
                self._remove_attempt()
                current[adjustment["name"]] = adjustment["new"]
            if best_pcm is None:
                raise RuntimeError(f"Nenhuma tentativa válida para o trecho {span.index + 1}.")
            segment_frames = len(best_pcm[1]) // (
                best_pcm[0].nchannels * best_pcm[0].sampwidth)
            if self._segment_pcm:
                previous_params = self._segment_pcm[0][1]
                if (best_pcm[0].nchannels, best_pcm[0].sampwidth,
                        best_pcm[0].framerate, best_pcm[0].comptype) != (
                        previous_params.nchannels, previous_params.sampwidth,
                        previous_params.framerate, previous_params.comptype):
                    raise ValueError("O backend mudou o formato WAV entre trechos.")
            pause_frames = round(self.reference_pause_after_seconds.get(span.index - 1, 0.0)
                                 * best_pcm[0].framerate) if span.index else 0
            if ((self._assembled_frames + segment_frames + pause_frames) /
                    best_pcm[0].framerate) > MAX_AUDIO_SECONDS:
                raise ValueError("O ensaio excede o limite de 10 minutos de WAV temporário.")
            self._segment_pcm.append((span, best_pcm[0], best_pcm[1]))
            self._assembled_frames += segment_frames + pause_frames
            self._remove_attempt()
            parameters.update(current)
            self._save()

    def _assemble_preview(self) -> None:
        self._remove_attempt()
        params = None
        fd, name = tempfile.mkstemp(prefix="candidate-", suffix=".pending.wav", dir=self.folder)
        os.close(fd)
        pending = Path(name)
        try:
            with wave.open(str(pending), "wb") as output:
                for span, current_params, pcm in self._segment_pcm:
                    if params is None:
                        params = current_params
                        output.setparams(params)
                    elif (current_params.nchannels, current_params.sampwidth,
                          current_params.framerate, current_params.comptype) != (
                          params.nchannels, params.sampwidth, params.framerate, params.comptype):
                        raise ValueError("Formatos diferentes entre segmentos do ensaio.")
                    output.writeframes(pcm)
                    pause_seconds = self.reference_pause_after_seconds.get(span.index, 0.0)
                    pause_frames = round(pause_seconds * params.framerate)
                    if pause_frames:
                        output.writeframes(b"\x00" * pause_frames * params.nchannels * params.sampwidth)
            os.replace(pending, self.candidate)
            validate_candidate_wav(self.candidate)
        finally:
            pending.unlink(missing_ok=True)

    def retry_segment(self, index: int, *, supported_parameters: set[str] | None = None) -> dict:
        """Retry one selected segment with one supported preset change only."""
        try:
            return self._retry_segment(index, supported_parameters=supported_parameters)
        except BaseException as exc:
            self._metadata["status"] = (
                "cancelled" if isinstance(exc, RehearsalCancelled) else "failed")
            self.cleanup()
            raise

    def _retry_segment(self, index: int, *, supported_parameters: set[str] | None = None) -> dict:
        """Internal retry; public wrapper guarantees temporary-file cleanup."""
        if self._closed or not self._segment_pcm:
            raise RuntimeError("O ensaio não possui uma tentativa para revisar.")
        supported = set(supported_parameters or ())
        record = next((item for item in self._metadata["segments"]
                       if int(item["index"]) == int(index)), None)
        pcm_position = next((i for i, item in enumerate(self._segment_pcm)
                             if item[0].index == int(index)), None)
        if record is None or pcm_position is None:
            raise IndexError("Trecho de ensaio desconhecido.")
        if len(record["attempts"]) >= self.max_attempts:
            raise RuntimeError("O limite de tentativas deste trecho foi atingido.")
        old_params = dict(record["attempts"][-1].get("parameters") or {})
        latest_diagnosis = record["attempts"][-1].get("diagnosis", {})
        latest_wer = latest_diagnosis.get("text", {}).get("word_error_rate")
        best_wers = [item.get("diagnosis", {}).get("text", {}).get("word_error_rate")
                     for item in record["attempts"]]
        best_wers = [float(value) for value in best_wers
                     if isinstance(value, (int, float)) and math.isfinite(float(value))]
        adjustment = _next_adjustment(old_params, supported, self.engine,
            float(latest_wer) if isinstance(latest_wer, (int, float)) else 0.0,
            min(best_wers, default=1.0), 0, diagnosis=latest_diagnosis)
        if adjustment is None:
            raise RuntimeError("Não há outro controle de inferência validado para esta tentativa.")
        span = self.spans[int(index)]
        self._remove_attempt()
        self._checkpoint()
        parameters = dict(old_params)
        parameters[adjustment["name"]] = adjustment["new"]
        self._emit({"state": "generating", "segment": span.index,
                    "attempt": len(record["attempts"]) + 1,
                    "max_attempts": self.max_attempts})
        started = time.perf_counter()
        runtime = self.generate(span, parameters, self.pending)
        self._checkpoint()
        info = validate_candidate_wav(self.pending)
        os.replace(self.pending, self.candidate)
        info["generation_seconds"] = max(0.0, time.perf_counter() - started)
        info["runtime"] = _json_safe(runtime if isinstance(runtime, dict) else {})
        info["segment_index"] = span.index
        self._emit({"state": "evaluating", "segment": span.index,
                    "attempt": len(record["attempts"]) + 1,
                    "max_attempts": self.max_attempts})
        metrics = self.evaluate(self.candidate, span.text, info)
        self._checkpoint()
        report = _json_safe(metrics if isinstance(metrics, dict) else {})
        report.setdefault("prosody_status", "não avaliada")
        report.setdefault("identity_status", "não avaliada")
        report.setdefault("confidence", "limitada")
        from .voice_intelligence.quality_inspector import calculate_text_error_rates
        if metrics.get("recognized_text") is not None:
            report["text"] = calculate_text_error_rates(span.text,
                str(metrics.get("recognized_text") or ""))
        else:
            report["text"] = {"available": False,
                "note": "Verificação local de conteúdo indisponível nesta tentativa."}
        attempt_record = {"attempt": len(record["attempts"]) + 1,
            "parameters": _json_safe(parameters),
            "runtime": _json_safe(info.get("runtime", {})),
            "generation_seconds": info.get("generation_seconds"),
            "audio": {k: info[k] for k in ("sample_rate", "channels",
                "sample_width_bytes", "frames", "duration_seconds", "sha256")},
            "diagnosis": report, "adjustment": adjustment}
        old_diagnosis = record["attempts"][record["best_attempt"] - 1].get("diagnosis", {})
        old_wer = old_diagnosis.get("text", {}).get("word_error_rate")
        new_wer = report.get("text", {}).get("word_error_rate")
        new_diagnosis = dict(report)
        new_diagnosis["text"] = report.get("text", {})
        content_improved = (new_wer is not None and
            (old_wer is None or float(new_wer) < float(old_wer)))
        content_equal = (new_wer is not None and old_wer is not None and
            float(new_wer) == float(old_wer))
        rhythm_improved = (content_equal and
            _rhythm_error(new_diagnosis) is not None and
            (_rhythm_error(old_diagnosis) is None or
             _rhythm_error(new_diagnosis) < _rhythm_error(old_diagnosis)))
        if content_improved or rhythm_improved:
            with wave.open(str(self.candidate), "rb") as wav:
                params, pcm = wav.getparams(), wav.readframes(wav.getnframes())
            old_params, old_pcm = self._segment_pcm[pcm_position][1:]
            if (params.nchannels, params.sampwidth, params.framerate, params.comptype) != (
                    old_params.nchannels, old_params.sampwidth,
                    old_params.framerate, old_params.comptype):
                raise ValueError("A nova tentativa mudou o formato WAV do segmento.")
            old_frames = len(old_pcm) // (old_params.nchannels * old_params.sampwidth)
            new_frames = len(pcm) // (params.nchannels * params.sampwidth)
            total_frames = self._assembled_frames - old_frames + new_frames
            if total_frames / params.framerate > MAX_AUDIO_SECONDS:
                raise ValueError("A nova tentativa excederia o limite de 10 minutos do ensaio.")
            self._segment_pcm[pcm_position] = (span, params, pcm)
            self._assembled_frames = total_frames
            record["best_attempt"] = attempt_record["attempt"]
            attempt_record["selected_as_best"] = True
        else:
            attempt_record["selected_as_best"] = False
        record["attempts"].append(attempt_record)
        record["next_adjustment"] = None
        self._metadata["status"] = "running"
        self._save()
        self._remove_attempt()
        self._assemble_preview()
        self._metadata["status"] = "awaiting_manual_approval"
        self._save()
        return {"session_id": self.session_id, "preview_path": str(self.candidate),
                "segment": record, "reference_unchanged": (
                    _sha256_file(self.reference) == self.reference_sha256)}

    def accept(self, destination: str | Path) -> dict:
        """Copy the approved preview to a new, user-selected output path."""
        if self._closed or not self.candidate.is_file():
            raise RuntimeError("Não há tentativa disponível para aprovação.")
        target = Path(destination).expanduser().resolve()
        if target == self.reference or target.exists():
            raise ValueError("Escolha um destino novo; o original nunca é sobrescrito.")
        if target == self.folder or self.folder in target.parents:
            raise ValueError("O WAV final deve ser salvo fora da pasta temporária do ensaio.")
        if _sha256_file(self.reference) != self.reference_sha256:
            raise RuntimeError("A gravação original mudou; exportação cancelada.")
        validate_candidate_wav(self.candidate)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.pending")
        try:
            with self.candidate.open("rb") as source, temporary.open("xb") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            validate_candidate_wav(temporary)
            # On Windows os.rename is same-volume atomic and refuses an
            # existing destination. POSIX uses a no-clobber hard link.
            if os.name == "nt":
                os.rename(temporary, target)
            else:
                os.link(temporary, target)
                temporary.unlink()
            validate_candidate_wav(target)
        finally:
            temporary.unlink(missing_ok=True)
        self._metadata["status"] = "accepted"
        self._metadata["accepted_output_sha256"] = _sha256_file(target)
        self._save()
        self.cleanup(keep_report=True)
        return {"path": str(target), "sha256": self._metadata["accepted_output_sha256"]}

    def cleanup(self, *, keep_report: bool = True) -> None:
        if self._closed:
            return
        self._remove_attempt()
        # Release PCM buffers before deleting the session directory.
        self._segment_pcm.clear()
        self._assembled_frames = 0
        try:
            unchanged = _sha256_file(self.reference) == self.reference_sha256
        except OSError:
            unchanged = None
        self._metadata["reference_unchanged_at_cleanup"] = unchanged
        if self._metadata.get("status") not in {"accepted", "cancelled", "failed",
                                                "discarded", "interrupted_recovered"}:
            self._metadata["status"] = "discarded"
        self.lock_path.unlink(missing_ok=True)
        if keep_report:
            # Session data is small local JSON. Audio attempts are always removed.
            self._save()
        else:
            self.manifest_path.unlink(missing_ok=True)
            self.folder.rmdir()
        self._closed = True


class RehearsalCancelled(Exception):
    """Raised at cooperative checkpoints when the user cancels the rehearsal."""


def _next_adjustment(current: Mapping, supported: set[str], engine: str,
                     wer: float, best_wer: float, no_improvement: int,
                     diagnosis: Mapping | None = None) -> dict | None:
    """Conservative single-control retry; no acoustic score is fabricated."""
    if "sampling_profile" not in supported or engine != "qwen3-tts-local":
        return None
    old = str(current.get("sampling_profile", "steady"))
    text_issue = wer > 0.0
    rhythm_error = _rhythm_error(diagnosis or {})
    rhythm_issue = rhythm_error is not None and rhythm_error >= 0.12
    if old == "steady" and (text_issue or rhythm_issue) and no_improvement < 2:
        reason = ("WER local indicou divergência textual" if text_issue else
                  "comparação alinhada indicou diferença de ritmo/pausas")
        return {"name": "sampling_profile", "old": old, "new": "natural",
                "reason": reason + "; testar o preset de amostragem disponível.",
                "evidence": ("WER local e/ou métricas acústicas alinhadas; não mede naturalidade"),
                "rhythm_error": rhythm_error}
    if wer >= best_wer and no_improvement >= 2:
        return None
    return None


def _rhythm_error(diagnosis: Mapping) -> float | None:
    rhythm = diagnosis.get("rhythm_comparison") or {}
    if rhythm.get("status") != "aligned_word_sequence":
        return None
    errors = []
    wpm = rhythm.get("wpm_difference_percent")
    if isinstance(wpm, (int, float)) and math.isfinite(float(wpm)):
        errors.append(abs(float(wpm)) / 100.0)
    pause = rhythm.get("pause_position_mae_seconds")
    if isinstance(pause, (int, float)) and math.isfinite(float(pause)):
        errors.append(float(pause) / 0.5)
    return max(errors) if errors else None


def has_actionable_mismatch(diagnosis: Mapping) -> bool:
    text = diagnosis.get("text") or {}
    wer = text.get("word_error_rate")
    text_issue = (text.get("available") is not False and
        isinstance(wer, (int, float)) and math.isfinite(float(wer)) and float(wer) > 0)
    rhythm = _rhythm_error(diagnosis)
    return bool(text_issue or (rhythm is not None and rhythm >= 0.12))


def _json_safe(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()
                if not str(key).casefold().endswith(("path", "audio", "pcm", "bytes"))}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)[:200]

