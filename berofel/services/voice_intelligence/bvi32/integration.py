"""Non-destructive BVI 3.2 host integration for a completed BVI 3.1 WAV."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import uuid
import wave

from . import Config, Segment, VERSION, process_wav


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _canonical_hash(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def _read_manifest(path: str | Path | None) -> dict | None:
    if not path:
        return None
    source = Path(path)
    if not source.is_file():
        return None
    try:
        value = json.loads(source.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def segments_from_assembly(frame_spans: list[dict], *, speaker: str,
                           units: list[dict]) -> list[Segment]:
    """Map BVI 3.1's measured assembler spans to BVI 3.2 sample spans.

    No target energy or quiet region is inferred here. Missing real sample
    bounds stay unknown, preventing synthetic padding from becoming a noise
    reference.
    """
    result: list[Segment] = []
    if len(frame_spans) != len(units):
        raise ValueError('BVI 3.1 units and assembled frame spans differ.')
    for span, unit in zip(frame_spans, units):
        start = int(span['start_frame'])
        end = int(span['end_frame'])
        real_start = span.get('real_start_frame')
        real_end = span.get('real_end_frame')
        if real_start is not None:
            real_start = int(real_start)
        if real_end is not None:
            real_end = int(real_end)
        conditioning = unit.get('conditioning') or {}
        conditioning_hash = conditioning.get('profile_sha256')
        if not conditioning_hash:
            conditioning_hash = _canonical_hash({
                'effective_mode': conditioning.get('effective_mode'),
                'emotion': conditioning.get('emotion'),
                'applied_strength': conditioning.get('applied_strength'),
                'source_text_start': unit.get('start'),
                'source_text_end': unit.get('end'),
            })
        result.append(Segment(
            start=start, end=end, speaker=speaker,
            style=str(unit.get('style') or 'neutral'), target_db=None,
            real_start=real_start, real_end=real_end,
            conditioning=str(conditioning_hash),
        ))
    return result


def process_completed_narration(source: str | Path, frame_spans: list[dict],
                                units: list[dict], output_directory: str | Path, *,
                                voice_identity_hash: str, engine: str,
                                ffmpeg: str | None, control=None, stage=None,
                                config: Config | None = None) -> dict:
    """Run Auto Studio once on the assembled, pre-master BVI 3.1 narration.

    Returns a new WAV only for a valid `processed` or `unchanged` result.
    Failures/review status leave the BVI 3.1 source untouched for host fallback.
    """
    started = time.perf_counter()
    source_path = Path(source).resolve()
    if not source_path.is_file():
        raise FileNotFoundError('BVI 3.1 source WAV is missing.')
    with wave.open(str(source_path), 'rb') as audio:
        params = audio.getparams()
        if (params.nchannels, params.sampwidth, params.framerate,
                params.comptype) != (1, 2, 24000, 'NONE'):
            raise ValueError('Auto Studio requires BVI 3.1 mono PCM16 at 24 kHz.')
        source_frames = params.nframes
    segments = segments_from_assembly(frame_spans, speaker=voice_identity_hash,
                                      units=units)
    if any(segment.end > source_frames for segment in segments):
        raise ValueError('BVI 3.1 segment offsets exceed the assembled WAV.')
    actual_config = config or Config()
    source_hash = _sha256_file(source_path)
    manifest_path = source_path.with_suffix('.segments.json')
    manifest_hash = _sha256_file(manifest_path) if manifest_path.is_file() else None
    try:
        ffmpeg_hash = _sha256_file(Path(ffmpeg)) if ffmpeg and Path(ffmpeg).is_file() else None
    except OSError:
        ffmpeg_hash = None
    cache_key = _canonical_hash({
        'version': VERSION, 'source_sha256': source_hash,
        'manifest_sha256': manifest_hash, 'segments': [asdict(s) for s in segments],
        'config': asdict(actual_config), 'engine': engine,
        'voice_identity_hash': voice_identity_hash, 'ffmpeg_sha256': ffmpeg_hash,
    })
    output_root = Path(output_directory).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    stem = source_path.stem[:96]
    destination = output_root / f'{stem}_bvi32_{cache_key[:12]}.wav'
    sidecar = destination.with_suffix(destination.suffix + '.bvi32.json')

    if destination.is_file() and sidecar.is_file():
        try:
            cached = json.loads(sidecar.read_text(encoding='utf-8'))
            if (cached.get('cache_key') == cache_key and
                    cached.get('input_sha256') == source_hash and
                    cached.get('output_sha256') == _sha256_file(destination)):
                return {'status': cached.get('status', 'processed'),
                        'path': str(destination), 'source_path': str(source_path),
                        'sidecar_path': str(sidecar), 'cache_hit': True,
                        'report': cached.get('report', {}),
                        'elapsed_seconds': time.perf_counter() - started}
        except (OSError, ValueError, TypeError):
            pass
        # Never overwrite a file with a stale or corrupt cache record.
        destination = output_root / f'{stem}_bvi32_{cache_key[:12]}_{uuid.uuid4().hex[:6]}.wav'
        sidecar = destination.with_suffix(destination.suffix + '.bvi32.json')

    if stage:
        stage('BVI 3.2 Auto Studio · analisando e tratando a narração montada')
    temp_root = Path(tempfile.mkdtemp(prefix='.bvi32-job-', dir=output_root))
    temp_wav = temp_root / 'result.wav'
    temp_sidecar = temp_wav.with_suffix(temp_wav.suffix + '.bvi32.json')
    published_wav = False
    try:
        if control:
            control.checkpoint()
        def cancellation_requested():
            if control:
                control.checkpoint()
            return False
        report = process_wav(source_path, temp_wav, segments, [],
            ffmpeg=ffmpeg, config=actual_config,
            cancel=cancellation_requested)
        if report.get('status') != 'processed':
            return {'status': report.get('status', 'review'),
                    'reason': report.get('reason', 'no_effective_processing'),
                    'source_path': str(source_path), 'path': None,
                    'report': report, 'cache_hit': False,
                    'elapsed_seconds': time.perf_counter() - started}
        if control:
            control.checkpoint()
        if not temp_wav.is_file() or not temp_sidecar.is_file():
            raise RuntimeError('Auto Studio did not produce a complete WAV/JSON pair.')
        process_report = json.loads(temp_sidecar.read_text(encoding='utf-8'))
        output_hash = _sha256_file(temp_wav)
        if (process_report.get('input_sha256') != source_hash or
                process_report.get('output_sha256') != output_hash):
            raise RuntimeError('Auto Studio sidecar hash validation failed.')
        with wave.open(str(temp_wav), 'rb') as output_wav:
            out_params = output_wav.getparams()
            if (out_params.nchannels, out_params.sampwidth, out_params.framerate,
                    out_params.nframes) != (1, 2, 24000, source_frames):
                raise RuntimeError('Auto Studio output changed WAV format or frame count.')
        host_report = {
            'schema_version': 1, 'version': VERSION, 'status': report['status'],
            'cache_key': cache_key, 'input_sha256': source_hash,
            'output_sha256': output_hash, 'input_manifest_sha256': manifest_hash,
            'engine': engine, 'ffmpeg_sha256': ffmpeg_hash,
            'frame_mapping': 'identity_samples',
            'segments': [{'start': s.start, 'end': s.end,
                          'real_start': s.real_start, 'real_end': s.real_end,
                          'speaker_id_hash': s.speaker, 'style': s.style,
                          'target_db': s.target_db,
                          'conditioning_hash': s.conditioning} for s in segments],
            'report': report,
        }
        temp_sidecar.write_text(json.dumps(host_report, ensure_ascii=False,
            sort_keys=True, indent=2, allow_nan=False), encoding='utf-8')
        if destination.exists() or sidecar.exists():
            raise FileExistsError('BVI 3.2 destination already exists.')
        os.replace(temp_wav, destination)
        published_wav = True
        os.replace(temp_sidecar, sidecar)
        if control:
            control.checkpoint()
        if stage:
            stage('BVI 3.2 Auto Studio · concluído; BVI 3.1 preservado')
        return {'status': report['status'], 'path': str(destination),
                'source_path': str(source_path), 'sidecar_path': str(sidecar),
                'cache_hit': False, 'report': report,
                'elapsed_seconds': time.perf_counter() - started}
    except BaseException:
        if published_wav:
            destination.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        raise
    finally:
        import shutil
        shutil.rmtree(temp_root, ignore_errors=True)
