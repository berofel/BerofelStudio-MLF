"""Non-destructive host integration for BVI 3.3 Auto Studio."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import uuid
import wave

import numpy as np

from .bvi32.integration import segments_from_assembly
from .bvi33 import Config, Region, VERSION, Word, content_gate, process


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def _write_pcm16(path: Path, samples: np.ndarray) -> None:
    pcm = np.rint(np.clip(samples, -1.0, 1.0 - 1 / 32768) * 32768)
    with wave.open(str(path), 'wb') as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(24000)
        target.writeframes(pcm.astype('<i2').tobytes())


def _parakeet_wav(path: Path, ffmpeg: str, *, model, vad, control=None):
    """Use the installed Parakeet adapter; keep timestamps relative to the WAV."""
    from ..parakeet_asr import transcribe_file
    with tempfile.TemporaryDirectory(prefix='bvi33-asr-') as temporary:
        normalized = Path(temporary) / 'audio_16k.wav'
        command = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-i', str(path), '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000',
            '-c:a', 'pcm_s16le', str(normalized)]
        if control:
            done = control.run(command, timeout=180, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        else:
            done = subprocess.run(command, timeout=180, capture_output=True,
                text=True, encoding='utf-8', errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if done.returncode or not normalized.is_file() or normalized.stat().st_size <= 44:
            raise RuntimeError('FFmpeg did not prepare audio for Parakeet.')
        if control:
            control.checkpoint()
        result = transcribe_file(normalized, model=model, vad=vad, threads=4,
                                 control=control)
    recognized = ' '.join(str(item.get('text') or '')
                          for item in result.get('segments') or []).strip()
    return recognized, list(result.get('words') or []), result


def process_completed_narration(source, frame_spans, units, output_directory, *,
                                voice_identity_hash: str, engine: str,
                                ffmpeg: str | None, control=None, stage=None,
                                config: Config | None = None,
                                verify_content: bool = False,
                                expected_text: str = '') -> dict:
    """Process one assembled BVI 3.1 WAV; leave it untouched on any failure.

    BVI 3.3 has no ASR inference. Without verified word alignment it remains
    conservative and reports content as unverified. The host can keep BVI 3.2
    as a selectable rollback path.
    """
    started = time.perf_counter()
    source_path = Path(source).resolve()
    if not source_path.is_file():
        raise FileNotFoundError('BVI 3.1 source WAV is missing.')
    with wave.open(str(source_path), 'rb') as wav:
        p = wav.getparams()
        if (p.nchannels, p.sampwidth, p.framerate, p.comptype) != (1, 2, 24000, 'NONE'):
            raise ValueError('BVI 3.3 requires assembled mono PCM16 at 24 kHz.')
        frames = p.nframes
        pcm = wav.readframes(frames)
    if len(pcm) != frames * 2:
        raise ValueError('BVI 3.1 source WAV is truncated.')
    segments = segments_from_assembly(frame_spans, speaker=voice_identity_hash,
                                      units=units)
    if any(item.end > frames for item in segments):
        raise ValueError('BVI 3.1 segment offsets exceed the assembled WAV.')
    actual_config = config or Config(mastering=True)
    # BVI 3.3 replaces BVI 3.2, so do not run both masters.
    if not actual_config.mastering:
        actual_config = Config(denoise_db=actual_config.denoise_db,
            eq=actual_config.eq, compress=actual_config.compress,
            continuity=actual_config.continuity, mastering=True,
            target_lufs=actual_config.target_lufs,
            max_seconds=actual_config.max_seconds)
    source_hash = _sha256(source_path)
    manifest = source_path.with_suffix('.segments.json')
    manifest_hash = _sha256(manifest) if manifest.is_file() else None
    try:
        ffmpeg_hash = _sha256(Path(ffmpeg)) if ffmpeg and Path(ffmpeg).is_file() else None
    except OSError:
        ffmpeg_hash = None
    # Bind calibration/cache to the installed native binary and Qwen assets.
    # Only this digest is written; the private runtime paths stay local.
    try:
        from .. import qwen3_purec_tts
        exe, model, _paths = qwen3_purec_tts._layout()
        model_key = qwen3_purec_tts._model_key(exe, model)
    except (OSError, RuntimeError, ValueError, AttributeError):
        model_key = _hash({'engine': engine, 'model': 'qwen3-tts-0.6b',
                           'runtime_key': 'unavailable'})
    cache_key = _hash({'version': VERSION, 'source_sha256': source_hash,
        'manifest_sha256': manifest_hash, 'segments': [asdict(s) for s in segments],
        'config': asdict(actual_config), 'engine': engine, 'model_key': model_key,
        'voice_hash': voice_identity_hash, 'ffmpeg_sha256': ffmpeg_hash,
        'asr_complete': bool(verify_content), 'expected_text_sha256':
            hashlib.sha256(str(expected_text).encode('utf-8')).hexdigest()
            if verify_content else None})
    output_root = Path(output_directory).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    stem = source_path.stem[:96]
    destination = output_root / f'{stem}_bvi33_{cache_key[:12]}.wav'
    sidecar = destination.with_suffix('.wav.bvi33.json')
    if destination.is_file() and sidecar.is_file():
        try:
            cached = json.loads(sidecar.read_text(encoding='utf-8'))
            if (cached.get('cache_key') == cache_key and
                    cached.get('input_sha256') == source_hash and
                    cached.get('output_sha256') == _sha256(destination)):
                return {'status': cached.get('status'), 'path': str(destination),
                    'source_path': str(source_path), 'sidecar_path': str(sidecar),
                    'cache_hit': True, 'report': cached.get('report', {}),
                    'elapsed_seconds': time.perf_counter() - started}
        except (OSError, ValueError, TypeError):
            pass
        destination = output_root / f'{stem}_bvi33_{cache_key[:12]}_{uuid.uuid4().hex[:6]}.wav'
        sidecar = destination.with_suffix('.wav.bvi33.json')

    if stage:
        stage('BVI 3.3 Auto Studio · análise e tratamento da narração montada')
    temp_root = Path(tempfile.mkdtemp(prefix='.bvi33-job-', dir=output_root))
    temp_wav = temp_root / 'result.wav'
    temp_sidecar = temp_root / 'result.wav.bvi33.json'
    published = False
    try:
        if control:
            control.checkpoint()
        x = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
        words = []
        asr_before = None
        asr_after = None
        asr_model = asr_vad = None
        asr_complete = False
        if verify_content:
            if not ffmpeg or not Path(ffmpeg).is_file():
                raise RuntimeError('FFmpeg is required for the requested Parakeet verification.')
            if stage:
                stage('Parakeet TDT v3 · verificando a narração antes do tratamento')
            from ..parakeet_asr import load_model, load_vad
            asr_model = load_model(threads=4)
            asr_vad = load_vad(threads=1)
            raw_text, raw_words, raw_result = _parakeet_wav(
                source_path, ffmpeg, model=asr_model, vad=asr_vad, control=control)
            if not raw_text or not raw_words:
                raise RuntimeError('Parakeet did not provide text and word timestamps for the input.')
            if not expected_text.strip():
                expected_text = ' '.join(str(unit.get('spoken_text') or '') for unit in units).strip()
            from .text_normalizer import normalize_pt_br
            expected_normalized = normalize_pt_br(expected_text).spoken
            raw_normalized = normalize_pt_br(raw_text).spoken
            raw_gate = content_gate(expected_normalized, raw_normalized, raw_normalized)
            asr_complete = raw_gate.get('status') == 'asr_no_new_divergence'
            with wave.open(str(source_path), 'rb') as wav:
                source_duration = wav.getnframes() / 24000.0
            for word in raw_words:
                try:
                    start = max(0, min(frames, int(round(float(word['start']) * 24000))))
                    end = max(0, min(frames, int(round(float(word['end']) * 24000))))
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if end > start:
                    words.append(Word(start, end, str(word.get('text') or '')))
            expected_word_count = len(re.findall(r'[^\W_]+', expected_normalized,
                                                  flags=re.UNICODE))
            timestamp_coverage = len(words) / max(1, expected_word_count)
            asr_complete = bool(asr_complete and words and
                len(words) == len(raw_words) and timestamp_coverage >= .95)
            asr_before = {'status': raw_gate.get('status'),
                'word_count': len(words), 'model': raw_result.get('model'),
                'timestamp_kind': raw_result.get('timestamp_kind'),
                'timestamp_coverage': timestamp_coverage,
                'duration_seconds': source_duration}
        def cancelled():
            if control:
                control.checkpoint()
            return False
        result = process(x, segments, [], words=words, backend=engine, model_key=model_key,
            config=actual_config, ffmpeg=ffmpeg, cancel=cancelled,
            asr_complete=asr_complete)
        report = result.report
        if report.get('status') == 'review':
            return {'status': 'review', 'reason': report.get('reason', 'quality_review'),
                'path': None, 'source_path': str(source_path), 'report': report,
                'cache_hit': False, 'elapsed_seconds': time.perf_counter() - started}
        if report.get('status') == 'unchanged':
            return {'status': 'unchanged', 'reason': 'no_safe_change_warranted',
                'path': None, 'source_path': str(source_path), 'report': report,
                'cache_hit': False, 'elapsed_seconds': time.perf_counter() - started}
        if control:
            control.checkpoint()
        _write_pcm16(temp_wav, result.audio)
        with wave.open(str(temp_wav), 'rb') as output:
            q = output.getparams()
            if (q.nchannels, q.sampwidth, q.framerate, q.nframes) != (1, 2, 24000, frames):
                raise RuntimeError('BVI 3.3 output changed WAV format or sample count.')
        if verify_content:
            if stage:
                stage('Parakeet TDT v3 · conferindo conteúdo após o tratamento')
            final_text, _final_words, final_result = _parakeet_wav(
                temp_wav, ffmpeg, model=asr_model, vad=asr_vad, control=control)
            from .text_normalizer import normalize_pt_br
            final_normalized = normalize_pt_br(final_text).spoken if final_text else ''
            gate = content_gate(expected_normalized, raw_normalized, final_normalized)
            asr_after = {'status': gate.get('status'),
                'raw_wer': gate.get('raw_wer'), 'final_wer': gate.get('final_wer'),
                'word_count': len(_final_words), 'model': final_result.get('model'),
                'timestamp_kind': final_result.get('timestamp_kind')}
            report['content_gate'] = gate
            report['content_verified'] = False
            if gate.get('status') == 'reject_candidate':
                temp_wav.unlink(missing_ok=True)
                return {'status': 'review', 'reason': 'parakeet_detected_new_divergence',
                    'path': None, 'source_path': str(source_path), 'report': report,
                    'parakeet_before': asr_before, 'parakeet_after': asr_after,
                    'cache_hit': False, 'elapsed_seconds': time.perf_counter() - started}
            if gate.get('status') == 'asr_no_new_divergence':
                report['content_verified'] = True
            else:
                temp_wav.unlink(missing_ok=True)
                return {'status': 'review', 'reason': 'parakeet_content_review',
                    'path': None, 'source_path': str(source_path), 'report': report,
                    'parakeet_before': asr_before, 'parakeet_after': asr_after,
                    'cache_hit': False, 'elapsed_seconds': time.perf_counter() - started}
        output_hash = _sha256(temp_wav)
        host_report = {'schema_version': 1, 'version': VERSION,
            'status': report.get('status'), 'cache_key': cache_key,
            'input_sha256': source_hash, 'output_sha256': output_hash,
            'input_manifest_sha256': manifest_hash, 'engine': engine,
            'model_key': model_key, 'ffmpeg_sha256': ffmpeg_hash,
            'frame_mapping': 'identity_samples', 'content_verified': bool(report.get('content_verified')),
            'identity_verified': False, 'segments': [
                {'start': s.start, 'end': s.end, 'real_start': s.real_start,
                 'real_end': s.real_end, 'speaker_id_hash': s.speaker,
                 'style': s.style, 'conditioning_hash': s.conditioning}
                for s in segments], 'parakeet_before': asr_before,
            'parakeet_after': asr_after, 'report': report}
        temp_sidecar.write_text(json.dumps(host_report, ensure_ascii=False,
            sort_keys=True, indent=2, allow_nan=False), encoding='utf-8')
        if _sha256(temp_wav) != output_hash:
            raise RuntimeError('BVI 3.3 output changed before publication.')
        os.replace(temp_wav, destination)
        published = True
        os.replace(temp_sidecar, sidecar)
        if control:
            control.checkpoint()
        if stage:
            stage('BVI 3.3 Auto Studio · concluído; BVI 3.1 preservado')
        return {'status': report.get('status'), 'path': str(destination),
            'source_path': str(source_path), 'sidecar_path': str(sidecar),
            'parakeet_before': asr_before, 'parakeet_after': asr_after,
            'cache_hit': False, 'report': report,
            'elapsed_seconds': time.perf_counter() - started}
    except BaseException:
        if published:
            destination.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        raise
    finally:
        import shutil
        shutil.rmtree(temp_root, ignore_errors=True)
