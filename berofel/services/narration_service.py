"""Canonical narration API backed exclusively by local Qwen3-TTS Base."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import os
import re
import subprocess
import tempfile
import time
import uuid
import wave
from typing import Callable

from .ai_cache import digest, file_sha256
from .voice_intelligence.text_normalizer import NORMALIZER_VERSION, normalize_pt_br
from .voice_intelligence.narrative_interpreter import (
    plan_narrative_interpretation, sentence_spans,
)
from .voice_intelligence.pronunciation_dictionary import (
    PronunciationDictionary, apply_pronunciations,
)
from .voice_intelligence.sampling import get_sampling_profile
from .voice_intelligence.delivery import PUREC, ReadingDirection
from .voice_intelligence.cadence import portuguese_break
from .voice_intelligence.bvi3_adapter import (
    apply_to_wav as apply_bvi3_to_wav,
    json_safe_plan as bvi3_json_safe_plan,
    make_plan as make_bvi3_plan,
)

LANGUAGES = (
    # Qwen3-TTS exposes the language token Portuguese (no dialect-specific
    # PT-BR token); the selected reference voice supplies the regional accent.
    ('Português brasileiro (PT-BR)', 'portuguese'), ('English', 'english'),
    ('Español', 'spanish'), ('Français', 'french'),
    ('Italiano', 'italian'), ('Deutsch', 'german'),
)

HISS_OPTIONS = (('Chiado desligado', 'off'),
                ('Reduzir chiado · moderado', 'moderado'),
                ('Reduzir chiado · forte', 'forte'))


def validate_hiss_mode(mode: str, engine: str) -> None:
    if mode not in ('off', 'moderado', 'forte'):
        raise ValueError('Modo de redução de chiado inválido.')
    if mode != 'off' and engine not in PUREC:
        raise ValueError('A redução de chiado está disponível somente nos motores Pure C.')


@dataclass(frozen=True)
class NarrationRequest:
    text: str
    voice: str
    language: str = 'portuguese'
    consent: bool = False
    quantize: bool = False  # Compatibility only; Base runs at the validated CPU precision.
    project_path: str = ''
    title: str = 'Narração'
    engine: str = 'qwen3-tts-local'
    reference_text: str = ''
    reference_text_reviewed: bool = False
    thread_count: int | None = None
    # Experimental Pure C 0.6B voice-style transfer. The reference must be
    # authorized and its exact transcript reviewed; normal TTS stays unchanged.
    emotion_by_example: bool = False
    # Optional reproducibility control for Pure C builds verified to honor it.
    # None preserves the runtime's existing default sampling behavior.
    seed: int | None = None
    # Previously approved local reading guide for this voice, if available.
    direction: ReadingDirection = ReadingDirection()
    # BVI 2.1 controls are opt-in; defaults preserve legacy synthesis exactly.
    interpretation_mode: str = 'off'  # off, automatic, manual
    style: str = 'neutral'
    emotion: str = 'neutral'
    emotion_intensity: int = 0       # UI range 0..100
    fidelity_priority: int = 100     # UI range 0..100
    emotion_profile_path: str = ''   # authorized emotional recording, same speaker
    emotion_profile_authorized: bool = False
    auto_correct_errors: bool = False
    adaptive_mastering: bool = False
    # BVI 3.2 post-processing is optional and only runs after BVI 3.1 assembly.
    auto_studio_enabled: bool = False
    # Keep API callers on the previously validated path unless they opt into 3.3.
    auto_studio_version: str = '3.2'
    auto_studio_verify_content: bool = False
    # BVI 3.1 is opt-in for API/project compatibility; the UI enables it for
    # automatic/manual interpretation modes. Directives contain source offsets.
    bvi31_enabled: bool = False
    acting_directives: tuple = ()
    sampling_profile: str = 'steady'
    # Optional local filter for a measured, stationary high-frequency noise floor.
    hiss_mode: str = 'off'
    # Experimental Python Base-only prompt composition. Kept off by default;
    # guide data is private and is never written to shared reports.
    hybrid_icl_enabled: bool = False
    acting_guide_profile_id: str = ''
    acting_guide_path: str = ''
    acting_guide_text: str = ''
    acting_guide_text_reviewed: bool = False
    acting_guide_authorized: bool = False
    acting_guide_same_speaker_confirmed: bool = False
    acting_guide_language: str = ''
    acting_guide_window_start: float | None = None
    acting_guide_window_duration: float | None = None
    acting_guide_sha256: str = ''


def validate_purec_seed(seed: int | None) -> int | None:
    """Validate the optional signed 31-bit seed accepted by the local server."""
    if seed is None:
        return None
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2**31 - 1:
        raise ValueError('A seed Pure C deve ser um inteiro entre 0 e 2147483647.')
    return seed


def persistent_folder(project_path: str = '') -> Path:
    if project_path:
        project = Path(project_path).expanduser().resolve()
        return project.parent / (project.stem + '_arquivos') / 'narracoes'
    return Path.home() / 'Documents' / 'BerofelStudio' / 'Narracoes'


def _process_flags() -> int:
    return getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def validate_request(text: str, voice: str, language: str,
                     consent: bool = False) -> None:
    if not str(text or '').strip():
        raise ValueError('Digite um texto para narrar.')
    if language not in {code for _, code in LANGUAGES}:
        raise ValueError('Idioma não suportado pelo Qwen3-TTS Base.')
    if not voice:
        raise ValueError('Escolha um perfil de voz local.')
    sample=Path(voice).expanduser()
    if sample.suffix.lower() not in {'.wav','.mp3','.flac','.ogg','.m4a'}:
        raise ValueError('A referência precisa ser WAV, MP3, FLAC, OGG ou M4A.')
    if not sample.is_file():
        raise FileNotFoundError('A gravação de referência não foi encontrada.')
    if sample.stat().st_size <= 44:
        raise ValueError('A gravação de referência está vazia ou incompleta.')
    if not consent:
        raise PermissionError('Confirme que possui autorização para usar esta voz.')


def validate_clone_conditioning(request: NarrationRequest) -> None:
    """Validate the conditioning required by the explicitly selected backend.

    Qwen3 exposes only the generic ``Portuguese`` language token. Regional
    accent is therefore anchored by the reference speech and its transcript.
    Pure C is an explicit speed path: it accepts only an x-vector. Original
    uses the full audio+transcript conditioning. Native Q4 remains blocked for
    PT-BR until its language/accent behavior is separately validated.
    """
    purec_engines = ('qwen3-tts-purec-mixed', 'qwen3-tts-purec-int8')
    if request.hybrid_icl_enabled:
        if request.engine != 'qwen3-tts-local':
            raise ValueError('A guia ICL híbrida experimental está disponível somente no Original Qwen3-TTS Base Python.')
        if not request.consent:
            raise PermissionError('Confirme a autorização do perfil de identidade antes do ICL híbrido.')
        if not request.acting_guide_profile_id or not request.acting_guide_path:
            raise ValueError('Selecione um perfil local autorizado como guia de atuação.')
        if not request.acting_guide_authorized:
            raise PermissionError('O perfil selecionado como guia não tem autorização local registrada.')
        if not request.acting_guide_same_speaker_confirmed:
            raise PermissionError('Confirme que a guia autorizada é da mesma pessoa do perfil de identidade.')
        if not request.acting_guide_text_reviewed or not str(request.acting_guide_text or '').strip():
            raise ValueError('Revise e confirme a transcrição literal da guia de atuação.')
        if request.acting_guide_language != request.language:
            raise ValueError('O idioma da guia precisa corresponder ao idioma da narração.')
        if (request.acting_guide_window_start is None or
                request.acting_guide_window_duration is None or
                not request.acting_guide_sha256):
            raise ValueError('Analise a janela vocal da guia antes de gerar.')
        if not Path(request.acting_guide_path).expanduser().is_file():
            raise FileNotFoundError('A gravação local da guia de atuação não foi encontrada.')
    if request.direction.guide_id and request.engine not in purec_engines:
        raise ValueError('A guia de interpretação separada exige um motor Pure C.')
    if request.interpretation_mode not in {'off', 'automatic', 'manual'}:
        raise ValueError('Modo de interpretação inválido.')
    if request.auto_studio_enabled and request.auto_studio_version not in {'3.2', '3.3'}:
        raise ValueError('Versão do Auto Studio inválida.')
    if not 0 <= int(request.emotion_intensity) <= 100:
        raise ValueError('Intensidade emocional deve ficar entre 0 e 100.')
    if not 0 <= int(request.fidelity_priority) <= 100:
        raise ValueError('Prioridade de fidelidade deve ficar entre 0 e 100.')
    if request.emotion_profile_path:
        if request.engine not in purec_engines:
            raise ValueError('Perfil emocional dedicado requer Equilibrado ou Turbo Pure C.')
        if not request.emotion_profile_authorized:
            raise PermissionError('Confirme que a gravação emocional é autorizada e da mesma voz selecionada.')
        if not Path(request.emotion_profile_path).expanduser().is_file():
            raise FileNotFoundError('A gravação do perfil emocional não foi encontrada.')
    if request.emotion_by_example and not request.direction.guide_id:
        if request.engine not in purec_engines:
            raise ValueError('A transferência de estilo por referência exige um perfil Pure C 0.6B.')
        if not str(request.reference_text or '').strip():
            raise ValueError('Transcreva a referência de estilo com Parakeet e revise o texto antes de usar este modo experimental.')
        if not request.reference_text_reviewed:
            raise ValueError('Confirme que a transcrição corresponde ao áudio da referência de estilo.')
    if request.hybrid_icl_enabled:
        return
    if request.language != 'portuguese':
        return
    if request.engine in purec_engines:
        return
    if request.engine != 'qwen3-tts-local':
        raise ValueError(
            'Este backend ainda não foi validado para clonagem PT-BR. Selecione '
            'Original Qwen3-TTS Base ou um perfil Pure C explicitamente identificado.'
        )
    if not str(request.reference_text or '').strip():
        raise ValueError(
            'A clonagem PT-BR precisa da transcrição exata da janela de referência. '
            'Use “Transcrever referência”, revise o texto e tente novamente. Sem a '
            'transcrição, o Qwen usa apenas o vetor vocal e pode gerar pronúncia genérica.'
        )
    if not request.reference_text_reviewed:
        raise ValueError(
            'A transcrição PT-BR ainda não foi confirmada. Confira o texto da janela '
            'vocal e marque “Conferi que a transcrição corresponde à janela vocal '
            'selecionada” antes de gerar ou salvar o perfil.'
        )


# Pure C's packaged HTTP endpoint does not expose max_new_tokens. Keep its
# requests below the observed endpoint budget. The official and native APIs do
# expose a token budget, so they can accept much longer single requests.
_TEXT_CHUNK_CHARS = {
    'qwen3-tts-purec-mixed': 1200,
    'qwen3-tts-purec-int8': 1200,
    'qwen3-tts-local': 4800,
    'qwen3-tts-native-q4': 4800,
    'qwen3-tts-native-q4-balanced': 4800,
}
NARRATION_SEGMENT_MANIFEST_VERSION = 2


def qwen_output_token_budget(text: str) -> int:
    """Estimate a bounded output-token budget; never restore the old 2048 cap."""
    return min(8192, max(96, int(len(str(text or '').strip()) * 1.5 + 64)))


def _split_narration_text(text: str, limit: int, *, paragraphs: bool = False,
                          portuguese: bool = False) -> list[str]:
    """Split long narration at sentence/word boundaries, never mid-word."""
    text = str(text or '').strip()
    if paragraphs:
        blocks = re.split(r'\r?\n[^\S\r\n]*\r?\n', text)
        return [part for block in blocks if block.strip()
                for part in _split_narration_text(block, limit, portuguese=portuguese)]
    if len(text) <= limit:
        return [text]
    sentences = [sentence for _start, _end, sentence in sentence_spans(text)]
    chunks: list[str] = []
    current = ''
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        while len(sentence) > limit:
            # Prefer punctuation inside an unusually long sentence, then the
            # nearest whitespace before the limit. Never split a token.
            punctuation = max((sentence.rfind(mark, 0, limit + 1)
                               for mark in (',', ';', ':')), default=-1)
            if portuguese:
                boundary = portuguese_break(sentence, limit)
            elif punctuation >= 0 and punctuation >= limit // 2 and sentence[punctuation + 1].isspace():
                boundary = punctuation + 1  # Keep punctuation with the preceding phrase.
            else:
                boundary = sentence.rfind(' ', 0, limit + 1)
                if boundary <= 0:
                    boundary = sentence.find(' ', limit)
            if boundary <= 0:
                raise ValueError('Não foi possível dividir o texto em um limite seguro de palavra.')
            piece, sentence = sentence[:boundary].strip(), sentence[boundary:].strip()
            if piece:
                if current:
                    chunks.append(current)
                    current = ''
                chunks.append(piece)
        candidate = f'{current} {sentence}'.strip() if current else sentence
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)
    return chunks


def _merge_narration_wavs(paths: list[str], destination: Path, control=None) -> float:
    """Join generated chunks into one continuous WAV without loading it all in RAM."""
    if not paths:
        raise RuntimeError('A geração longa não produziu nenhum trecho de áudio.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_name(destination.stem + '.pending.wav')
    duration = 0.0
    try:
        with wave.open(paths[0], 'rb') as first:
            params = first.getparams()
            if params.nframes <= 0:
                raise RuntimeError('Um trecho de narração está vazio.')
            with wave.open(str(pending), 'wb') as output:
                output.setparams(params)
                for path in paths:
                    if control:
                        control.checkpoint()
                    with wave.open(path, 'rb') as part:
                        actual = part.getparams()
                        if (actual.nchannels, actual.sampwidth, actual.framerate,
                                actual.comptype) != (params.nchannels, params.sampwidth,
                                                     params.framerate, params.comptype):
                            raise RuntimeError('Os trechos foram gerados em formatos WAV incompatíveis; o áudio original foi preservado.')
                        while True:
                            if control:
                                control.checkpoint()
                            frames = part.readframes(65536)
                            if not frames:
                                break
                            output.writeframesraw(frames)
                        duration += actual.nframes / actual.framerate
        os.replace(pending, destination)
    except Exception:
        pending.unlink(missing_ok=True)
        raise
    if duration <= 0 or destination.stat().st_size <= 44:
        destination.unlink(missing_ok=True)
        raise RuntimeError('O WAV consolidado está vazio ou inválido.')
    return duration


def _write_narration_segment_manifest(destination: Path, request: NarrationRequest,
                                      source_text: str, spoken_text: str,
                                      chunks: list[str], part_paths: list[str],
                                      part_bvi3: list[dict | None] | None = None) -> Path:
    """Persist exact PCM-frame/text boundaries for a long narration.

    Source-text offsets are included only when text normalization did not
    change the string. Otherwise they are explicitly null rather than guessed.
    The sidecar is local beside the generated WAV and stores no voice path,
    profile embedding, or reference audio.
    """
    if len(chunks) != len(part_paths):
        raise ValueError('A lista de trechos não corresponde aos WAVs gerados.')
    if part_bvi3 is not None and len(part_bvi3) != len(chunks):
        raise ValueError('O plano BVI 3 não corresponde à quantidade de trechos.')
    source_offsets_available = source_text == spoken_text
    segments = []
    search_from = 0
    frame_cursor = 0
    sample_rate = None
    channels = None
    sample_width = None
    for index, (text, path) in enumerate(zip(chunks, part_paths), 1):
        # The splitter can collapse a separator (for example, multiple spaces
        # or a newline between sentences) to one space in the backend request.
        # Match the exact token sequence with flexible whitespace, retaining
        # offsets into the original spoken text rather than fabricating spans.
        tokens = str(text).split()
        if not tokens:
            raise ValueError('Não foi possível alinhar um trecho ao texto falado original.')
        pattern = r'\s+'.join(re.escape(token) for token in tokens)
        match = re.search(pattern, spoken_text[search_from:])
        if match is None:
            raise ValueError('Não foi possível alinhar um trecho ao texto falado original.')
        text_start = search_from + match.start()
        text_end = search_from + match.end()
        search_from = text_end
        while search_from < len(spoken_text) and spoken_text[search_from].isspace():
            search_from += 1
        with wave.open(path, 'rb') as audio:
            params = audio.getparams()
            if params.nframes <= 0:
                raise ValueError(f'O WAV do trecho {index} está vazio.')
            if sample_rate is None:
                sample_rate, channels, sample_width = (
                    params.framerate, params.nchannels, params.sampwidth)
            elif (params.framerate, params.nchannels, params.sampwidth) != (
                    sample_rate, channels, sample_width):
                raise ValueError('Os trechos possuem formatos WAV incompatíveis.')
            start_frame = frame_cursor
            frame_cursor += params.nframes
            item = {
                'index': index,
                'spoken_text': text,
                'spoken_text_start': text_start,
                'spoken_text_end': text_end,
                'source_text_start': text_start if source_offsets_available else None,
                'source_text_end': text_end if source_offsets_available else None,
                'start_frame': start_frame,
                'end_frame': frame_cursor,
                'start_seconds': round(start_frame / sample_rate, 6),
                'end_seconds': round(frame_cursor / sample_rate, 6),
            }
            if part_bvi3 is not None and part_bvi3[index - 1] is not None:
                item['bvi3'] = bvi3_json_safe_plan(part_bvi3[index - 1])
            segments.append(item)
    if not sample_rate:
        raise ValueError('Não há amostras para montar o manifesto da narração.')
    manifest = {
        'schema_version': NARRATION_SEGMENT_MANIFEST_VERSION,
        'audio_sha256': file_sha256(destination),
        'request_signature': _segment_request_signature(request),
        'source_text_sha256': hashlib.sha256(source_text.encode('utf-8')).hexdigest(),
        'spoken_text_sha256': hashlib.sha256(spoken_text.encode('utf-8')).hexdigest(),
        'source_offsets_available': source_offsets_available,
        'engine': request.engine,
        'language': request.language,
        'seed': request.seed,
        'sample_rate': sample_rate,
        'channels': channels,
        'sample_width_bytes': sample_width,
        'total_frames': frame_cursor,
        'segments': segments,
    }
    target = destination.with_suffix('.segments.json')
    fd, temporary = tempfile.mkstemp(prefix='.narration-segments-', suffix='.tmp',
                                     dir=str(destination.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(manifest, stream, ensure_ascii=False, indent=2,
                      sort_keys=True, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return target


def _segment_request_signature(request: NarrationRequest) -> str:
    """Fingerprint conditioning inputs without persisting private paths/audio."""
    voice = Path(request.voice).expanduser()
    voice_hash = file_sha256(voice) if voice.is_file() else ''
    reference_text_hash = hashlib.sha256(
        str(request.reference_text or '').encode('utf-8')).hexdigest()
    inputs = {
        'engine': request.engine,
        'language': request.language,
        'voice_sha256': voice_hash,
        'reference_text_sha256': reference_text_hash,
        'reference_text_reviewed': bool(request.reference_text_reviewed),
        'emotion_by_example': bool(request.emotion_by_example),
        'consent': bool(request.consent),
        'thread_count': request.thread_count,
        'normalizer_version': NORMALIZER_VERSION,
    }
    if request.hybrid_icl_enabled:
        guide=Path(request.acting_guide_path).expanduser()
        inputs['hybrid_icl']={
            'schema':1,'enabled':True,
            'guide_profile_id':request.acting_guide_profile_id,
            'guide_audio_sha256':file_sha256(guide) if guide.is_file() else '',
            'guide_text_sha256':hashlib.sha256(
                str(request.acting_guide_text or '').encode('utf-8')).hexdigest(),
            'guide_reviewed':bool(request.acting_guide_text_reviewed),
            'guide_authorized':bool(request.acting_guide_authorized),
            'same_speaker_confirmed':bool(request.acting_guide_same_speaker_confirmed),
            'guide_language':request.acting_guide_language,
            'guide_window_start':request.acting_guide_window_start,
            'guide_window_duration':request.acting_guide_window_duration,
            'analyzed_guide_sha256':request.acting_guide_sha256,
            'runtime':'qwen-tts-0.1.1',
        }
    if request.direction != ReadingDirection():
        inputs['direction'] = asdict(request.direction)
    bvi_controls = {
        'interpretation_mode': request.interpretation_mode,
        'style': request.style,
        'emotion': request.emotion,
        'emotion_intensity': int(request.emotion_intensity),
        'fidelity_priority': int(request.fidelity_priority),
        'emotion_profile_sha256': (file_sha256(request.emotion_profile_path)
            if request.emotion_profile_path and Path(request.emotion_profile_path).is_file()
            else ''),
        'auto_correct_errors': bool(request.auto_correct_errors),
        'adaptive_mastering': bool(request.adaptive_mastering),
        'bvi31_enabled': bool(request.bvi31_enabled),
        'acting_directives': [asdict(item) if hasattr(item, '__dataclass_fields__') else item
                              for item in (request.acting_directives or ())],
        'bvi3_algorithm_version': '3.0.0-alpha.1',
    }
    # Keep existing BVI 3.1 signatures stable unless Auto Studio is enabled.
    if request.auto_studio_enabled:
        bvi_controls['auto_studio_enabled'] = True
        bvi_controls['auto_studio_version'] = request.auto_studio_version
        bvi_controls['auto_studio_verify_content'] = bool(request.auto_studio_verify_content)
    # Existing manifests retain their legacy signature when all new controls
    # are at their defaults. Non-default synthesis choices get a new identity.
    if (request.interpretation_mode != 'off' or request.style != 'neutral' or
            request.emotion != 'neutral' or request.emotion_intensity != 0 or
            request.fidelity_priority != 100 or request.emotion_profile_path or
            request.auto_correct_errors or request.adaptive_mastering or
            request.auto_studio_enabled or
            request.bvi31_enabled or request.acting_directives):
        inputs['bvi_2_1'] = bvi_controls
    # Keep the legacy/default signature stable. An explicitly selected seed
    # must invalidate a long-narration regeneration manifest.
    if request.seed is not None:
        inputs['seed'] = validate_purec_seed(request.seed)
    if request.sampling_profile != 'steady':
        inputs['sampling_profile'] = get_sampling_profile(
            request.sampling_profile).identifier
    if request.hiss_mode != 'off':
        from .voice_intelligence.hiss import VERSION
        inputs['hiss'] = [VERSION, request.hiss_mode]
    return digest(inputs)


def _apply_requested_hiss(result: dict, request: NarrationRequest, *,
                           control=None, stage=None) -> dict:
    """Apply the optional measured-noise filter to a new WAV, preserving input."""
    if request.hiss_mode == 'off':
        return result
    source = Path(str(result.get('path') or '')).expanduser()
    destination = None
    sidecar = None
    started = time.perf_counter()
    try:
        if control:
            control.checkpoint()
        if not source.is_file():
            raise FileNotFoundError('O WAV da narração não existe para análise de chiado.')
        if stage:
            stage('Analisando fundo acústico da narração')
        from .voice_intelligence.hiss import VERSION, reduce_wav
        destination = source.with_name(
            f'{source.stem}_chiado_{request.hiss_mode}_{uuid.uuid4().hex[:10]}.wav')
        report = reduce_wav(source, destination, request.hiss_mode,
                            control=control, copy_if_bypassed=False)
        result['hiss_report'] = report
        result['hiss_applied'] = bool(report.get('aplicado'))
        result['hiss_seconds'] = time.perf_counter() - started
        result['hiss_checked_parts'] = 1
        result['hiss_applied_parts'] = int(bool(report.get('aplicado')))
        if not report.get('aplicado'):
            if stage:
                stage('WAV preservado · não foi confirmado fundo agudo estacionário')
            return result
        if control:
            control.checkpoint()
        with wave.open(str(source), 'rb') as before, wave.open(str(destination), 'rb') as after:
            source_format = (before.getnchannels(), before.getsampwidth(),
                             before.getframerate(), before.getnframes(), before.getcomptype())
            output_format = (after.getnchannels(), after.getsampwidth(),
                             after.getframerate(), after.getnframes(), after.getcomptype())
        if source_format != output_format:
            raise RuntimeError('O filtro de chiado alterou o formato ou a duração do WAV.')
        source_manifest = source.with_suffix('.segments.json')
        if source_manifest.is_file():
            sidecar = destination.with_suffix('.segments.json')
            metadata = json.loads(source_manifest.read_text(encoding='utf-8'))
            if not isinstance(metadata, dict):
                raise ValueError('O manifesto de trechos da narração é inválido.')
            metadata['audio_sha256'] = file_sha256(destination)
            metadata['hiss_processing'] = {'version': VERSION, 'mode': request.hiss_mode,
                                           'report': report}
            fd, pending = tempfile.mkstemp(prefix='.hiss-manifest-', suffix='.tmp',
                                           dir=str(sidecar.parent))
            try:
                with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                    json.dump(metadata, stream, ensure_ascii=False, sort_keys=True,
                              indent=2, allow_nan=False)
                    stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                if control:
                    control.checkpoint()
                os.replace(pending, sidecar)
            finally:
                try:
                    os.unlink(pending)
                except FileNotFoundError:
                    pass
        result['raw_path'] = result.get('raw_path') or str(source)
        result['path'] = str(destination)
        result['hiss_sidecar_path'] = str(sidecar) if sidecar else ''
        if 'segment_manifest_path' in result and sidecar:
            result['segment_manifest_path'] = str(sidecar)
        if stage:
            stage('Fundo agudo estacionário atenuado · WAV de origem preservado')
        return result
    except Exception as exc:
        if control and getattr(control, 'cancelled', False):
            raise
        if destination is not None:
            destination.unlink(missing_ok=True)
        if sidecar is not None:
            sidecar.unlink(missing_ok=True)
        result['hiss_applied'] = False
        result['hiss_report'] = {'status': 'fallback',
                                 'reason': f'{type(exc).__name__}: {str(exc)[:240]}'}
        if stage:
            stage('WAV original preservado · tratamento de chiado indisponível')
        return result


def load_narration_segment_manifest(audio_path: str | Path,
                                   request: NarrationRequest) -> dict:
    """Validate a sidecar before exposing segment-level actions in the UI."""
    source = Path(audio_path).expanduser().resolve()
    sidecar = source.with_suffix('.segments.json')
    try:
        manifest = json.loads(sidecar.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('O manifesto de trechos não está disponível ou é inválido.') from exc
    if manifest.get('schema_version') != NARRATION_SEGMENT_MANIFEST_VERSION:
        raise ValueError('Este manifesto foi criado por outra versão e não pode regenerar trechos com segurança.')
    if manifest.get('audio_sha256') != file_sha256(source):
        raise ValueError('O WAV mudou desde a criação do manifesto; os offsets de trechos não são confiáveis.')
    source_text_hash = hashlib.sha256(
        str(request.text or '').encode('utf-8')).hexdigest()
    if manifest.get('source_text_sha256') != source_text_hash:
        raise ValueError('O roteiro mudou desde esta narração; os trechos não correspondem ao texto atual.')
    if manifest.get('request_signature') != _segment_request_signature(request):
        raise ValueError('A voz, o motor ou as configurações mudaram desde esta narração.')
    if manifest.get('engine') != request.engine or manifest.get('language') != request.language:
        raise ValueError('O motor ou idioma da solicitação não corresponde à narração salva.')
    segments = manifest.get('segments')
    try:
        if not isinstance(segments, list) or len(segments) < 2:
            raise ValueError
        with wave.open(str(source), 'rb') as wav:
            params = wav.getparams()
            total_frames = params.nframes
        if (params.comptype != 'NONE' or
                int(manifest['total_frames']) != total_frames or
                int(manifest['sample_rate']) != params.framerate or
                int(manifest['channels']) != params.nchannels or
                int(manifest['sample_width_bytes']) != params.sampwidth):
            raise ValueError
        cursor = 0
        for expected_index, segment in enumerate(segments, 1):
            start = int(segment['start_frame']); end = int(segment['end_frame'])
            if (int(segment['index']) != expected_index or start != cursor or
                    end <= start or end > total_frames or
                    not str(segment.get('spoken_text') or '').strip()):
                raise ValueError
            cursor = end
        if cursor != total_frames:
            raise ValueError
    except (OSError, wave.Error, KeyError, TypeError, ValueError) as exc:
        raise ValueError('Os limites salvos não correspondem ao WAV PCM; regeneração seletiva bloqueada.') from exc
    return manifest


def regenerate_narration_segment(audio_path: str | Path, request: NarrationRequest,
                                 segment_index: int, progress=None, runner=None,
                                 control=None, stage=None, audio_chunk=None) -> dict:
    """Regenerate one verified text segment into a new continuous WAV.

    The source WAV and its sidecar are never overwritten. Existing neighboring
    PCM frames are copied unchanged; only the selected text is sent to Qwen.
    """
    from dataclasses import replace

    source = Path(audio_path).expanduser().resolve()
    manifest = load_narration_segment_manifest(source, request)
    segments = manifest['segments']
    index = int(segment_index)
    if not 0 <= index < len(segments):
        raise IndexError('O trecho selecionado não existe no manifesto.')
    target_segment = segments[index]
    if control:
        control.checkpoint()
    if stage:
        stage(f"Qwen · regenerando trecho {index + 1}/{len(segments)}")
    part_text = str(target_segment['spoken_text'])
    acting_meta = ((target_segment.get('bvi31') or {}) if isinstance(target_segment, dict)
                   else {})
    if request.bvi31_enabled and acting_meta:
        # Keep the segment's original BVI 3.1 direction on a selective retry.
        # Offsets are local to the segment payload, not the original script.
        from .voice_intelligence.bvi31.performance import Directive
        style = str(acting_meta.get('style') or 'neutral')
        directive = Directive(0, len(part_text), style,
            float(acting_meta.get('intensity', 0.0)),
            act=str(acting_meta.get('act') or '') or None)
        part_request = replace(request, text=part_text,
            title=f'{request.title}_parte_{index + 1:04d}',
            interpretation_mode='manual', style=style,
            emotion_intensity=int(round(100 * float(acting_meta.get('intensity', 0.0)))),
            acting_directives=(directive,))
    else:
        part_request = replace(request, text=part_text,
            title=f'{request.title}_parte_{index + 1:04d}')
    generated = generate_narration(part_request, progress=progress, runner=runner,
        control=control, stage=stage, audio_chunk=audio_chunk,
        _prepared_text=not bool(request.bvi31_enabled and acting_meta),
        _defer_mastering=True)
    replacement_path = Path(generated['path'])
    output_dir = persistent_folder(request.project_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f'{source.stem}_trecho_{index + 1:04d}_{time.time_ns()}.wav'
    temporary = output.with_name(f'.{output.name}.{os.getpid()}.tmp')
    try:
        with wave.open(str(source), 'rb') as original, \
             wave.open(str(replacement_path), 'rb') as replacement, \
             wave.open(str(temporary), 'wb') as merged:
            original_params = original.getparams()
            replacement_params = replacement.getparams()
            original_format = (original_params.nchannels, original_params.sampwidth,
                               original_params.framerate, original_params.comptype)
            replacement_format = (replacement_params.nchannels, replacement_params.sampwidth,
                                  replacement_params.framerate, replacement_params.comptype)
            if original_format != replacement_format or original_params.comptype != 'NONE':
                raise ValueError('O WAV regenerado precisa manter o formato PCM da narração original.')
            start_frame = int(target_segment['start_frame'])
            end_frame = int(target_segment['end_frame'])
            merged.setnchannels(original_params.nchannels)
            merged.setsampwidth(original_params.sampwidth)
            merged.setframerate(original_params.framerate)
            merged.setcomptype('NONE', 'not compressed')
            original.setpos(0)
            _copy_wave_frames(original, merged, start_frame, control)
            replacement.rewind()
            _copy_wave_frames(replacement, merged, replacement_params.nframes, control)
            original.setpos(end_frame)
            _copy_wave_frames(original, merged, original_params.nframes - end_frame, control)
        if control:
            control.checkpoint()
        os.replace(temporary, output)
        new_frames = []
        frame_cursor = 0
        for current_index, old in enumerate(segments):
            duration_frames = (replacement_params.nframes if current_index == index else
                               int(old['end_frame']) - int(old['start_frame']))
            item = dict(old)
            item['start_frame'] = frame_cursor
            frame_cursor += duration_frames
            item['end_frame'] = frame_cursor
            rate = int(manifest['sample_rate'])
            item['start_seconds'] = round(item['start_frame'] / rate, 6)
            item['end_seconds'] = round(item['end_frame'] / rate, 6)
            new_frames.append(item)
        updated = dict(manifest)
        updated['segments'] = new_frames
        updated['total_frames'] = frame_cursor
        updated['audio_sha256'] = file_sha256(output)
        sidecar = output.with_suffix('.segments.json')
        fd, sidecar_tmp = tempfile.mkstemp(prefix='.narration-segments-', suffix='.tmp',
                                            dir=str(output.parent))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                json.dump(updated, stream, ensure_ascii=False, indent=2,
                          sort_keys=True, allow_nan=False)
                stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
            os.replace(sidecar_tmp, sidecar)
        finally:
            try: os.unlink(sidecar_tmp)
            except FileNotFoundError: pass
        if request.adaptive_mastering:
            try:
                from .voice_dsp import apply_narration_prosody
                mastered = apply_narration_prosody(output, {'style': 'neutral',
                    'intensity': 0, 'applied_speed': 1.0,
                    'applied_pitch_shift': 0.0, 'applied_energy_gain_db': 0.0,
                    'additional_pause_ms': 0.0, 'applied_operations': []},
                    adaptive_mastering=True, control=control, runner=runner, stage=stage)
                mastered_path = Path(mastered['path'])
                mastered_manifest = dict(updated)
                mastered_manifest['audio_sha256'] = file_sha256(mastered_path)
                mastered_sidecar = mastered_path.with_suffix('.segments.json')
                fd, mastered_tmp = tempfile.mkstemp(prefix='.narration-segments-',
                    suffix='.tmp', dir=str(mastered_path.parent))
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                        json.dump(mastered_manifest, stream, ensure_ascii=False,
                                  indent=2, sort_keys=True, allow_nan=False)
                        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
                    os.replace(mastered_tmp, mastered_sidecar)
                finally:
                    try: os.unlink(mastered_tmp)
                    except FileNotFoundError: pass
                output = mastered_path
                sidecar = mastered_sidecar
                generated['retry_mastering'] = mastered.get('mastering')
            except Exception as exc:
                # Keep the valid selective regeneration if optional mastering
                # fails; the caller can compare the unmastered alternative.
                generated['retry_mastering_warning'] = str(exc)
        return {'path': str(output), 'duration': frame_cursor / int(manifest['sample_rate']),
                'segment_manifest_path': str(sidecar), 'segment_index': index,
                'generated_segment': generated}
    finally:
        temporary.unlink(missing_ok=True)
        # A failed manifest write must not leave an orphan WAV that looks like
        # a completed selective regeneration in the media library.
        if output.exists() and not output.with_suffix('.segments.json').exists():
            output.unlink(missing_ok=True)


def _copy_wave_frames(source, destination, frame_count: int, control=None,
                      block_frames: int = 32768) -> None:
    remaining = int(frame_count)
    while remaining > 0:
        if control:
            control.checkpoint()
        data = source.readframes(min(block_frames, remaining))
        if not data:
            raise wave.Error('O WAV terminou antes do limite de frames registrado.')
        destination.writeframesraw(data)
        remaining -= len(data) // (source.getnchannels() * source.getsampwidth())


def _generate_long_narration(request: NarrationRequest, chunks: list[str],
                             progress=None, runner=None, control=None,
                             stage=None, audio_chunk=None, *,
                             source_text: str | None = None,
                             spoken_text: str | None = None) -> dict:
    """Generate bounded requests sequentially and return one reusable WAV."""
    from dataclasses import replace
    destination_folder = persistent_folder(request.project_path)
    destination_folder.mkdir(parents=True, exist_ok=True)
    generated: list[str] = []
    raw_generated: list[str] = []
    results: list[dict] = []
    bvi3_plans: list[dict | None] = []
    source_text = request.text if source_text is None else source_text
    spoken_text = request.text if spoken_text is None else spoken_text
    with tempfile.TemporaryDirectory(prefix='bfs_narration_parts_') as scratch:
        for index, text in enumerate(chunks, 1):
            if control:
                control.checkpoint()
            if stage:
                stage(f'Narração longa · trecho {index}/{len(chunks)} · mesmo perfil vocal')
            part_style = request.style
            if request.interpretation_mode == 'automatic':
                if request.language == 'portuguese':
                    chunk_plan = make_bvi3_plan(text, mode='automatic',
                        style=request.style, intensity=request.emotion_intensity)
                    part_style = str(chunk_plan.get('effective_style') or request.style)
                else:
                    from .voice_intelligence.prosody_planner import resolve_style
                    part_style = resolve_style(text, mode='automatic',
                                               selected_style=request.style)
            part_request = replace(request, text=text, title=f'{request.title}_parte_{index:04d}',
                                   project_path=str(Path(scratch) / f'part_{index:04d}.bfs'),
                                   style=part_style)
            def part_progress(done, total, *, part=index):
                if progress and total:
                    progress((part - 1) * total + done, len(chunks) * total)
            part = generate_narration(part_request, progress=part_progress,
                runner=runner, control=control, stage=stage, audio_chunk=audio_chunk,
                _prepared_text=True, _defer_mastering=True)
            path = str(part.get('path', ''))
            if not path or not Path(path).is_file():
                raise RuntimeError(f'A síntese do trecho {index}/{len(chunks)} não criou um WAV válido.')
            generated.append(path)
            raw_generated.append(str(part.get('raw_path') or path))
            results.append(part)
            bvi3_plans.append(part.get('bvi3_interpretation'))
        stamp = time.strftime('%Y%m%d_%H%M%S')
        identity = {'text': request.text.strip(), 'voice': request.voice,
                    'engine': request.engine, 'language': request.language}
        if request.seed is not None:
            identity['seed'] = validate_purec_seed(request.seed)
        suffix = digest(identity)[:8]
        safe_title = ''.join(ch if ch.isalnum() or ch in '-_' else '_'
                             for ch in request.title.strip())[:48] or 'Narracao'
        destination = destination_folder / f'{safe_title}_{stamp}_{suffix}_completa.wav'
        duplicate = 1
        while destination.exists():
            destination = destination_folder / f'{safe_title}_{stamp}_{suffix}_completa_{duplicate}.wav'
            duplicate += 1
        duration = _merge_narration_wavs(generated, destination, control)
        manifest_path = ''
        manifest_warning = ''
        try:
            manifest_path = str(_write_narration_segment_manifest(
                destination, request, source_text, spoken_text, chunks, generated,
                part_bvi3=bvi3_plans))
        except (OSError, ValueError, wave.Error) as exc:
            # The joined narration remains valid if optional timing metadata
            # cannot be written; the result reports that limitation clearly.
            manifest_warning = f'Manifesto de trechos indisponível: {exc}'
        raw_path = str(destination)
        if any(Path(raw) != Path(styled) for raw, styled in zip(raw_generated, generated)):
            raw_destination = destination.with_name(destination.stem + '_bruta.wav')
            _merge_narration_wavs(raw_generated, raw_destination, control)
            try:
                _write_narration_segment_manifest(
                    raw_destination, request, source_text, spoken_text, chunks, raw_generated)
            except (OSError, ValueError, wave.Error):
                pass
            raw_path = str(raw_destination)
    return {'path': str(destination), 'duration': duration,
        'raw_path': raw_path,
        'cache_hit': all(bool(item.get('cache_hit')) for item in results),
        'prompt_cache_hit': all(bool(item.get('prompt_cache_hit')) for item in results),
        'conditioning_mode': results[0].get('conditioning_mode'),
        'engine': request.engine, 'threads': request.thread_count,
        'title': request.title, 'voice': request.voice, 'language': request.language,
        'seed': request.seed,
        'emotion_by_example': bool(request.emotion_by_example),
        'bvi_prosody': [item.get('bvi_prosody') for item in results
                        if item.get('bvi_prosody')],
        'bvi_postprocessing_applied': any(
            bool(item.get('bvi_postprocessing_applied')) for item in results),
        'bvi_postprocessing_warning': '; '.join(
            str(item.get('bvi_postprocessing_warning')) for item in results
            if item.get('bvi_postprocessing_warning')),
        'emotion_conditioning': results[0].get('emotion_conditioning'),
        'bvi3_interpretation': {'version': '3.0.0-alpha.1',
            'status': 'segmented', 'effective_style': request.style,
            'effective_emotion': request.emotion,
            'conditioning_scope': 'global_per_generation',
            'neural_per_sentence_supported': False,
            'sentences': [sentence
                for plan in bvi3_plans if isinstance(plan, dict)
                for sentence in plan.get('sentences', [])],
            'audio': {'status': 'segmented', 'segments': [item.get('bvi3_audio')
                for item in results if item.get('bvi3_audio') is not None]}},
        'chunk_count': len(chunks), 'continuous_wav': True,
        'generation_seconds': sum(float(item.get('generation_seconds', 0.0)) for item in results),
        'segment_manifest_path': manifest_path,
        'segment_manifest_warning': manifest_warning}


def prepare_spoken_text(source: str, reference: str, language: str, entries=None):
    """Apply local pronunciation rules and PT-BR normalization exactly once."""
    if language != 'portuguese':
        return str(source or '').strip(), ()
    if entries is None:
        entries = (PronunciationDictionary(reference).load()
                   if reference and Path(reference).expanduser().is_file() else [])
    pronunciation_text, terms = apply_pronunciations(
        str(source or ''), entries, language=language)
    return normalize_pt_br(pronunciation_text).spoken, terms


def generate_narration(request: NarrationRequest, progress: Callable | None = None,
                       runner: Callable | None = None, control=None,
                       stage=None, audio_chunk: Callable | None = None,
                       _prepared_text: bool = False,
                       _defer_mastering: bool = False,
                       ephemeral_output_path: str | Path | None = None) -> dict:
    """Generate a non-destructive, local WAV using the sole supported TTS engine."""
    validate_hiss_mode(request.hiss_mode, request.engine)
    if request.hiss_mode != 'off' and request.auto_studio_enabled:
        raise ValueError('Escolha o Auto Studio ou a redução de chiado; os dois tratamentos de ruído não podem ser empilhados.')
    if ephemeral_output_path is not None:
        if request.engine != 'qwen3-tts-local':
            raise ValueError('Ensaio temporário exige o Original Qwen3-TTS Base com ICL verificado.')
        if (request.bvi31_enabled or request.interpretation_mode != 'off' or
                request.adaptive_mastering or request.auto_studio_enabled or
                request.auto_correct_errors):
            raise ValueError('O ensaio usa uma inferência bruta por tentativa; desligue atuação/DSP automáticos nessa chamada.')
    get_sampling_profile(request.sampling_profile)
    if (request.engine in ('qwen3-tts-native-q4', 'qwen3-tts-native-q4-balanced') and
            request.sampling_profile != 'steady'):
        raise ValueError('A amostragem experimental ainda não está disponível no servidor Q4 nativo.')
    if (request.bvi31_enabled and request.interpretation_mode != 'off' and
            not _prepared_text):
        validate_request(request.text, request.voice, request.language, request.consent)
        validate_clone_conditioning(request)
        from .voice_intelligence.bvi31.service import generate_bvi31_narration
        result = generate_bvi31_narration(request, progress=progress, runner=runner,
            control=control, stage=stage, audio_chunk=audio_chunk)
        return (_apply_requested_hiss(result, request, control=control, stage=stage)
                if not _defer_mastering else result)
    if request.seed is not None:
        if request.engine not in ('qwen3-tts-purec-mixed', 'qwen3-tts-purec-int8'):
            raise ValueError('A seed de reprodução está disponível somente no backend Pure C.')
        validate_purec_seed(request.seed)
    if request.engine not in _TEXT_CHUNK_CHARS:
        raise ValueError('O BerofelStudio usa exclusivamente Qwen3-TTS Base para narração.')
    source_text = request.text
    # Long narration recursively enters this function once per bounded Qwen
    # request. The whole-script interpretation is attached by the outer call;
    # repeating the deterministic linguistic pass for every chunk wastes CPU
    # and can produce inconsistent per-chunk metadata.
    interpretation = (plan_narrative_interpretation(source_text)
                      if request.language == 'portuguese' and not _prepared_text
                      else None)
    bvi3_interpretation = (make_bvi3_plan(source_text,
        mode=request.interpretation_mode, style=request.style,
        intensity=request.emotion_intensity)
        if request.language == 'portuguese' and request.interpretation_mode != 'off'
        else None)
    if request.interpretation_mode != 'off':
        from dataclasses import replace
        if bvi3_interpretation:
            selected_style = str(bvi3_interpretation.get('effective_style') or request.style)
            selected_emotion = str(bvi3_interpretation.get('effective_emotion') or 'neutral')
            selected_intensity = int(round(100 * float(bvi3_interpretation.get(
                'effective_intensity', request.emotion_intensity / 100.0))))
        else:
            from .voice_intelligence.prosody_planner import resolve_style, neural_emotion_for_style
            selected_style = resolve_style(source_text, mode=request.interpretation_mode,
                selected_style=request.style, interpretation=interpretation)
            selected_emotion = neural_emotion_for_style(selected_style)
            selected_intensity = request.emotion_intensity
        # Long narration resolves one neural profile for the complete run.
        # Per-chunk styles still drive acoustic prosody, but changing x-vectors
        # would restart the resident Pure C server for every chunk.
        request = replace(request, style=selected_style,
            emotion=(request.emotion if _prepared_text else selected_emotion),
            emotion_intensity=(request.emotion_intensity if _prepared_text else selected_intensity))
    pronunciation_terms: tuple[str, ...] = ()
    if _prepared_text:
        # Long narration already normalized the full source before splitting;
        # applying pronunciation rules again to each chunk can cascade aliases.
        speech_text = source_text
    else:
        pronunciation_text = source_text
        if (request.language == 'portuguese' and request.voice and
                Path(request.voice).expanduser().is_file()):
            dictionary = PronunciationDictionary(request.voice)
            entries = dictionary.load()
            pronunciation_text, pronunciation_terms = apply_pronunciations(
                source_text, entries, language=request.language)
        speech_text = (normalize_pt_br(pronunciation_text).spoken
                       if request.language == 'portuguese' else source_text.strip())
    if speech_text != request.text:
        from dataclasses import replace
        request = replace(request, text=speech_text)
    chunks = _split_narration_text(
        request.text, _TEXT_CHUNK_CHARS[request.engine],
        paragraphs=request.direction.paragraphs,
        portuguese=request.language == 'portuguese')
    if len(chunks) > 1:
        if ephemeral_output_path is not None:
            raise ValueError('Cada tentativa do ensaio deve ser um trecho único dentro do limite comprovado do Qwen.')
        validate_clone_conditioning(request)
        validate_request(request.text, request.voice, request.language, request.consent)
        result = _generate_long_narration(request, chunks, progress, runner,
                                          control, stage, audio_chunk,
                                          source_text=source_text,
                                          spoken_text=speech_text)
        result.update({'source_text': source_text, 'spoken_text': speech_text,
                       'pronunciation_terms_applied': pronunciation_terms,
                       'text_normalizer_version': NORMALIZER_VERSION,
                       'narrative_interpretation': interpretation})
        if request.adaptive_mastering and not _defer_mastering:
            from .voice_intelligence.prosody_planner import plan_prosody
            from .voice_dsp import apply_narration_prosody
            try:
                mastered = apply_narration_prosody(result['path'],
                    plan_prosody('neutral', 0), adaptive_mastering=True,
                    control=control, runner=runner, stage=stage)
                raw_path = result['path']
                result['raw_path'] = result.get('raw_path') or raw_path
                result['path'] = mastered['path']
                result['bvi_mastering'] = mastered.get('mastering')
                result['bvi_postprocessing_applied'] = True
                result['bvi_postprocessing_warning'] = ''
                source_manifest = Path(raw_path).with_suffix('.segments.json')
                if source_manifest.is_file():
                    payload = json.loads(source_manifest.read_text(encoding='utf-8'))
                    payload['audio_sha256'] = file_sha256(result['path'])
                    target_manifest = Path(result['path']).with_suffix('.segments.json')
                    fd, temp_manifest = tempfile.mkstemp(prefix='.bvi-manifest-',
                        suffix='.tmp', dir=target_manifest.parent)
                    try:
                        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                            json.dump(payload, stream, ensure_ascii=False, indent=2,
                                      sort_keys=True, allow_nan=False)
                            stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
                        os.replace(temp_manifest, target_manifest)
                    finally:
                        try: os.unlink(temp_manifest)
                        except FileNotFoundError: pass
                with wave.open(result['path'], 'rb') as audio:
                    result['duration'] = audio.getnframes() / audio.getframerate()
            except Exception as exc:
                result['bvi_mastering'] = None
                result['bvi_postprocessing_applied'] = False
                result['bvi_postprocessing_warning'] = str(exc)
        if request.auto_correct_errors and not _defer_mastering:
            result.update(_attempt_one_automatic_retry(
                result, request, spoken_text, progress=progress, runner=runner,
                control=control, stage=stage, audio_chunk=audio_chunk))
        return (_apply_requested_hiss(result, request, control=control, stage=stage)
                if not _defer_mastering else result)
    if request.engine in ('qwen3-tts-native-q4','qwen3-tts-native-q4-balanced'):
        from .qwen3_native_tts import generate_native_clone
        result = generate_native_clone(request,progress=progress,runner=runner,
                                       control=control,stage=stage,
                                       audio_chunk=audio_chunk)
    elif request.engine in ('qwen3-tts-purec-mixed','qwen3-tts-purec-int8'):
        from .qwen3_purec_tts import generate_purec_clone
        result = generate_purec_clone(request,progress=progress,runner=runner,
                                      control=control,stage=stage,
                                      audio_chunk=audio_chunk)
    else:
        validate_clone_conditioning(request)
        validate_request(request.text,request.voice,request.language,request.consent)
        from .qwen3_tts_local import generate_local_clone
        local_options = {}
        if ephemeral_output_path is not None:
            local_options['ephemeral_output_path'] = ephemeral_output_path
        result = generate_local_clone(request,progress=progress,runner=runner,
                                      control=control,stage=stage,**local_options)
    if (request.interpretation_mode != 'off' or
            (request.adaptive_mastering and not _defer_mastering)):
        from .voice_dsp import apply_narration_prosody
        try:
            original_path = result['path']
            if bvi3_interpretation is not None:
                bvi3_audio = apply_bvi3_to_wav(
                    original_path, bvi3_interpretation, control=control)
                result['bvi3_audio'] = bvi3_audio
                if bvi3_audio.get('status') == 'applied':
                    result['raw_path'] = original_path
                    result['path'] = bvi3_audio['path']
                    with wave.open(result['path'], 'rb') as processed_wav:
                        result['duration'] = processed_wav.getnframes() / processed_wav.getframerate()
                    if (not request.hybrid_icl_enabled and
                            result.get('emotion_conditioning', {}).get('mode') in {
                            'neutral', 'neutral_fallback'}):
                        result['conditioning_mode'] = 'acoustic-dsp'
                result['bvi3_conditioning'] = {
                    'requested_emotion': request.emotion,
                    'effective_style': request.style,
                    'scope': bvi3_interpretation.get(
                        'conditioning_scope', 'global_per_generation'),
                    'runtime_mode': (result.get('emotion_conditioning') or {}).get(
                        'mode', 'not_reported'),
                    'neural_per_sentence_supported': False,
                }
                result['bvi_prosody'] = bvi3_audio.get('report') or {
                    'style': request.style,
                    'applied_operations': bvi3_audio.get('operations', []),
                    'status': bvi3_audio.get('status'),
                    'reason': bvi3_audio.get('reason', ''),
                }
                result['bvi_mastering'] = None
                result['bvi_postprocessing_applied'] = (
                    bvi3_audio.get('status') == 'applied')
                result['bvi_postprocessing_warning'] = str(
                    bvi3_audio.get('reason') or '')
                if request.adaptive_mastering and not _defer_mastering:
                    from .voice_intelligence.prosody_planner import plan_prosody
                    mastered = apply_narration_prosody(result['path'],
                        plan_prosody('neutral', 0), adaptive_mastering=True,
                        control=control, runner=runner, stage=stage)
                    if mastered.get('applied'):
                        result['raw_path'] = result.get('raw_path') or original_path
                        result['path'] = mastered['path']
                        result['bvi_mastering'] = mastered.get('mastering')
                        result['bvi_postprocessing_applied'] = True
                        with wave.open(result['path'], 'rb') as processed_wav:
                            result['duration'] = processed_wav.getnframes() / processed_wav.getframerate()
            else:
                # BVI 3 is PT-BR-first. Preserve the established acoustic path
                # for other explicitly selected languages.
                from .voice_intelligence.prosody_planner import plan_prosody
                from .voice_dsp import measure_trailing_silence_ms
                style = request.style if request.interpretation_mode != 'off' else 'neutral'
                intensity = request.emotion_intensity if request.interpretation_mode != 'off' else 0
                legacy_plan = plan_prosody(style, intensity,
                    existing_pause_ms=measure_trailing_silence_ms(original_path))
                processed = apply_narration_prosody(original_path, legacy_plan,
                    adaptive_mastering=(request.adaptive_mastering and not _defer_mastering),
                    control=control, runner=runner, stage=stage)
                result['raw_path'] = processed.get('raw_path', original_path)
                result['path'] = processed['path']
                result['bvi_prosody'] = processed.get('plan', legacy_plan)
                result['bvi_mastering'] = processed.get('mastering')
                result['bvi_postprocessing_applied'] = bool(processed.get('applied'))
                result['bvi_postprocessing_warning'] = processed.get('reason', '')
                if processed.get('applied'):
                    with wave.open(result['path'], 'rb') as processed_wav:
                        result['duration'] = processed_wav.getnframes() / processed_wav.getframerate()
        except Exception as exc:
            # Keep the complete neural result intact when optional DSP fails;
            # surface the concrete warning to the UI instead of hiding it.
            result['raw_path'] = result.get('raw_path') or result['path']
            result['bvi_postprocessing_applied'] = bool(
                (result.get('bvi3_audio') or {}).get('status') == 'applied')
            result['bvi_postprocessing_warning'] = str(exc)
    result.update({'source_text': source_text, 'spoken_text': speech_text,
                   'pronunciation_terms_applied': pronunciation_terms,
                   'text_normalizer_version': NORMALIZER_VERSION,
                   'narrative_interpretation': interpretation})
    bvi3_metadata = bvi3_json_safe_plan(bvi3_interpretation)
    if bvi3_metadata is not None:
        audio_metadata = dict(result.get('bvi3_audio') or {})
        audio_metadata.pop('path', None)
        bvi3_metadata['audio'] = audio_metadata
        bvi3_metadata['conditioning'] = dict(result.get('bvi3_conditioning') or {})
    result['bvi3_interpretation'] = bvi3_metadata
    return (_apply_requested_hiss(result, request, control=control, stage=stage)
            if not _defer_mastering else result)


def _attempt_one_automatic_retry(result: dict, request: NarrationRequest,
                                 expected_spoken_text: str, *, progress=None,
                                 runner=None, control=None, stage=None,
                                 audio_chunk=None) -> dict:
    """Retry at most one strongly flagged manifest segment within a 10% budget.

    Only timestamped Parakeet segment evidence can trigger this path. A lower
    ASR edit rate is required before the alternate WAV replaces the chosen
    output; uncertainty leaves the original selected and audible.
    """
    report = {'auto_correction': {'attempted': False, 'status': 'not_needed',
        'asr': 'Parakeet TDT v3 ONNX INT8', 'max_retries': 1,
        'max_extra_generation_ratio': 0.10}}
    source = Path(str(result.get('path') or '')).expanduser()
    try:
        if stage:
            stage('Parakeet · verificando segmentos para correção seletiva')
        from .voice_intelligence.quality_inspector import (
            classify_segment_retry, inspect_generated_wav_with_parakeet,
        )
        check = inspect_generated_wav_with_parakeet(
            source, expected_spoken_text, control=control, stage=stage,
            runner=runner, threads=max(1, min(8, int(request.thread_count or 4))))
        report['auto_correction']['inspection'] = {
            'cache_hit': bool(check.get('cache_hit')),
            'segment_quality_available': bool(
                (check.get('segment_quality') or {}).get('available')),
            'word_error_rate': check.get('word_error_rate'),
        }
        segment_report = check.get('segment_quality') or {}
        if not segment_report.get('available'):
            report['auto_correction'].update(status='review',
                reason='O Parakeet não forneceu limites por palavra confiáveis para localizar uma omissão.')
            return report
        candidates = []
        for item in segment_report.get('segments') or ():
            decision = classify_segment_retry(item, alignment_reliable=True)
            if decision == 'RETRY':
                candidates.append(item)
        if not candidates:
            report['auto_correction'].update(status='pass',
                reason='Nenhum segmento atingiu os critérios conservadores de nova tentativa.')
            return report
        generation_seconds = float(result.get('generation_seconds') or 0.0)
        duration = float(result.get('duration') or 0.0)
        if generation_seconds <= 0 or duration <= 0:
            report['auto_correction'].update(status='review',
                reason='Sem medição real de geração não é possível aplicar o limite de custo de 10%.')
            return report
        rtf = generation_seconds / duration
        budget = generation_seconds * .10
        # Best first; at most one segment and only when the estimated repeat
        # fits the explicit extra-generation budget.
        candidate = sorted(candidates, key=lambda item: (
            -float(item.get('word_error_rate') or 0.0),
            int(item.get('segment_index', 0))))[0]
        segment_duration = max(0.0, float(candidate['end_seconds']) -
                               float(candidate['start_seconds']))
        estimated_retry = segment_duration * rtf
        if estimated_retry > budget:
            report['auto_correction'].update(status='review',
                reason='O trecho sinalizado excede o orçamento de geração adicional de 10%.',
                segment_index=int(candidate['segment_index']),
                estimated_retry_seconds=estimated_retry,
                retry_budget_seconds=budget)
            return report
        if control:
            control.checkpoint()
        report['auto_correction'].update(status='retrying', attempted=True,
            segment_index=int(candidate['segment_index']),
            original_word_error_rate=float(candidate['word_error_rate']),
            estimated_retry_seconds=estimated_retry, retry_budget_seconds=budget)
        retry = regenerate_narration_segment(
            source, request, int(candidate['segment_index']), progress=progress,
            runner=runner, control=control, stage=stage, audio_chunk=audio_chunk)
        retry_check = inspect_generated_wav_with_parakeet(
            retry['path'], expected_spoken_text, control=control, stage=stage,
            runner=runner, threads=max(1, min(8, int(request.thread_count or 4))))
        retry_segments = (retry_check.get('segment_quality') or {}).get('segments') or []
        retry_item = next((item for item in retry_segments
                           if int(item.get('segment_index', -1)) ==
                           int(candidate['segment_index'])), None)
        actual_retry_seconds = float(retry.get('generated_segment', {}).get(
            'generation_seconds') or 0.0)
        if actual_retry_seconds > budget:
            report['auto_correction'].update(status='review',
                reason='A tentativa excedeu o orçamento medido; o WAV original permanece selecionado.',
                alternative_path=retry['path'],
                actual_retry_seconds=actual_retry_seconds)
            return report
        if (retry_item and classify_segment_retry(retry_item, alignment_reliable=True)
                != 'RETRY' and float(retry_item.get('word_error_rate') or 0.0) <
                float(candidate.get('word_error_rate') or 0.0)):
            report['path'] = retry['path']
            report['duration'] = retry['duration']
            report['segment_manifest_path'] = retry['segment_manifest_path']
            report['raw_path'] = retry['path']
            report['auto_correction'].update(status='accepted',
                regenerated_word_error_rate=float(retry_item['word_error_rate']),
                extra_generation_seconds=actual_retry_seconds)
        else:
            report['auto_correction'].update(status='review',
                reason='A nova tentativa não demonstrou melhora suficiente no Parakeet; WAV original mantido.',
                alternative_path=retry['path'],
                regenerated_word_error_rate=(retry_item.get('word_error_rate')
                    if retry_item else None))
        return report
    except Exception as exc:
        if type(exc).__name__ in {'CancelledError', 'ProcessCancelled'}:
            report['auto_correction'].update(status='cancelled', reason=str(exc))
            return report
        report['auto_correction'].update(status='unavailable',
            reason=f'{type(exc).__name__}: {exc}')
        return report
