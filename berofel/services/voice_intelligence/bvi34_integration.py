"""Host adapters for private, read-only BVI 3.4 fidelity diagnostics.

This module does not change synthesis settings, profiles, audio, or approval state.
It reports measurements from the actual reference/output files only.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import numpy as np

from . import bvi34


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _load_pcm24k(path: str | Path, ffmpeg: str, *, max_seconds: float = 120.0) -> np.ndarray:
    """Decode a bounded mono float32 copy; source is never modified."""
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError('O áudio de diagnóstico não existe.')
    if not 1 <= max_seconds <= 120:
        raise ValueError('Limite local de diagnóstico inválido.')
    command = [str(ffmpeg), '-hide_banner', '-loglevel', 'error', '-nostdin',
               '-i', str(source), '-t', str(float(max_seconds)), '-map', '0:a:0',
               '-vn', '-ac', '1', '-ar', str(bvi34.SR), '-f', 'f32le', 'pipe:1']
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=180, check=False,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError('FFmpeg não conseguiu decodificar o WAV de diagnóstico.')
    if not result.stdout or len(result.stdout) % 4:
        raise ValueError('PCM temporário vazio ou inválido.')
    audio = np.frombuffer(result.stdout, dtype='<f4').copy()
    if audio.ndim != 1 or not audio.size or not np.isfinite(audio).all():
        raise ValueError('PCM temporário não finito ou vazio.')
    decoded_peak = float(np.max(np.abs(audio)))
    # Some lossy decoders produce float overshoots above full scale. Scale only
    # this analysis copy (never the source file); record the original peak.
    if decoded_peak > 1.000001:
        audio /= decoded_peak
    return bvi34.pcm(audio), decoded_peak


def diagnose_pair(reference: str | Path, generated: str | Path, *,
                  cosine_similarity: float | None, ffmpeg: str | None = None) -> dict:
    """Return local feature summaries and explicit calibration limitations.

    A single reference/output pair is not enough to calibrate clone fidelity.
    The optional cosine is the existing Pure C encoder result, not a perceptual
    score. No absolute paths, PCM, embeddings, or personal transcript are kept.
    """
    if ffmpeg is None:
        from berofel.services.ffmpeg import ffmpeg_path
        ffmpeg = ffmpeg_path()
    ref = Path(reference).expanduser().resolve()
    out = Path(generated).expanduser().resolve()
    ref_pcm, ref_peak = _load_pcm24k(ref, ffmpeg)
    out_pcm, out_peak = _load_pcm24k(out, ffmpeg)
    ref_features = bvi34.features(ref_pcm)
    out_features = bvi34.features(out_pcm)
    return {
        'engine_version': bvi34.VERSION,
        'status': 'identity_unverified',
        'calibration_status': 'pending',
        'reason': 'Uma comparação não forma conjunto held-out nem tolerância calibrada.',
        'reference_sha256': file_sha256(ref),
        'output_sha256': file_sha256(out),
        'decoded_seconds': {
            'reference': round(len(ref_pcm) / bvi34.SR, 4),
            'output': round(len(out_pcm) / bvi34.SR, 4),
            'limit_per_file': 120.0,
        },
        'decoded_peak_before_analysis_scaling': {
            'reference': ref_peak,
            'output': out_peak,
            'analysis_copy_scaled': bool(ref_peak > 1.000001 or out_peak > 1.000001),
        },
        'purec_encoder_cosine': (float(cosine_similarity)
                                 if cosine_similarity is not None else None),
        'cosine_note': ('Heurística do encoder Pure C existente; não é percentual '
                        'de fidelidade nem aprovação perceptiva.'),
        'reference_features': ref_features,
        'output_features': out_features,
        'scope_complete': False,
        'scope_missing': [
            'conjunto independente de referências reservadas',
            'pares repetidos por texto/estilo/seed',
            'manifesto completo com hashes efetivos de modelo, runtime e parâmetros',
            'avaliação humana de identidade e preservação da atuação',
        ],
        'promotion': 'not_eligible',
        'audio_modified': False,
        'profile_modified': False,
        'autoplay': False,
    }
