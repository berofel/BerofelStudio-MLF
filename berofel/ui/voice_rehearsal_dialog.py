"""Qt dialog for local, explicit-approval narration rehearsals."""
from __future__ import annotations

from array import array
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import time
import threading
import wave

from PySide6.QtCore import QThread, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
    QLineEdit, QTextEdit, QPushButton, QFileDialog, QCheckBox, QSpinBox,
    QTableWidget, QTableWidgetItem, QMessageBox, QHeaderView, QGroupBox,
    QComboBox, QPlainTextEdit)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _transcribe_pcm_pipe(path: Path, model, *, vad=None, start=0.0,
                         duration=None, cancel_event=None) -> tuple[dict, bytes]:
    """Decode straight to memory for Parakeet; never create a second WAV copy."""
    import numpy as np
    if cancel_event is not None and cancel_event.is_set():
        from berofel.services.voice_rehearsal import RehearsalCancelled
        raise RehearsalCancelled("Avaliação cancelada.")
    from berofel.services.ffmpeg import ffmpeg_path
    from berofel.services.parakeet_asr import transcribe_samples, SAMPLE_RATE

    command = [ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin"]
    if float(start) > 0:
        command += ["-ss", str(float(start))]
    command += ["-i", str(path)]
    if duration is not None:
        command += ["-t", str(float(duration))]
    command += ["-map", "0:a:0", "-vn", "-ac", "1", "-ar",
        str(SAMPLE_RATE), "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.monotonic() + 300
    while True:
        if cancel_event is not None and cancel_event.is_set():
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            from berofel.services.voice_rehearsal import RehearsalCancelled
            raise RehearsalCancelled("Avaliação cancelada.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            process.kill()
            process.communicate()
            raise TimeoutError("Decodificação para Parakeet excedeu cinco minutos.")
        try:
            stdout, stderr = process.communicate(timeout=min(.2, remaining))
            completed = subprocess.CompletedProcess(command, process.returncode,
                stdout=stdout, stderr=stderr)
            break
        except subprocess.TimeoutExpired:
            continue
    if completed.returncode or not completed.stdout:
        raise RuntimeError("FFmpeg não conseguiu decodificar a referência para o Parakeet local.")
    if len(completed.stdout) % 4:
        raise RuntimeError("FFmpeg retornou uma amostra PCM incompleta.")
    samples = np.frombuffer(completed.stdout, dtype="<f4")
    if not samples.size or not bool(np.isfinite(samples).all()):
        raise RuntimeError("PCM de avaliação vazio ou não finito.")
    duration = len(samples) / SAMPLE_RATE
    if duration > 600:
        raise RuntimeError("A avaliação local está limitada a 10 minutos por trecho.")
    speech_spans = None if vad is not None else [{"start": 0.0, "end": duration}]
    result = transcribe_samples(samples, duration, model=model, vad=vad,
        speech_spans=speech_spans, threads=4)
    segments = result.get("segments") or []
    result["text"] = str(result.get("text") or " ".join(
        str(segment.get("text") or "") for segment in segments)).strip()
    result["duration"] = duration
    if cancel_event is not None and cancel_event.is_set():
        from berofel.services.voice_rehearsal import RehearsalCancelled
        raise RehearsalCancelled("Avaliação cancelada.")
    return result, bytes(completed.stdout)


def _normalized_word_list(text: str) -> list[str]:
    from berofel.services.voice_intelligence.quality_inspector import _normalized_words
    return _normalized_words(text)


def _timing_summary(words):
    intervals = []
    for item in words or ():
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(start) and math.isfinite(end) and 0 <= start < end:
            intervals.append((start, end))
    intervals.sort()
    if not intervals:
        return {"wpm_active": None, "pauses_seconds": [], "active_seconds": None}
    pauses = [max(0.0, right[0] - left[1])
              for left, right in zip(intervals, intervals[1:])]
    active = sum(end - start for start, end in intervals)
    duration = max(end for _, end in intervals) - min(start for start, _ in intervals)
    return {"wpm_active": 60.0 * len(intervals) / active if active > 0 else None,
            "pauses_seconds": pauses, "active_seconds": active,
            "speech_span_seconds": duration}


class _ReferenceWorker(QThread):
    done = Signal(object, object)

    def __init__(self, path: str):
        super().__init__()
        self.path = path
        self.cancel_event = threading.Event()

    def run(self):
        try:
            from berofel.services.audio_reference import inspect_voice_reference
            report = inspect_voice_reference(self.path, cancel_event=self.cancel_event)
            self.done.emit(report, None)
        except Exception as exc:
            self.done.emit(None, str(exc))


class _RehearsalWorker(QThread):
    progress = Signal(str)
    complete = Signal(object, object, object)

    def __init__(self, *, build=None, session=None, retry_index=None,
                 supported=None, cancel_event=None):
        super().__init__()
        self.build = build
        self.session = session
        self.retry_index = retry_index
        self.supported = set(supported or ())
        self.cancel_event = cancel_event or threading.Event()

    def run(self):
        try:
            if self.build is not None:
                session, result = self.build(self.cancel_event, self.progress.emit)
            else:
                session = self.session
                result = session.retry_segment(self.retry_index,
                    supported_parameters=self.supported)
            self.complete.emit(session, result, None)
        except Exception as exc:
            self.complete.emit(self.session, None, str(exc))


class VoiceRehearsalDialog(QDialog):
    """Bounded local Qwen ICL rehearsal; playback and export are user actions."""

    def __init__(self, parent=None, *, default_reference="", default_transcript="",
                 consent=False, profile_label="", sampling_profile="steady"):
        super().__init__(parent)
        self.setWindowTitle("Ensaio contra referência · locução local")
        self.resize(760, 680)
        from berofel.services.voice_rehearsal import recover_interrupted_sessions
        self.recovery = recover_interrupted_sessions()
        self._reference_report = None
        self._session = None
        self._result = None
        self._worker = None
        self._reference_worker = None
        self._active_process_control = None
        self._close_after_worker = False
        self._cancel_event = threading.Event()
        self._approved = False
        self._base_sampling = sampling_profile if sampling_profile in {"steady", "natural"} else "steady"
        self._player = QMediaPlayer(self)
        self._audio_output = QAudioOutput(self)
        self._player.setAudioOutput(self._audio_output)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Ensaio local contra uma gravação autorizada"))
        layout.addWidget(QLabel(
            "O Original Qwen3-TTS Base usa ICL com áudio + transcrição revisada. "
            "O ensaio não treina pesos; cada tentativa anterior é removida antes da próxima."))
        self.profile_label = QLabel("Perfil selecionado: " + (profile_label or "amostra informada abaixo"))
        layout.addWidget(self.profile_label)
        layout.addWidget(QLabel("Motor do ensaio"))
        self.backend = QComboBox()
        self.backend.addItem("Original Qwen3-TTS Base · ICL áudio + transcrição", "qwen3-tts-local")
        self.backend.setEnabled(False)
        layout.addWidget(self.backend)
        layout.addWidget(QLabel("Áudio de referência (leitura somente)"))
        ref_row = QHBoxLayout()
        self.reference = QLineEdit(str(default_reference or ""))
        self.reference.setReadOnly(True)
        self.choose_reference = QPushButton("Escolher áudio…")
        self.choose_reference.clicked.connect(self._choose_reference)
        ref_row.addWidget(self.reference, 1)
        ref_row.addWidget(self.choose_reference)
        layout.addLayout(ref_row)
        layout.addWidget(QLabel("Transcrição literal revisada da janela de referência e fala-alvo"))
        self.transcript = QTextEdit()
        self.transcript.setPlainText(str(default_transcript or ""))
        self.transcript.setMinimumHeight(100)
        layout.addWidget(self.transcript)
        self.reviewed = QCheckBox("Conferi que a transcrição corresponde exatamente à fala gravada.")
        layout.addWidget(self.reviewed)
        consent_box = QCheckBox("Confirmo autorização expressa para usar esta gravação localmente.")
        consent_box.setChecked(bool(consent))
        self.consent = consent_box
        layout.addWidget(self.consent)
        opts = QHBoxLayout()
        opts.addWidget(QLabel("Máximo de tentativas por trecho"))
        self.max_attempts = QSpinBox()
        self.max_attempts.setRange(1, 8)
        self.max_attempts.setValue(5)
        opts.addWidget(self.max_attempts)
        opts.addStretch(1)
        layout.addLayout(opts)
        self.analyze = QPushButton("Analisar referência")
        self.analyze.clicked.connect(self._analyze_reference)
        layout.addWidget(self.analyze)
        self.analysis = QLabel("A análise ainda não foi executada.")
        self.analysis.setWordWrap(True)
        layout.addWidget(self.analysis)
        self.status = QLabel("Pronto para análise. Nenhum áudio será reproduzido automaticamente.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Trecho", "Esperado", "Reconhecido", "Ritmo / pausas", "Confiança / prosódia"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        layout.addWidget(self.table, 1)
        self.diagnosis = QPlainTextEdit()
        self.diagnosis.setReadOnly(True)
        self.diagnosis.setMaximumHeight(105)
        layout.addWidget(self.diagnosis)
        actions = QHBoxLayout()
        self.start_button = QPushButton("Iniciar ensaio")
        self.start_button.clicked.connect(self._start)
        self.cancel_button = QPushButton("Cancelar ensaio")
        self.cancel_button.clicked.connect(self._cancel)
        self.listen_button = QPushButton("Ouvir tentativa atual")
        self.listen_button.setEnabled(False)
        self.listen_button.clicked.connect(self._listen)
        self.retry_button = QPushButton("Tentar novamente (trecho selecionado)")
        self.retry_button.setEnabled(False)
        self.retry_button.clicked.connect(self._retry)
        self.accept_button = QPushButton("Aceitar e salvar como novo WAV…")
        self.accept_button.setEnabled(False)
        self.accept_button.clicked.connect(self._accept)
        for button in (self.start_button, self.cancel_button, self.listen_button,
                       self.retry_button, self.accept_button):
            actions.addWidget(button)
        layout.addLayout(actions)
        self.transcript.textChanged.connect(self._invalidate_review)
        self.reference.textChanged.connect(lambda *_: self._invalidate_analysis())
        self.reviewed.toggled.connect(lambda *_: self._update_start_enabled())
        self.consent.toggled.connect(lambda *_: self._update_start_enabled())
        self.table.itemSelectionChanged.connect(self._update_retry_button)
        self._close_after_reference = False

    def _invalidate_review(self):
        self.reviewed.setChecked(False)
        self._invalidate_analysis()

    def _invalidate_analysis(self):
        self._reference_report = None
        self.start_button.setEnabled(False)
        self.listen_button.setEnabled(False)
        self.retry_button.setEnabled(False)
        self.accept_button.setEnabled(False)

    def _choose_reference(self):
        path, _ = QFileDialog.getOpenFileName(self, "Áudio original autorizado", "",
            "Áudio (*.wav *.mp3 *.flac *.ogg *.m4a)")
        if path:
            self.reference.setText(str(Path(path).resolve()))
            self.consent.setChecked(False)

    def _analyze_reference(self):
        path = Path(self.reference.text().strip()).expanduser()
        if not path.is_file():
            QMessageBox.warning(self, "Referência", "Escolha uma gravação local válida.")
            return
        if not self.transcript.toPlainText().strip():
            QMessageBox.warning(self, "Transcrição", "Informe e revise a transcrição literal.")
            return
        self.analyze.setEnabled(False)
        self.status.setText("Analisando a gravação local; isso não altera o arquivo original…")
        self._reference_worker = _ReferenceWorker(str(path))
        self._reference_worker.done.connect(self._reference_analyzed)
        self._reference_worker.finished.connect(self._finish_close_if_pending)
        self._reference_worker.start()

    def _reference_analyzed(self, report, error):
        self.analyze.setEnabled(True)
        if error or not isinstance(report, dict):
            self._reference_report = None
            self.analysis.setText("Análise indisponível: " + str(error or "relatório vazio"))
            self.status.setText("Não foi possível validar a referência. Revise o arquivo e tente novamente.")
            if self._close_after_reference:
                self._close_after_reference = False
                self.close()
            return
        self._reference_report = report
        seconds = float(report.get("source_duration") or report.get("duration") or 0)
        start = float(report.get("selected_start") or 0)
        window = float(report.get("duration") or 0)
        if seconds < 10:
            self._reference_report = None
            self.analysis.setText(f"Referência tem {seconds:.2f}s; o ensaio pede ao menos 10s de gravação.")
            if self._close_after_reference:
                self._close_after_reference = False
                self.close()
            return
        warnings = "; ".join(str(item) for item in report.get("warnings", [])) or "sem alertas acústicos registrados"
        self.analysis.setText(
            f"Duração original: {seconds:.2f}s · janela selecionada pelo analisador: "
            f"{start:.2f}–{start + window:.2f}s · qualidade de referência "
            f"{report.get('reference_quality_confidence', 'indisponível')} · {warnings}. "
            "A transcrição precisa corresponder à janela indicada para ICL.")
        self.status.setText("Confira a transcrição e marque a confirmação para liberar o ensaio.")
        self._update_start_enabled()
        if self._close_after_reference:
            self._close_after_reference = False
            self.close()

    def _update_start_enabled(self):
        self.start_button.setEnabled(bool(self._reference_report and
            self.reviewed.isChecked() and self.consent.isChecked() and
            self.transcript.toPlainText().strip()))

    def _start(self):
        if not (self._reference_report and self.reviewed.isChecked() and self.consent.isChecked()):
            QMessageBox.warning(self, "Ensaio", "Analise a referência e confirme autorização e transcrição.")
            return
        if not self.transcript.toPlainText().strip():
            return
        from berofel.services import qwen3_tts_local
        if not qwen3_tts_local.is_ready():
            QMessageBox.warning(self, "Qwen Base", "O Qwen3-TTS Base local não está pronto neste ambiente.")
            return
        self._cancel_event.clear()
        self._set_busy(True)
        self._worker = _RehearsalWorker(build=self._build_session)
        self._worker.progress.connect(self.status.setText)
        self._worker.complete.connect(self._completed)
        self._worker.finished.connect(self._finish_close_if_pending)
        self._worker.start()

    def _build_session(self, cancel_event, progress):
        from berofel.services.ai_cache import digest
        from berofel.services.narration_service import NarrationRequest, generate_narration
        from berofel.services.qwen3_tts_local import model_path, _model_fingerprint
        from berofel.services.process_control import ProcessControl
        from berofel.services.voice_rehearsal import VoiceRehearsal

        reference = Path(self.reference.text().strip()).expanduser().resolve()
        text = self.transcript.toPlainText().strip()
        sampling = self._base_sampling
        base = NarrationRequest(text=text, voice=str(reference), language="portuguese",
            consent=True, engine="qwen3-tts-local", reference_text=text,
            reference_text_reviewed=True, interpretation_mode="off", style="neutral",
            emotion="neutral", emotion_intensity=0, adaptive_mastering=False,
            auto_studio_enabled=False, auto_correct_errors=False,
            sampling_profile=sampling)
        qwen_python = qwen3_tts_local.python_path().resolve()
        runtime = digest({"engine": "qwen3-tts-local", "model": _model_fingerprint(model_path()),
            "python_path": str(qwen_python),
            "python_size": qwen_python.stat().st_size,
            "python_mtime_ns": qwen_python.stat().st_mtime_ns})
        process_control = ProcessControl()
        self._active_process_control = process_control

        def sync_cancel():
            if cancel_event.is_set() and not process_control.cancelled:
                process_control.cancel()
            return process_control.cancelled

        def generate(span, parameters, output):
            request = replace(base, text=span.text,
                sampling_profile=str(parameters.get("sampling_profile", sampling)))
            result = generate_narration(request, stage=progress,
                control=process_control, ephemeral_output_path=str(output))
            if (result.get("conditioning_verified") is not True or
                    result.get("conditioning_mode") != "audio+transcript" or
                    result.get("icl_mode") is not True):
                raise RuntimeError("Qwen não confirmou condicionamento ICL de áudio + transcrição; tentativa descartada.")
            return {key: result.get(key) for key in (
                "engine", "conditioning_mode", "conditioning_verified", "icl_mode",
                "x_vector_only_mode", "reference_audio_code_count", "generation_seconds",
                "model_load_seconds", "worker_model_load_seconds", "sampling_profile",
                "source_text", "spoken_text", "pronunciation_terms_applied")} | {
                    "seed": None, "seed_supported": False}

        asr = {"model": None, "vad": None, "error": "Parakeet ainda não carregado",
               "attempted": False}
        reference_result = None
        reference_pcm = None
        reference_diagnostics = {"status": "not_assessed",
            "note": "Parakeet não foi carregado; avaliação de conteúdo e timing de referência indisponível."}
        try:
            from berofel.services.parakeet_asr import load_model, load_vad
            asr["model"] = load_model(threads=4)
            try:
                asr["vad"] = load_vad(threads=1)
            except Exception:
                asr["vad"] = None
            asr["attempted"] = True
            asr["error"] = ""
            from berofel.services.voice_intelligence.quality_inspector import calculate_text_error_rates
            window_start = float(self._reference_report.get("selected_start") or 0.0)
            window_duration = float(self._reference_report.get("duration") or 0.0)
            reference_result, reference_pcm = _transcribe_pcm_pipe(
                reference, asr["model"], vad=asr["vad"], start=window_start,
                duration=window_duration, cancel_event=cancel_event)
            reference_rates = calculate_text_error_rates(text, reference_result.get("text", ""))
            ref_expected = _normalized_word_list(text)
            ref_recognized = _normalized_word_list(reference_result.get("text", ""))
            valid_words = reference_result.get("words") or []
            timestamp_tokens = []
            for word in valid_words:
                normalized = _normalized_word_list(word.get("text", ""))
                if len(normalized) != 1:
                    timestamp_tokens = []
                    break
                timestamp_tokens.extend(normalized)
            reference_diagnostics = {
                "status": "aligned" if ref_expected == ref_recognized == timestamp_tokens else "review",
                "word_error_rate": float(reference_rates["word_error_rate"]),
                "expected_words": int(reference_rates["expected_word_count"]),
                "recognized_words": int(reference_rates["recognized_word_count"]),
                "timestamped_words": len(valid_words),
                "timestamp_kind": reference_result.get("timestamp_kind"),
                "selected_window_start_seconds": window_start,
                "selected_window_duration_seconds": window_duration,
                "alignment_available": bool(ref_expected == ref_recognized == timestamp_tokens),
                "note": "A transcrição do ASR é uma medida diagnóstica; a confirmação literal do usuário permanece obrigatória.",
            }
        except Exception as exc:
            asr["error"] = str(exc)
            asr["attempted"] = True
            reference_diagnostics = {"status": "unavailable",
                "note": "Parakeet local indisponível: " + str(exc)[:240]}

        spans = __import__("berofel.services.voice_rehearsal", fromlist=["split_transcript"]).split_transcript(text)
        reference_timing_by_segment = {}
        reference_pauses = {}
        if reference_result and reference_diagnostics.get("alignment_available"):
            cursor = 0
            source_words = reference_result.get("words") or []
            timing_is_valid = True
            for span in spans:
                count = len(_normalized_word_list(span.text))
                reference_timing_by_segment[span.index] = source_words[cursor:cursor + count]
                chunk = reference_timing_by_segment[span.index]
                if len(chunk) != count:
                    timing_is_valid = False
                for word in chunk:
                    try:
                        word_start, word_end = float(word["start"]), float(word["end"])
                    except (KeyError, TypeError, ValueError):
                        timing_is_valid = False
                        continue
                    if (not math.isfinite(word_start) or not math.isfinite(word_end) or
                            word_start < 0 or word_end <= word_start):
                        timing_is_valid = False
                cursor += count
            if timing_is_valid:
                for span, following in zip(spans, spans[1:]):
                    left_words = reference_timing_by_segment.get(span.index) or []
                    right_words = reference_timing_by_segment.get(following.index) or []
                    if left_words and right_words:
                        gap = float(right_words[0]["start"]) - float(left_words[-1]["end"])
                        if math.isfinite(gap) and gap >= 0:
                            reference_pauses[span.index] = gap

        def evaluate(path, expected, info):
            from berofel.services.voice_intelligence.quality_inspector import (
                calculate_speech_rate, calculate_text_error_rates,
            )
            try:
                if not asr["attempted"]:
                    asr["attempted"] = True
                    from berofel.services.parakeet_asr import load_model, load_vad
                    asr["model"] = load_model(threads=4)
                    try: asr["vad"] = load_vad(threads=1)
                    except Exception: asr["vad"] = None
                    asr["error"] = ""
                if asr["model"] is None:
                    raise RuntimeError(asr["error"] or "Parakeet indisponível")
                result, output_pcm = _transcribe_pcm_pipe(Path(path), asr["model"],
                    vad=asr["vad"], cancel_event=cancel_event)
                recognized = str(result.get("text") or "")
                words = result.get("words") or []
                rate = calculate_speech_rate(words, info["duration_seconds"])
                text_metrics = calculate_text_error_rates(expected, recognized)
                notes = []
                if text_metrics["word_error_rate"] == 0:
                    notes.append("texto reconhecido sem divergência textual pelo Parakeet")
                else:
                    notes.append(f"WER diagnóstico {text_metrics['word_error_rate']:.3f}")
                rhythm = None
                pitch = {"status": "not_assessed"}
                energy = {"status": "not_assessed"}
                ref_words = reference_timing_by_segment.get(int(info.get("segment_index", -1)))
                generated_tokens = _normalized_word_list(recognized)
                expected_tokens = _normalized_word_list(expected)
                output_timestamp_tokens = []
                for word in words:
                    normalized = _normalized_word_list(word.get("text", ""))
                    if len(normalized) != 1:
                        output_timestamp_tokens = []
                        break
                    output_timestamp_tokens.extend(normalized)
                if (ref_words and expected_tokens == generated_tokens == output_timestamp_tokens
                        and len(ref_words) == len(words)):
                    source_summary = _timing_summary(ref_words)
                    output_summary = _timing_summary(words)
                    source_gaps = source_summary["pauses_seconds"]
                    output_gaps = output_summary["pauses_seconds"]
                    gap_mae = (sum(abs(a - b) for a, b in zip(source_gaps, output_gaps)) /
                               max(1, min(len(source_gaps), len(output_gaps)))
                               if source_gaps and output_gaps else None)
                    source_wpm = source_summary.get("wpm_active")
                    output_wpm = output_summary.get("wpm_active")
                    rhythm = {"status": "aligned_word_sequence",
                        "reference_wpm_active": source_wpm,
                        "generated_wpm_active": output_wpm,
                        "wpm_difference_percent": (
                            100.0 * (output_wpm - source_wpm) / source_wpm
                            if source_wpm and output_wpm is not None else None),
                        "reference_pause_median_seconds": (
                            sorted(source_gaps)[len(source_gaps)//2] if source_gaps else None),
                        "generated_pause_median_seconds": (
                            sorted(output_gaps)[len(output_gaps)//2] if output_gaps else None),
                        "pause_position_mae_seconds": gap_mae,
                        "method": "Parakeet timestamp word alignment; diagnostic, not naturalness score"}
                    try:
                        import numpy as np
                        generated_values = np.frombuffer(output_pcm, dtype="<f4")
                        reference_values = np.frombuffer(reference_pcm, dtype="<f4")
                        ref_left = max(0, int(float(ref_words[0]["start"]) * 16000))
                        ref_right = min(len(reference_values),
                            int(float(ref_words[-1]["end"]) * 16000))
                        reference_values = reference_values[ref_left:ref_right]
                        if generated_values.size and reference_values.size:
                            generated_rms = float(np.sqrt(np.mean(generated_values ** 2)))
                            reference_rms = float(np.sqrt(np.mean(reference_values ** 2)))
                            energy = {"status": "aligned_word_spans",
                                "reference_rms_dbfs": 20 * math.log10(max(reference_rms, 1e-12)),
                                "generated_rms_dbfs": 20 * math.log10(max(generated_rms, 1e-12)),
                                "difference_db": 20 * math.log10(max(generated_rms, 1e-12) /
                                    max(reference_rms, 1e-12)),
                                "note": "RMS comparativo; microfone e masterização podem diferir."}
                        else:
                            energy = {"status": "unavailable", "note": "Janela sem amostras válidas."}
                    except Exception as exc:
                        energy = {"status": "unavailable", "note": str(exc)[:160]}
                    try:
                        from berofel.services.voice_intelligence.acoustic_analyzer import analyze_pitch_yin_f32le
                        ref_pcm = reference_pcm
                        if ref_words:
                            ref_left = max(0, int(float(ref_words[0]["start"]) * 16000))
                            ref_right = min(len(reference_pcm) // 4,
                                int(float(ref_words[-1]["end"]) * 16000))
                            ref_pcm = reference_pcm[ref_left * 4:ref_right * 4]
                        pitch = {"reference_summary": analyze_pitch_yin_f32le(ref_pcm,
                            sample_rate=16000, max_frames=60),
                            "generated_summary": analyze_pitch_yin_f32le(output_pcm,
                            sample_rate=16000, max_frames=60),
                            "status": "summary_only_not_contour_aligned",
                            "note": "F0 summaries are not aligned contour or emotion validation."}
                    except Exception as exc:
                        pitch = {"status": "unavailable", "note": str(exc)[:160]}
                    notes.append("ritmo e posições de pausas comparados por timestamps alinhados")
                else:
                    notes.append("ritmo/pausas de referência não alinhados com confiança")
                if rate.get("wpm_active") is not None:
                    notes.append(f"ritmo articulado estimado {rate['wpm_active']:.1f} palavras/min")
                notes.append("F0 é resumo global; contorno e identidade não validados")
                return {"recognized_text": recognized,
                    "text_metrics": text_metrics,
                    "speech_rate": rate,
                    "rhythm_comparison": rhythm,
                    "energy_comparison": energy,
                    "pitch_summary": pitch,
                    "prosody_status": ("ritmo/pausas comparados; contorno F0 não alinhado"
                        if rhythm else "não avaliada por alinhamento insuficiente"),
                    "identity_status": "não avaliada; encoder de áudio de saída não conectado",
                    "confidence": ("alinhamento lexical exato e timestamps por palavra; ASR não calibrado"
                        if rhythm else "ASR/timestamps não oferecem alinhamento comparável"),
                    "diagnosis": "; ".join(notes)}
            except Exception as exc:
                asr["error"] = str(exc)
                return {"recognized_text": None, "prosody_status": "não avaliada",
                    "identity_status": "não avaliada", "confidence": "indisponível",
                    "diagnosis": "Conteúdo não avaliado pelo Parakeet local: " + str(exc)[:300]}

        # ASR failure is a stated diagnostic limitation, not a synthesis blocker.
        session = VoiceRehearsal(reference, text, engine="qwen3-tts-local",
            runtime_fingerprint=runtime, generate=generate, evaluate=evaluate,
            max_attempts=self.max_attempts.value(),
            cancel=sync_cancel,
            reference_diagnostics=reference_diagnostics,
            reference_pause_after_seconds=reference_pauses,
            on_event=lambda event: progress(
                f"Trecho {event.get('segment', 0) + 1} · tentativa "
                f"{event.get('attempt', 0)}/{event.get('max_attempts', 0)} · {event.get('state')}") )
        result = session.run(initial_parameters={"sampling_profile": sampling},
                             supported_parameters={"sampling_profile"})
        return session, result

    def _completed(self, session, result, error):
        self._set_busy(False)
        if error:
            self.status.setText("Ensaio interrompido: " + str(error))
            self._result = None
            self.listen_button.setEnabled(False)
            self.accept_button.setEnabled(False)
            self.retry_button.setEnabled(False)
            if session is not None and session is not self._session:
                try: session.cleanup()
                except Exception: pass
            if self._cancel_event.is_set():
                if self._session:
                    try: self._session.cleanup()
                    except Exception: pass
                self.reject()
            return
        self._session = session
        self._result = result
        self._show_results()
        self.status.setText("Tentativa montada. Ouvir somente pelo botão; aprovação manual necessária para salvar.")
        self.listen_button.setEnabled(True)
        self.accept_button.setEnabled(True)
        self.retry_button.setEnabled(bool(self._selected_retryable_index() is not None))

    def _show_results(self):
        self.table.setRowCount(0)
        reports = (self._result or {}).get("segments", [])
        if not reports and self._session:
            reports = self._session._metadata.get("segments", [])
        for report in reports:
            row = self.table.rowCount()
            self.table.insertRow(row)
            attempts = report.get("attempts", [])
            latest = attempts[-1].get("diagnosis", {}) if attempts else {}
            expected = str(report.get("text") or "")
            recognized = str(latest.get("recognized_text") or "não avaliado")
            rhythm = latest.get("speech_rate") or {}
            rhythm_text = (f"{rhythm.get('wpm_wall'):.1f} WPM; pausa p50 "
                f"{rhythm.get('inter_word_gap_p50_seconds')}s"
                if rhythm.get("wpm_wall") is not None else "ritmo/pausas indisponíveis")
            adjustment = report.get("next_adjustment") or {}
            confidence_text = str(latest.get("confidence", "confiança limitada"))
            confidence_text += " · " + str(latest.get("prosody_status", "não avaliada"))
            if adjustment.get("reason"):
                confidence_text += " · próxima mudança: " + str(adjustment["reason"])
            values = [str(report.get("index", 0) + 1), expected, recognized,
                      rhythm_text, confidence_text]
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(value))
        self.retry_button.setEnabled(self._selected_retryable_index() is not None)
        if reports:
            self.table.selectRow(0)
            first = reports[0].get("attempts", [{}])[-1].get("diagnosis", {})
            self.diagnosis.setPlainText(str(first.get("diagnosis") or
                "Conteúdo, prosódia e identidade possuem estados separados; não há nota de naturalidade."))

    def _selected_retryable_index(self):
        if not self._session or not self.table.selectionModel().hasSelection():
            return None
        from berofel.services.voice_rehearsal import has_actionable_mismatch
        row = self.table.currentRow()
        try:
            report = self._session._metadata["segments"][row]
            attempts = report.get("attempts", [])
            if len(attempts) >= self._session.max_attempts:
                return None
            latest = attempts[-1]
            params = latest.get("parameters", {})
            diagnosis = latest.get("diagnosis", {})
            if not has_actionable_mismatch(diagnosis):
                return None
            return (int(report["index"]) if params.get("sampling_profile", "steady") == "steady"
                    else None)
        except (IndexError, KeyError, TypeError):
            return None

    def _update_retry_button(self):
        self.retry_button.setEnabled(self._selected_retryable_index() is not None)

    def _retry(self):
        if not self._session:
            return
        index = self._selected_retryable_index()
        if index is None:
            return
        self._player.stop()
        self._player.setSource(QUrl())
        self._cancel_event.clear()
        self._set_busy(True)
        self._worker = _RehearsalWorker(session=self._session, retry_index=index,
            supported={"sampling_profile"}, cancel_event=self._cancel_event)
        self._worker.progress.connect(self.status.setText)
        self._worker.complete.connect(self._completed)
        self._worker.finished.connect(self._finish_close_if_pending)
        self._worker.start()

    def _listen(self):
        if not self._result:
            return
        path = Path(self._result["preview_path"])
        if not path.is_file():
            return
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(str(path)))
        self._player.play()

    def _accept(self):
        if not self._session or not self._result:
            return
        destination, _ = QFileDialog.getSaveFileName(self, "Salvar nova narração aprovada", "",
            "WAV PCM (*.wav)")
        if not destination:
            return
        target = Path(destination)
        if target.suffix.lower() != ".wav":
            target = target.with_suffix(".wav")
        try:
            self._player.stop()
            self._player.setSource(QUrl())
            accepted = self._session.accept(target)
            self._approved = True
            QMessageBox.information(self, "Ensaio aprovado",
                "Nova narração salva em:\n" + accepted["path"] +
                "\n\nO áudio original foi preservado.")
            self._result = None
            self.accept_button.setEnabled(False)
            self.listen_button.setEnabled(False)
            self.status.setText("Narração aprovada e salva como novo arquivo.")
        except Exception as exc:
            QMessageBox.warning(self, "Não foi possível salvar", str(exc))

    def _cancel(self):
        self._cancel_event.set()
        if self._active_process_control is not None:
            try: self._active_process_control.cancel()
            except Exception: pass
        self._player.stop()
        self._player.setSource(QUrl())
        if self._worker and self._worker.isRunning():
            self.status.setText("Cancelando com limpeza local; aguardando a chamada atual terminar…")
            return
        if self._session:
            try: self._session.cleanup()
            except Exception as exc: self.status.setText("Falha na limpeza: " + str(exc))
        self.reject()

    def _finish_close_if_pending(self):
        if self._close_after_reference and not (
                self._reference_worker and self._reference_worker.isRunning()):
            self._close_after_reference = False
            self.close()
        if self._close_after_worker and not (self._worker and self._worker.isRunning()):
            self._close_after_worker = False
            self.close()

    def _set_busy(self, busy):
        self.start_button.setEnabled(not busy and bool(self._reference_report and self.reviewed.isChecked() and self.consent.isChecked()))
        self.analyze.setEnabled(not busy)
        self.choose_reference.setEnabled(not busy)
        self.cancel_button.setEnabled(True)
        if busy:
            self.listen_button.setEnabled(False)
            self.retry_button.setEnabled(False)
            self.accept_button.setEnabled(False)

    def closeEvent(self, event):
        if self._reference_worker and self._reference_worker.isRunning():
            self._reference_worker.cancel_event.set()
            self._close_after_reference = True
            event.ignore()
            return
        if self._worker and self._worker.isRunning():
            self._close_after_worker = True
            self._cancel_event.set()
            event.ignore()
            return
        if not self._approved and self._session:
            try: self._session.cleanup()
            except Exception: pass
        self._player.stop()
        self._player.setSource(QUrl())
        super().closeEvent(event)

