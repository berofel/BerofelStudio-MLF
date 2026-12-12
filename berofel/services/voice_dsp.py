"""Lightweight, deterministic DSP controls for synthesized or imported voice.

The source file is never rewritten. Preview and export consume the same FFmpeg
filter builder through the canonical multitrack graph.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile

DSP_SCHEMA_VERSION = 1

VOICE_EQ_PRESETS = {
    'Natural': (0.0, 0.0, 0.0),
    'Graves suaves': (2.0, 0.0, -0.5),
    'Voz encorpada': (2.5, 1.0, -1.0),
    'Agudos reduzidos': (0.0, 0.0, -2.5),
    'Voz clara': (-0.5, 1.0, 2.0),
    'Documentário': (1.0, 1.0, 0.5),
}


def measure_trailing_silence_ms(path: str | Path, *, threshold_dbfs: float = -55.0,
                                max_seconds: float = 2.0) -> float | None:
    """Measure near-digital-silence at a PCM16 WAV tail without loading it all."""
    import struct
    import wave
    threshold_dbfs = float(threshold_dbfs)
    if not math.isfinite(threshold_dbfs) or threshold_dbfs >= 0:
        raise ValueError('O limite de silêncio deve ser finito e negativo em dBFS.')
    try:
        with wave.open(str(path), 'rb') as wav:
            if wav.getcomptype() != 'NONE' or wav.getsampwidth() != 2:
                return None
            rate, channels, frames = wav.getframerate(), wav.getnchannels(), wav.getnframes()
            if rate <= 0 or channels <= 0 or frames <= 0:
                return None
            limit = min(frames, max(1, int(max_seconds * rate)))
            wav.setpos(frames - limit)
            raw = wav.readframes(limit)
        values = struct.unpack(f'<{len(raw) // 2}h', raw)
        threshold = max(1, int(32767 * (10.0 ** (threshold_dbfs / 20.0))))
        quiet_frames = 0
        for frame_index in range(limit - 1, -1, -1):
            offset = frame_index * channels
            frame_peak = max(abs(values[offset + channel])
                             for channel in range(channels))
            if frame_peak > threshold:
                break
            quiet_frames += 1
        return 1000.0 * quiet_frames / rate
    except (OSError, wave.Error, EOFError):
        return None


@dataclass(frozen=True)
class VoiceEQ:
    bass_db: float = 0.0
    mids_db: float = 0.0
    treble_db: float = 0.0
    bypass: bool = False

    def validated(self) -> 'VoiceEQ':
        values = (self.bass_db, self.mids_db, self.treble_db)
        if any(not math.isfinite(float(value)) or not -12.0 <= float(value) <= 12.0
               for value in values):
            raise ValueError('Cada banda do EQ deve ficar entre -12 e +12 dB.')
        return VoiceEQ(*(round(float(value), 2) for value in values),
                       bypass=bool(self.bypass))


def voice_eq_filters(eq: VoiceEQ | None = None) -> list[str]:
    """Return FFmpeg EQ/limiter filters for the current non-destructive clip."""
    settings = (eq or VoiceEQ()).validated()
    if settings.bypass:
        return []
    filters=[]
    if abs(settings.bass_db) >= .01:
        filters.append(f'bass=f=120:width_type=q:width=0.707:gain={settings.bass_db:.2f}')
    if abs(settings.mids_db) >= .01:
        filters.append(f'equalizer=f=1200:t=q:w=1.000:g={settings.mids_db:.2f}')
    if abs(settings.treble_db) >= .01:
        filters.append(f'treble=f=5000:width_type=q:width=0.707:gain={settings.treble_db:.2f}')
    # Boosting multiple bands can exceed full scale. The limiter is inserted
    # only when EQ is active; neutral EQ leaves samples untouched.
    if filters:
        filters.append('alimiter=limit=0.95:level=disabled')
    return filters


def clip_voice_eq(clip) -> VoiceEQ:
    return VoiceEQ(
        bass_db=getattr(clip, 'voice_eq_bass_db', 0.0),
        mids_db=getattr(clip, 'voice_eq_mids_db', 0.0),
        treble_db=getattr(clip, 'voice_eq_treble_db', 0.0),
        bypass=getattr(clip, 'voice_dsp_bypass', False),
    )


def voice_pitch_filters(semitones: float, rubberband_available: bool = False) -> list[str]:
    """Shift pitch without changing clip duration, using FFmpeg's built-in DSP.

    Prefer Rubber Band's pitch shifter when the bundled FFmpeg exposes it; this
    keeps duration fixed and preserves vocal formants. Builds without that
    filter use FFmpeg's built-in ``asetrate`` + ``atempo`` fallback.
    """
    value=float(semitones)
    if not math.isfinite(value) or not -4.0 <= value <= 4.0:
        raise ValueError('O pitch da narração deve ficar entre -4 e +4 semitons.')
    if abs(value)<.005:return []
    ratio=2.0**(value/12.0)
    if rubberband_available:
        return [f'rubberband=tempo=1.0:pitch={ratio:.8f}:'
                'formant=preserved:pitchq=quality']
    return [f'asetrate=48000*{ratio:.8f}', 'aresample=48000',
            f'atempo={1.0/ratio:.8f}']


def combined_rubberband_filter(speed: float, semitones: float) -> str:
    """Combine tempo and voice pitch in one Rubber Band pass.

    Use only when pitch-preserving speed and a pitch adjustment are active and
    the FFmpeg build has the filter. This avoids cascading two phase vocoders.
    """
    rate=float(speed)
    pitch=float(semitones)
    if not math.isfinite(rate) or not .25<=rate<=10.:
        raise ValueError('A velocidade de processamento deve ficar entre 0,25× e 10×.')
    if not math.isfinite(pitch) or not -4.<=pitch<=4.:
        raise ValueError('O pitch da narração deve ficar entre -4 e +4 semitons.')
    ratio=2.0**(pitch/12.0)
    return (f'rubberband=tempo={rate:.6f}:pitch={ratio:.8f}:'
            'formant=preserved:pitchq=quality')


def narration_prosody_filters(plan: dict, *, rubberband_available: bool) -> tuple[list[str], dict]:
    """Build the safe audio filters supported by the measured plan and FFmpeg.

    Pitch is omitted unless the caller supplied a valid residual and the actual
    FFmpeg binary offers Rubber Band, so the fallback never shifts formants.
    """
    from .voice_intelligence.prosody_planner import PROSODY_VERSION
    speed = float(plan.get('applied_speed', 1.0))
    gain_db = float(plan.get('applied_energy_gain_db', 0.0))
    pitch = float(plan.get('applied_pitch_shift', 0.0))
    pause_ms = float(plan.get('additional_pause_ms', 0.0))
    if (not math.isfinite(speed) or not .92 <= speed <= 1.08 or
            not math.isfinite(gain_db) or not -2.0 <= gain_db <= 2.0 or
            not math.isfinite(pitch) or not -.8 <= pitch <= .8 or
            not math.isfinite(pause_ms) or not 0.0 <= pause_ms <= 600.0):
        raise ValueError('Plano de prosódia fora dos limites de segurança.')
    filters: list[str] = []
    applied = dict(plan)
    applied['applied_operations'] = []
    if abs(speed - 1.0) >= .005:
        filters.append(f'atempo={speed:.6f}')
        applied['applied_operations'].append('tempo')
    if abs(pitch) >= .15:
        if rubberband_available:
            filters.append(voice_pitch_filters(pitch, rubberband_available=True)[0])
            applied['applied_operations'].append('pitch_rubberband_formant_preserved')
        else:
            applied['applied_pitch_shift'] = 0.0
            applied['pitch_note'] = 'FFmpeg não oferece Rubber Band; pitch não foi alterado.'
    if abs(gain_db) >= .05:
        from .ffmpeg import supports_filter
        if gain_db > 0 and supports_filter('alimiter'):
            filters.extend((f'volume={gain_db:.3f}dB',
                            'alimiter=limit=0.89:level=disabled'))
            applied['applied_operations'].append('gain_limited')
        elif gain_db <= 0:
            filters.append(f'volume={gain_db:.3f}dB')
            applied['applied_operations'].append('gain')
        else:
            applied['applied_energy_gain_db'] = 0.0
            applied['gain_note'] = 'Limiter indisponível; ganho positivo foi omitido.'
    if pause_ms >= 10.0:
        filters.append(f'apad=pad_dur={pause_ms / 1000.0:.3f}')
        applied['applied_operations'].append('measured_boundary_pause')
    applied['prosody_version'] = PROSODY_VERSION
    return filters, applied


def _ffmpeg_run(command: list[str], control=None, runner=None):
    if control is not None:
        return control.run(command, timeout=3600, capture_output=True,
                            text=True, errors='replace',
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    execute = runner or subprocess.run
    return execute(command, capture_output=True, text=True, errors='replace',
                   timeout=3600,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def apply_narration_prosody(source: str | Path, plan: dict, *,
                            adaptive_mastering: bool = False,
                            control=None, runner=None, stage=None) -> dict:
    """Create a non-destructive styled WAV and optionally two-pass loudnorm.

    The source WAV is never overwritten. If no real filter is required, the
    original path is returned. Loudness normalization is opt-in and records
    FFmpeg's actual measurement output.
    """
    source_path = Path(source).expanduser().resolve(strict=True)
    from .ai_cache import file_sha256
    from .ffmpeg import ffmpeg_path, supports_filter
    ffmpeg = ffmpeg_path()
    rubberband = supports_filter('rubberband', ffmpeg)
    filters, applied = narration_prosody_filters(plan, rubberband_available=rubberband)
    if adaptive_mastering:
        if not supports_filter('loudnorm', ffmpeg):
            raise RuntimeError('O FFmpeg instalado não oferece loudnorm; áudio original preservado.')
    if not filters and not adaptive_mastering:
        return {'path': str(source_path), 'raw_path': str(source_path),
                'applied': False, 'plan': applied, 'mastering': None,
                'reason': 'Plano neutro ou nenhuma correção acústica segura disponível.'}

    source_hash = file_sha256(source_path)
    cache_identity = {
        'schema_version': 1, 'input_sha256': source_hash,
        'plan': {key: value for key, value in sorted(applied.items())
                 if key not in {'applied_operations'}},
        'adaptive_mastering': bool(adaptive_mastering),
        'target_lufs': -16.0, 'true_peak_dbtp': -1.0,
    }
    key = hashlib.sha256(json.dumps(cache_identity, sort_keys=True,
        separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')).hexdigest()[:16]
    output = source_path.with_name(f'{source_path.stem}_bvi21_{key}.wav')
    metadata_path = output.with_suffix('.bvi.json')
    try:
        cached = json.loads(metadata_path.read_text(encoding='utf-8'))
        if (cached.get('cache_identity') == cache_identity and output.is_file() and
                cached.get('output_sha256') == file_sha256(output)):
            return {'path': str(output), 'raw_path': str(source_path),
                    'applied': True, 'plan': cached.get('plan', applied),
                    'mastering': cached.get('mastering'), 'cache_hit': True}
    except (OSError, ValueError, TypeError):
        pass

    base_filters = list(filters)
    mastering_report = None
    if adaptive_mastering:
        if stage:
            stage('Masterização adaptativa · medindo loudness e true peak')
        measure_filter = ','.join(base_filters + [
            'loudnorm=I=-16:TP=-1:LRA=11:print_format=json'])
        measured = _ffmpeg_run([ffmpeg, '-hide_banner', '-nostdin', '-i',
            str(source_path), '-af', measure_filter, '-f', 'null', os.devnull],
            control=control, runner=runner)
        if measured.returncode:
            raise RuntimeError(f'Falha na medição loudnorm: {(measured.stderr or "")[-1200:]}')
        reports = re.findall(r'\{[^{}]*"input_i"[^{}]*\}', measured.stderr or '', re.DOTALL)
        measurement = None
        for report in reversed(reports):
            try:
                candidate = json.loads(report)
                fields = ('input_i', 'input_tp', 'input_lra', 'input_thresh', 'target_offset')
                numeric = {name: float(candidate[name]) for name in fields}
                if all(math.isfinite(value) for value in numeric.values()):
                    measurement = numeric
                    break
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
        if measurement is None:
            raise RuntimeError('FFmpeg não retornou medição loudnorm válida; WAV original preservado.')
        mastering_report = {'target_i_lufs': -16.0, 'target_tp_dbtp': -1.0,
                            'measurement': measurement, 'passes': 2}
        if stage:
            stage('Masterização adaptativa · aplicando loudnorm medido')
        measured_args = ':'.join(f'{key}={value:.6f}' for key, value in (
            ('measured_I', measurement['input_i']),
            ('measured_TP', measurement['input_tp']),
            ('measured_LRA', measurement['input_lra']),
            ('measured_thresh', measurement['input_thresh']),
            ('offset', measurement['target_offset'])))
        base_filters.append(
            'loudnorm=I=-16:TP=-1:LRA=11:' + measured_args +
            ':linear=true:print_format=summary')
    if stage and not adaptive_mastering:
        stage('Prosódia acústica · aplicando ajustes limitados')
    if control:
        control.checkpoint()
    fd, temporary_name = tempfile.mkstemp(prefix=f'.{output.stem}.',
        suffix='.pending.wav', dir=output.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        command = [ffmpeg, '-hide_banner', '-nostdin', '-y', '-i', str(source_path)]
        if base_filters:
            command.extend(['-af', ','.join(base_filters)])
        command.extend(['-map_metadata', '-1', '-c:a', 'pcm_s16le', str(temporary)])
        rendered = _ffmpeg_run(command, control=control, runner=runner)
        if rendered.returncode:
            raise RuntimeError(f'Falha ao processar narração: {(rendered.stderr or "")[-1200:]}')
        if not temporary.is_file() or temporary.stat().st_size <= 44:
            raise RuntimeError('O processamento não produziu WAV válido; áudio original preservado.')
        if control:
            control.checkpoint()
        os.replace(temporary, output)
        metadata = {'schema_version': 1, 'cache_identity': cache_identity,
                    'input_sha256': source_hash, 'output_sha256': file_sha256(output),
                    'plan': applied, 'mastering': mastering_report}
        fd, metadata_temp = tempfile.mkstemp(prefix=f'.{metadata_path.name}.',
            suffix='.tmp', dir=metadata_path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                json.dump(metadata, stream, ensure_ascii=False, sort_keys=True,
                          indent=2, allow_nan=False)
                stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
            os.replace(metadata_temp, metadata_path)
        finally:
            try: os.unlink(metadata_temp)
            except FileNotFoundError: pass
    finally:
        temporary.unlink(missing_ok=True)
    return {'path': str(output), 'raw_path': str(source_path), 'applied': True,
            'plan': applied, 'mastering': mastering_report,
            'cache_hit': False, 'cache_key': key}
