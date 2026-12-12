"""Deterministic Berofel Script V1 parsing and multivoice synthesis queue.

Dialogues are persisted as versioned JSON in the project model. This module
contains no UI code and never sends a whole script to the TTS engine.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import errno
from itertools import pairwise
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Callable, Iterable, Mapping
import uuid
import wave

from .ai_cache import digest
from .voice_intelligence.text_normalizer import NORMALIZER_VERSION
from .narration_service import (
    NarrationRequest, persistent_folder, generate_narration, prepare_spoken_text,
    _TEXT_CHUNK_CHARS, _split_narration_text, validate_hiss_mode,
)
from .voice_intelligence.delivery import PUREC, ReadingDirection, resolve_guide
from .voice_intelligence.cadence import internal_pause, missing_pause, quiet_edges
from .voice_intelligence.sampling import get_sampling_profile
from .voice_intelligence.pronunciation_dictionary import PronunciationDictionary
from .voice_profiles import VoiceProfileManager
from .process_control import ProcessCancelled

SCRIPT_FORMAT = 'Berofel Script V1'
SCRIPT_SCHEMA_VERSION = 1
MAX_VOICES = 10
DEFAULT_PAUSE_MS = 200
MODEL_ID = 'Qwen/Qwen3-TTS-12Hz-0.6B-Base'
GENERATION_CACHE_SCHEMA = 2
_VOICE_IDS = tuple(f'V{i}' for i in range(1, MAX_VOICES + 1))
_HEADER = re.compile(
    r'^\[(?P<number>\d+)\s*\|\s*(?P<voice>V(?:10|[1-9]))'
    r'(?:\s*\|\s*(?P<name>[^\]\r\n]+))?\]$'
)
_ID = re.compile(r'^[0-9a-f]{32}$')


class ScriptValidationError(ValueError):
    """A script error with stable, user-readable location details."""


@dataclass(frozen=True)
class VoiceAssignment:
    voice_id: str
    profile_id: str
    display_name: str = ''


@dataclass
class DialogueLine:
    id: str
    number: int
    voice_id: str
    text: str
    character_name: str = ''
    status: str = 'pending'
    audio_path: str = ''
    duration: float = 0.0
    clip_id: str = ''
    cache_key: str = ''
    error: str = ''
    generation_seconds: float = 0.0
    model_load_seconds: float = 0.0
    profile_prepare_seconds: float = 0.0
    first_audio_seconds: float = 0.0
    cache_hit: bool = False
    leading_quiet: float = 0.0
    trailing_quiet: float = 0.0
    synthesized_seconds: float = 0.0


@dataclass
class MultiVoiceScript:
    id: str
    title: str
    engine_id: str
    pause_ms: int
    voices: dict[str, dict[str, str]]
    lines: list[DialogueLine]
    timeline_start: float = 0.0
    track_id: str = ''
    schema_version: int = SCRIPT_SCHEMA_VERSION
    format: str = SCRIPT_FORMAT
    checkpoint_path: str = ''
    total_seconds: float = 0.0
    first_audio_ready_seconds: float = 0.0
    profile_preparation_seconds: float = 0.0
    model_load_seconds: float = 0.0
    directions: dict[str, ReadingDirection] = field(default_factory=dict)
    reading_mode: str = 'classic'
    sampling_profile: str = 'steady'
    hiss_mode: str = 'off'

    def gaps_after(self) -> dict[str, float]:
        """Timeline spacing for newly placed clips, in narrative order."""
        ordered = sorted(self.lines, key=lambda line: line.number)
        target = self.pause_ms / 1000.0
        if self.reading_mode == 'classic':
            return {line.id: target for line in ordered}
        gaps = {left.id: missing_pause(target, left.trailing_quiet, right.leading_quiet)
                for left, right in pairwise(ordered)}
        if ordered:
            gaps[ordered[-1].id] = 0.0
        return gaps

    def to_dict(self) -> dict:
        return {
            'schema_version': self.schema_version,
            'format': self.format,
            'id': self.id,
            'title': self.title,
            'engine_id': self.engine_id,
            'reading_mode': self.reading_mode,
            'sampling_profile': self.sampling_profile,
            'hiss_mode': self.hiss_mode,
            'pause_ms': self.pause_ms,
            'timeline_start': self.timeline_start,
            'track_id': self.track_id,
            'checkpoint_path': self.checkpoint_path,
            'total_seconds': self.total_seconds,
            'first_audio_ready_seconds': self.first_audio_ready_seconds,
            'profile_preparation_seconds': self.profile_preparation_seconds,
            'model_load_seconds': self.model_load_seconds,
            'voices': {key: dict(value) for key, value in self.voices.items()},
            'lines': [asdict(line) for line in self.lines],
            'directions': {key: asdict(value) for key, value in self.directions.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> 'MultiVoiceScript':
        if not isinstance(data, Mapping) or data.get('schema_version') != SCRIPT_SCHEMA_VERSION:
            raise ScriptValidationError('Versão do roteiro multivozes não suportada.')
        try:
            script = cls(
                id=str(data['id']), title=str(data.get('title', 'Roteiro')),
                reading_mode=data.get('reading_mode', 'classic'),
                sampling_profile=data.get('sampling_profile', 'steady'),
                hiss_mode=data.get('hiss_mode', 'off'),
                engine_id=str(data['engine_id']), pause_ms=int(data.get('pause_ms', DEFAULT_PAUSE_MS)),
                voices={str(k): dict(v) for k, v in data['voices'].items()},
                lines=[DialogueLine(**line) for line in data['lines']],
                directions={str(key): ReadingDirection(**value)
                            for key, value in dict(data.get('directions', {})).items()},
                timeline_start=float(data.get('timeline_start', 0.0)),
                track_id=str(data.get('track_id', '')), format=str(data.get('format', SCRIPT_FORMAT)),
                checkpoint_path=str(data.get('checkpoint_path', '')),
                total_seconds=float(data.get('total_seconds', 0.0)),
                first_audio_ready_seconds=float(data.get('first_audio_ready_seconds', 0.0)),
                profile_preparation_seconds=float(data.get('profile_preparation_seconds', 0.0)),
                model_load_seconds=float(data.get('model_load_seconds', 0.0)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ScriptValidationError(f'Dados do roteiro inválidos: {exc}') from exc
        validate_script(script)
        return script


def parse_berofel_script(text: str) -> list[DialogueLine]:
    """Parse `[001 | V1]` blocks without an LLM; preserve punctuation/newlines."""
    if not isinstance(text, str) or not text.strip():
        raise ScriptValidationError('Cole ou digite um roteiro Berofel Script V1.')
    lines: list[DialogueLine] = []
    active: tuple[int, str, str, int] | None = None
    body: list[str] = []
    seen: dict[int, int] = {}

    def finish(end_line: int) -> None:
        nonlocal active, body
        if active is None:
            return
        number, voice_id, name, header_line = active
        spoken = '\n'.join(body).strip()
        if not spoken:
            raise ScriptValidationError(
                f'A fala {number:03d} (linha {header_line}) está vazia; adicione o texto antes do próximo cabeçalho.')
        lines.append(DialogueLine(id=uuid.uuid4().hex, number=number,
                                  voice_id=voice_id, text=spoken,
                                  character_name=name))
        active = None
        body = []

    for line_no, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped:
            if active is not None:
                body.append('')
            continue
        if stripped.casefold() == SCRIPT_FORMAT.casefold() and active is None and not lines:
            continue
        if stripped.startswith('['):
            match = _HEADER.fullmatch(stripped)
            if match is None:
                raise ScriptValidationError(
                    f'Cabeçalho inválido na linha {line_no}: {stripped[:100]}')
            finish(line_no)
            number = int(match.group('number'))
            if number <= 0:
                raise ScriptValidationError(f'O número da fala na linha {line_no} precisa ser positivo.')
            if number in seen:
                raise ScriptValidationError(
                    f'Número de fala duplicado {number:03d} nas linhas {seen[number]} e {line_no}.')
            seen[number] = line_no
            active = (number, match.group('voice'), (match.group('name') or '').strip(), line_no)
            continue
        if active is None:
            raise ScriptValidationError(
                f'Texto fora de um bloco de fala na linha {line_no}; use [001 | V1] antes do texto.')
        body.append(raw.rstrip())
    finish(len(text.splitlines()) + 1)
    if not lines:
        raise ScriptValidationError('O roteiro não contém falas.')
    return lines


def validate_assignments(assignments: Mapping[str, VoiceAssignment | Mapping[str, str]],
                         required_voice_ids: Iterable[str]) -> dict[str, dict[str, str]]:
    normalized: dict[str, dict[str, str]] = {}
    for voice_id, value in assignments.items():
        voice_id = str(voice_id).upper()
        if voice_id not in _VOICE_IDS:
            raise ScriptValidationError(f'Identificador de voz inválido: {voice_id}. Use V1 a V10.')
        if isinstance(value, VoiceAssignment):
            record = {'profile_id': value.profile_id, 'display_name': value.display_name}
        elif isinstance(value, Mapping):
            record = {'profile_id': str(value.get('profile_id', '')).strip(),
                      'display_name': str(value.get('display_name', '')).strip()}
        else:
            raise ScriptValidationError(f'A voz {voice_id} não tem um perfil vocal válido.')
        if not record['profile_id']:
            raise ScriptValidationError(f'Selecione um perfil vocal salvo para {voice_id}.')
        normalized[voice_id] = record
    missing = sorted(set(required_voice_ids) - normalized.keys(), key=_voice_order)
    if missing:
        raise ScriptValidationError('Associe um perfil vocal salvo a: ' + ', '.join(missing) + '.')
    if len(normalized) > MAX_VOICES:
        raise ScriptValidationError(f'O máximo é {MAX_VOICES} personagens por roteiro.')
    return normalized


def create_script(text: str, assignments: Mapping[str, VoiceAssignment | Mapping[str, str]],
                  engine_id: str, title: str = 'Roteiro multivozes',
                  pause_ms: int = DEFAULT_PAUSE_MS, script_id: str | None = None,
                  timeline_start: float = 0.0) -> MultiVoiceScript:
    parsed = parse_berofel_script(text)
    voices = validate_assignments(assignments, {line.voice_id for line in parsed})
    script = MultiVoiceScript(
        id=script_id or uuid.uuid4().hex, title=title.strip() or 'Roteiro multivozes',
        engine_id=engine_id, pause_ms=int(pause_ms), voices=voices, lines=parsed,
        timeline_start=max(0.0, float(timeline_start)))
    validate_script(script)
    return script


def validate_script(script: MultiVoiceScript) -> None:
    if script.schema_version != SCRIPT_SCHEMA_VERSION or script.format != SCRIPT_FORMAT:
        raise ScriptValidationError('Formato ou versão de roteiro não suportados.')
    if not _ID.fullmatch(script.id):
        raise ScriptValidationError('ID interno de roteiro inválido.')
    if not script.engine_id:
        raise ScriptValidationError('Selecione o motor de narração.')
    if script.reading_mode not in ('classic', 'continuous', 'guided'):
        raise ScriptValidationError('O modo de leitura do roteiro é inválido.')
    purec = ('qwen3-tts-purec-mixed', 'qwen3-tts-purec-int8')
    if script.reading_mode != 'classic' and script.engine_id not in purec:
        raise ScriptValidationError('A leitura contínua deste roteiro exige Pure C.')
    get_sampling_profile(script.sampling_profile)
    validate_hiss_mode(script.hiss_mode, script.engine_id)
    if script.sampling_profile != 'steady' and script.engine_id not in (*purec, 'qwen3-tts-local'):
        raise ScriptValidationError('O motor selecionado não aceita a amostragem do roteiro.')
    if not 0 <= script.pause_ms <= 60_000:
        raise ScriptValidationError('A pausa entre falas deve ficar entre 0 e 60.000 ms.')
    if script.timeline_start < 0:
        raise ScriptValidationError('A posição inicial da timeline não pode ser negativa.')
    if not script.lines:
        raise ScriptValidationError('O roteiro não contém falas.')
    identifiers: set[str] = set()
    numbers: set[int] = set()
    used_voices: set[str] = set()
    for line in script.lines:
        if not _ID.fullmatch(line.id) or line.id in identifiers:
            raise ScriptValidationError('O roteiro contém IDs de fala ausentes ou duplicados.')
        identifiers.add(line.id)
        if line.number <= 0 or line.number in numbers:
            raise ScriptValidationError(f'Número de fala inválido ou duplicado: {line.number}.')
        numbers.add(line.number)
        if line.voice_id not in _VOICE_IDS:
            raise ScriptValidationError(f'Identificador de voz inválido na fala {line.number:03d}.')
        if not line.text.strip():
            raise ScriptValidationError(f'A fala {line.number:03d} está vazia.')
        if line.status not in {'pending', 'generating', 'generated', 'error'}:
            raise ScriptValidationError(f'Estado inválido na fala {line.number:03d}.')
        if line.status == 'generated' and (not line.audio_path or line.duration <= 0):
            raise ScriptValidationError(f'A fala {line.number:03d} está marcada como pronta sem WAV válido.')
        if not all(isinstance(value, (int, float)) and 0 <= value <= 0.51
                   for value in (line.leading_quiet, line.trailing_quiet)):
            raise ScriptValidationError('A medição de pausa desta fala é inválida.')
        used_voices.add(line.voice_id)
    voices = validate_assignments(script.voices, used_voices)
    script.voices = voices


def group_lines_by_voice(lines: Iterable[DialogueLine]) -> list[tuple[str, list[DialogueLine]]]:
    groups: dict[str, list[DialogueLine]] = {}
    for line in sorted(lines, key=lambda item: item.number):
        groups.setdefault(line.voice_id, []).append(line)
    return [(voice_id, groups[voice_id]) for voice_id in sorted(groups, key=_voice_order)]


def group_script_lines_by_profile(script: MultiVoiceScript) -> list[tuple[str, list[DialogueLine]]]:
    """Batch characters that share a saved voice profile to avoid needless switches."""
    groups: dict[str, list[DialogueLine]] = {}
    for line in sorted(script.lines, key=lambda item: item.number):
        profile_id = script.voices[line.voice_id]['profile_id']
        groups.setdefault(profile_id, []).append(line)
    order = {profile_id: min(_voice_order(line.voice_id) for line in lines)
             for profile_id, lines in groups.items()}
    return [(profile_id, groups[profile_id])
            for profile_id in sorted(groups, key=lambda item: order[item])]


def profile_ids_used_by_script(script: MultiVoiceScript) -> set[str]:
    """Return only profiles needed for actual lines, excluding unused slots."""
    validate_script(script)
    return {script.voices[line.voice_id]['profile_id'] for line in script.lines}


def reorder_lines(script: MultiVoiceScript, ordered_ids: Iterable[str]) -> None:
    ordered = list(ordered_ids)
    by_id = {line.id: line for line in script.lines}
    if len(ordered) != len(by_id) or set(ordered) != set(by_id):
        raise ScriptValidationError('A nova ordem deve conter todas as falas exatamente uma vez.')
    script.lines = [by_id[line_id] for line_id in ordered]
    for number, line in enumerate(script.lines, 1):
        line.number = number


def update_line_text(script: MultiVoiceScript, line_id: str, text: str) -> DialogueLine:
    line = next((item for item in script.lines if item.id == line_id), None)
    clean = str(text or '').strip()
    if line is None:
        raise KeyError(line_id)
    if not clean:
        raise ScriptValidationError(f'A fala {line.number:03d} não pode ficar vazia.')
    line.text = clean
    line.status = 'pending'
    # Keep the approved clip/WAV available until a replacement is generated
    # and committed to the timeline. Its cache key will naturally differ.
    line.error = ''
    return line


def profile_fingerprint(profile: Mapping) -> str:
    sample = Path(str(profile.get('sample_path', '') or '')).expanduser()
    if not sample.is_file():
        raise FileNotFoundError('A gravação de referência do perfil salvo não foi encontrada.')
    hasher = hashlib.sha256()
    with sample.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            hasher.update(chunk)
    return digest({'profile_id': str(profile.get('id', '')),
                   'sample_sha256': hasher.hexdigest(),
                   'reference_text': str(profile.get('reference_text', '')),
                   'model': MODEL_ID})


def script_generation_fingerprint(script: MultiVoiceScript) -> str:
    """Identify synthesis inputs so stale asynchronous results cannot replace edits."""
    used_voice_ids = {line.voice_id for line in script.lines}
    used_profiles = {script.voices[key]['profile_id'] for key in used_voice_ids if key in script.voices}
    return digest({
        'id': script.id,
        'engine': script.engine_id,
        'text_normalizer_version': NORMALIZER_VERSION,
        'pause_ms': script.pause_ms,
        'directions': {key: asdict(value) for key, value in script.directions.items()
                       if key in used_profiles},
        'reading_mode': script.reading_mode,
        'sampling_profile': script.sampling_profile,
        'hiss_mode': script.hiss_mode,
        'voices': {key: dict(script.voices[key])
                   for key in sorted(used_voice_ids) if key in script.voices},
        'lines': [{'id': line.id, 'number': line.number, 'voice_id': line.voice_id,
                   'character_name': line.character_name, 'text': line.text}
                  for line in sorted(script.lines, key=lambda item: item.number)],
    })


def synthesis_cache_key(line: DialogueLine, profile: Mapping, engine_id: str,
                        thread_count: int, engine_fingerprint: str = '',
                        voice_fingerprint: str = '', *, spoken_text: str | None = None,
                        direction: ReadingDirection = ReadingDirection(),
                        reading_mode: str = 'classic', sampling_profile: str = 'steady',
                        hiss_mode: str = 'off') -> str:
    settings = get_sampling_profile(sampling_profile)
    details = {}
    if reading_mode != 'classic' or sampling_profile != 'steady':
        from .audio_reference import REFERENCE_PREPARATION_VERSION
        details = {'reading_mode': reading_mode, 'cadence_version': 1,
                   'sampling_profile': sampling_profile,
                   'reference_prep': REFERENCE_PREPARATION_VERSION}
    if hiss_mode != 'off':
        from .voice_intelligence.hiss import VERSION
        details['hiss'] = [VERSION, hiss_mode]
    temperature = (settings.python_temperature if engine_id == 'qwen3-tts-local' and details
                   else settings.temperature)
    return digest({'schema': GENERATION_CACHE_SCHEMA, **details,
                   'text_normalizer_version': NORMALIZER_VERSION, 'model': MODEL_ID,
                   'text': line.text, 'spoken': spoken_text if spoken_text is not None else line.text,
                   'language': profile.get('language', 'portuguese'),
                   'direction': asdict(direction),
                   'voice': voice_fingerprint or profile_fingerprint(profile),
                   'engine': engine_id,
                   'threads': int(thread_count), 'engine_fingerprint': engine_fingerprint,
                   'sampling': {'temperature': temperature, 'top_k': settings.top_k,
                                'top_p': settings.top_p,
                                'rep_penalty': settings.repetition_penalty}})


def engine_cache_fingerprint(engine_id: str) -> str:
    """Cheap invalidation key for installed runtime/model binaries."""
    if engine_id in ('qwen3-tts-purec-mixed', 'qwen3-tts-purec-int8'):
        from .qwen3_purec_tts import _layout
        exe, model, _paths = _layout()
        candidates = (exe, model / 'config.json', model / 'model.safetensors',
                      model / 'speech_tokenizer' / 'model.safetensors')
    elif engine_id in ('qwen3-tts-native-q4', 'qwen3-tts-native-q4-balanced'):
        from .qwen3_native_tts import _layout
        candidates = _layout()
    elif engine_id == 'qwen3-tts-local':
        from .qwen3_tts_local import model_path, python_path, REQUIRED_MODEL_FILES
        model = model_path()
        candidates = (python_path(), *(model / name for name in REQUIRED_MODEL_FILES))
    else:
        candidates = ()
    identity = []
    for path in candidates:
        try:
            stat = Path(path).stat()
            identity.append((Path(path).name, stat.st_size, stat.st_mtime_ns))
        except OSError:
            identity.append((Path(path).name, None, None))
    return digest({'engine': engine_id, 'runtime': identity})


def _voice_order(voice_id: str) -> int:
    return int(str(voice_id)[1:])


def _wav_measure(path: Path) -> tuple[float, bool]:
    with wave.open(str(path), 'rb') as wav:
        rate, channels, width, frames = (wav.getframerate(), wav.getnchannels(),
                                         wav.getsampwidth(), wav.getnframes())
        if rate < 8_000 or channels < 1 or width not in (1, 2, 3, 4) or frames <= 0:
            raise ValueError('O backend produziu um WAV inválido ou vazio.')
        wav.setpos(frames - 1)
        if len(wav.readframes(1)) != width * channels:
            raise ValueError('O WAV terminou antes do último frame declarado.')
        wav.rewind()
        audible = False
        while not audible:
            block = wav.readframes(65_536)
            if not block:
                break
            if width == 1:
                audible = any(value != 128 for value in block)
            else:
                audible = any(block)
        if not audible:
            raise ValueError('O backend produziu áudio silencioso; a fala não foi marcada como concluída.')
        return frames / rate, audible


def _cached_wav_valid(path: Path) -> tuple[float, bool]:
    try:
        return _wav_measure(path)
    except (OSError, EOFError, wave.Error, ValueError):
        return 0.0, False


def _copy_valid_take(source: Path, target: Path, control=None) -> float:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, suffix='.pending.wav')
    os.close(fd)
    try:
        shutil.copyfile(source, name)
        duration, _ = _wav_measure(Path(name))
        if control:
            control.checkpoint()
        os.replace(name, target)
        return duration
    finally:
        Path(name).unlink(missing_ok=True)


def _publish_take(request: NarrationRequest, result: Mapping, target: Path, control=None) -> float:
    """Atomically publish only a fresh, job-named backend output."""
    source = Path(result['path']).resolve()
    root = persistent_folder(request.project_path).resolve()
    owned = (not result.get('cache_hit') and source.name.startswith(request.title + '_')
             and source.parent == root and source != Path(request.voice).resolve())
    if not owned:
        return _copy_valid_take(source, target, control)
    try:
        duration, _ = _wav_measure(source)
        if control:
            control.checkpoint()
        try:
            os.replace(source, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            return _copy_valid_take(source, target, control)
        return duration
    finally:
        source.unlink(missing_ok=True)


def split_dialogue_text(text: str, max_chars: int = 800) -> list[str]:
    """Split oversized dialogue at sentence/word boundaries, keeping punctuation."""
    clean = str(text or '').strip()
    if len(clean) <= max_chars:
        return [clean] if clean else []
    sentences = re.split(r'(?<=[.!?;:])\s+', clean)
    chunks: list[str] = []
    current = ''
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        while len(sentence) > max_chars:
            cut = sentence.rfind(' ', 0, max_chars + 1)
            if cut <= 0:
                raise ScriptValidationError(
                    f'Um trecho de fala excede {max_chars} caracteres sem espaço para dividir com segurança.')
            part, sentence = sentence[:cut].strip(), sentence[cut:].strip()
            if current:
                chunks.append(current)
                current = ''
            chunks.append(part)
        candidate = f'{current} {sentence}'.strip() if current else sentence
        if len(candidate) > max_chars:
            if current:
                chunks.append(current)
            current = sentence
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _merge_wavs(paths: list[Path], destination: Path, control=None, *,
                texts: list[str] | None = None,
                timeline_gaps: list[float] | None = None) -> float:
    if not paths:
        raise ValueError('Não há partes de áudio para unir.')
    if texts is not None and len(texts) != len(paths):
        raise ValueError('A lista de textos difere das partes da fala.')
    if timeline_gaps is not None and (texts is not None or len(timeline_gaps) != len(paths) - 1
                                      or not all(0 <= gap <= 60 for gap in timeline_gaps)):
        raise ValueError('A lista de pausas não corresponde às emendas da timeline.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(paths[0]), 'rb') as first:
        params = first.getparams()
    fmt = (params.nchannels, params.sampwidth, params.framerate, params.comptype)
    frame_bytes = params.nchannels * params.sampwidth
    silent_frame = (b'\x80' if params.sampwidth == 1 else bytes(params.sampwidth)) * params.nchannels
    fd, name = tempfile.mkstemp(dir=destination.parent, suffix='.pending.wav')
    os.close(fd)
    try:
        with wave.open(name, 'wb') as output:
            output.setparams(params)
            tail = 0.0
            for index, path in enumerate(paths):
                if control:
                    control.checkpoint()
                head, next_tail = quiet_edges(path) if texts is not None else (0.0, 0.0)
                if index:
                    gap = 0.06
                    if timeline_gaps is not None:
                        gap = timeline_gaps[index - 1]
                    elif texts is not None:
                        gap = missing_pause(internal_pause(texts[index - 1]), tail, head)
                    silence_frames = round(params.framerate * gap)
                    for _ in range(0, silence_frames, 32768):
                        count = min(32768, silence_frames - _)
                        output.writeframesraw(silent_frame * count)
                with wave.open(str(path), 'rb') as reader:
                    if (reader.getnchannels(), reader.getsampwidth(), reader.getframerate(),
                            reader.getcomptype()) != fmt:
                        raise ValueError('As partes da fala usam formatos WAV incompatíveis.')
                    remaining = reader.getnframes()
                    if not remaining:
                        raise ValueError('Uma parte WAV está vazia.')
                    while remaining:
                        if control:
                            control.checkpoint()
                        count = min(32768, remaining)
                        block = reader.readframes(count)
                        if len(block) != count * frame_bytes:
                            raise ValueError('Uma parte WAV ficou incompleta e não foi unida.')
                        output.writeframesraw(block)
                        remaining -= count
                tail = next_tail
            duration = output.getnframes() / params.framerate
        if control:
            control.checkpoint()
        os.replace(name, destination)
        return duration
    finally:
        Path(name).unlink(missing_ok=True)


def _write_checkpoint(script: MultiVoiceScript, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.json.pending')
    temp.write_text(json.dumps(script.to_dict(), ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def save_script_checkpoint(script: MultiVoiceScript, project_path: str) -> Path:
    """Persist the current project-authored script as the canonical checkpoint."""
    root = persistent_folder(project_path) / 'roteiros' / script.id
    path = root / 'roteiro.json'
    script.checkpoint_path = str(path)
    _write_checkpoint(script, path)
    return path


def load_script_checkpoint(project_path: str, script_id: str,
                           expected_script: MultiVoiceScript | None = None) -> MultiVoiceScript | None:
    root = persistent_folder(project_path) / 'roteiros' / script_id
    canonical = root / 'roteiro.json'
    candidates = [canonical]
    if expected_script is not None:
        candidates.extend((root / 'runs').glob('*.json'))
    valid: list[tuple[int, Path, MultiVoiceScript]] = []
    expected_fingerprint = (script_generation_fingerprint(expected_script)
                            if expected_script is not None else '')
    for path in candidates:
        try:
            if not path.is_file():
                continue
            checkpoint = MultiVoiceScript.from_dict(
                json.loads(path.read_text(encoding='utf-8')))
            if checkpoint.id != script_id:
                continue
            if (expected_script is not None and
                    script_generation_fingerprint(checkpoint) != expected_fingerprint):
                continue
            valid.append((path.stat().st_mtime_ns, path, checkpoint))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            continue
    restored = None
    if expected_script is not None:
        # Keep project-authored edits such as timeline position, title, and
        # unused profile slots; checkpoints contribute generated-state only.
        import copy
        restored = copy.deepcopy(expected_script)
        for line in restored.lines:
            if line.status != 'generated':
                continue
            saved_audio = Path(line.audio_path) if line.audio_path else None
            if saved_audio is None or not _cached_wav_valid(saved_audio)[1]:
                line.status = 'pending'
                line.audio_path = ''
                line.duration = 0.0
                line.error = 'O WAV salvo não existe ou está inválido; gere esta fala novamente.'
    if not valid:
        return restored
    # Windows filesystems can give the canonical checkpoint and a just-written
    # run checkpoint the same mtime (timestamp resolution varies by volume).
    # In that tie, retain more completed line states so a fresh generation is
    # not silently hidden by the older pending canonical snapshot.
    _modified, path, checkpoint = max(
        valid, key=lambda item: (item[0], sum(line.status == 'generated'
                                             for line in item[2].lines)))
    if expected_script is not None:
        saved_lines = {line.id: line for line in checkpoint.lines}
        for line in restored.lines:
            saved = saved_lines.get(line.id)
            if saved is None:
                continue
            if saved.status == 'generated':
                saved_audio = Path(saved.audio_path) if saved.audio_path else None
                if saved_audio is None or not _cached_wav_valid(saved_audio)[1]:
                    # Keep any still-valid approved audio already in the project
                    # if a newer temporary run points to a damaged WAV.
                    continue
            for attribute in ('status', 'audio_path', 'duration', 'clip_id', 'cache_key',
                              'error', 'generation_seconds', 'model_load_seconds',
                              'profile_prepare_seconds', 'first_audio_seconds', 'cache_hit',
                              'leading_quiet', 'trailing_quiet', 'synthesized_seconds'):
                setattr(line, attribute, getattr(saved, attribute))
            if saved.status == 'generating':
                line.status = 'pending'
                line.error = 'A fila foi interrompida; retome o roteiro para continuar.'
        restored.total_seconds = checkpoint.total_seconds
        restored.first_audio_ready_seconds = checkpoint.first_audio_ready_seconds
        restored.profile_preparation_seconds = checkpoint.profile_preparation_seconds
        restored.model_load_seconds = checkpoint.model_load_seconds
        restored.checkpoint_path = str(canonical)
        return restored
    checkpoint.checkpoint_path = str(path)
    return checkpoint


def _generate_spoken_turn(request, *, control=None, stage=None):
    return generate_narration(request, control=control, stage=stage, _prepared_text=True)


def generate_script_audio(script: MultiVoiceScript, profiles: Mapping[str, Mapping],
                          project_path: str, control=None,
                          progress: Callable[[int, int], None] | None = None,
                          stage: Callable[[str], None] | None = None,
                          generator: Callable | None = None,
                          engine_fingerprint: str = '',
                          checkpoint_path: str | None = None) -> MultiVoiceScript:
    """Generate one independent WAV per line, grouped by voice, serially.

    The Pure C serving API pins a clone embedding at server startup. Lines in a
    voice group therefore share its warmed server; switching to the next voice
    may reload its model. Native Q4 prepares all missing profile embeddings
    before synthesis, then keeps one warmed worker across voice groups.
    """
    validate_script(script)
    if generator is None:
        generator = _generate_spoken_turn
    if script.reading_mode == 'guided':
        from .qwen3_purec_tts import supports_emotion_by_example
        if not supports_emotion_by_example():
            raise ScriptValidationError('Esta instalação Pure C não disponibiliza a guia de interpretação por áudio.')
    configured: dict[str, Mapping] = {}
    used_voice_ids = {line.voice_id for line in script.lines}
    for voice_id, assignment in script.voices.items():
        if voice_id not in used_voice_ids:
            continue
        profile = profiles.get(assignment['profile_id'])
        if profile is None:
            raise ScriptValidationError(f'O perfil associado a {voice_id} não está disponível.')
        if not profile.get('authorized'):
            raise PermissionError(f'O perfil de {voice_id} precisa ter autorização de clonagem registrada.')
        if not Path(str(profile.get('sample_path', ''))).is_file():
            raise FileNotFoundError(f'A gravação do perfil de {voice_id} não foi encontrada.')
        if str(profile.get('id', '')) != assignment['profile_id']:
            raise ScriptValidationError(f'O perfil de voz atribuído a {voice_id} não corresponde à seleção salva.')
        if script.reading_mode == 'guided':
            direction = script.directions.get(assignment['profile_id'], ReadingDirection())
            if direction.guide_id:
                resolve_guide(VoiceProfileManager(), direction, script.engine_id,
                              str(profile.get('language', 'portuguese')))
            elif (profile.get('reference_text_reviewed') is not True
                  or not str(profile.get('reference_text') or '').strip()):
                raise ScriptValidationError(f'Confira a transcrição da janela de referência de {voice_id} para usar a guia.')
        if (script.engine_id=='qwen3-tts-local' and
                str(profile.get('language','portuguese'))=='portuguese' and
                not profile.get('reference_text_reviewed',False)):
            raise ValueError(
                f'A transcrição PT-BR do perfil de {voice_id} ainda não foi confirmada. '
                'Revise e salve o perfil na aba Narração antes de iniciar o roteiro.')
        configured[voice_id] = profile
    voice_fingerprints = {profile_id: profile_fingerprint(profile)
                          for profile_id, profile in {
                              script.voices[voice_id]['profile_id']: profile
                              for voice_id, profile in configured.items()}.items()}
    engine_fingerprint = engine_fingerprint or engine_cache_fingerprint(script.engine_id)

    output_root = persistent_folder(project_path) / 'roteiros' / script.id
    output_root.mkdir(parents=True, exist_ok=True)
    canonical_checkpoint = output_root / 'roteiro.json'
    selected_checkpoint = Path(checkpoint_path) if checkpoint_path else canonical_checkpoint
    try:
        selected_checkpoint.resolve().relative_to(output_root.resolve())
    except ValueError as exc:
        raise ValueError('O checkpoint do roteiro precisa ficar na pasta privada do próprio roteiro.') from exc
    script.checkpoint_path = str(selected_checkpoint)
    _write_checkpoint(script, Path(script.checkpoint_path))
    total = len(script.lines)
    started = time.perf_counter()
    script.total_seconds = 0.0
    script.first_audio_ready_seconds = 0.0
    script.profile_preparation_seconds = 0.0
    script.model_load_seconds = 0.0
    profile_preparation_total = 0.0
    model_load_total = 0.0
    done = 0
    by_id = {line.id: line for line in script.lines}
    original_order = [line.id for line in sorted(script.lines, key=lambda item: item.number)]
    if script.engine_id in ('qwen3-tts-native-q4', 'qwen3-tts-native-q4-balanced'):
        pending_profile_ids = {
            script.voices[line.voice_id]['profile_id'] for line in script.lines
            if line.status != 'generated' or not line.audio_path or
            not _cached_wav_valid(Path(line.audio_path))[1]
        }
        if pending_profile_ids:
            from .qwen3_native_tts import prepare_native_voice_profiles
            profiles_to_prepare = [configured[voice_id] for voice_id in
                                   sorted(configured, key=_voice_order)
                                   if script.voices[voice_id]['profile_id'] in pending_profile_ids]
            preparation = prepare_native_voice_profiles(
                profiles_to_prepare, engine=script.engine_id, control=control,
                stage=stage)
            script.profile_preparation_seconds = float(
                preparation['profile_prepare_seconds'])
            script.model_load_seconds = float(preparation['model_load_seconds'])
            profile_preparation_total = script.profile_preparation_seconds
            model_load_total = script.model_load_seconds
            _write_checkpoint(script, Path(script.checkpoint_path))
    for profile_id, voice_lines in group_script_lines_by_profile(script):
        voice_ids = sorted({line.voice_id for line in voice_lines}, key=_voice_order)
        if stage:
            stage(f'Lote {"/".join(voice_ids)} · {len(voice_lines)} fala(s)')
        voice_id = voice_ids[0]
        profile = configured[voice_id]
        assignment = script.voices[voice_id]
        if assignment['profile_id'] != profile_id:
            raise ScriptValidationError(f'O lote de voz associado a {voice_id} está inconsistente.')
        if str(profile.get('id', '')) != assignment['profile_id']:
            # Profile managers return IDs, but reject stale/mismatched maps instead
            # of silently generating with a similarly named voice.
            raise ScriptValidationError(f'O perfil de voz atribuído a {voice_id} não corresponde à seleção salva.')
        direction = script.directions.get(profile_id, ReadingDirection())
        language = str(profile.get('language', 'portuguese'))
        if direction.guide_id:
            resolve_guide(VoiceProfileManager(), direction, script.engine_id, language)
        own_guide = script.reading_mode == 'guided' and not direction.guide_id
        use_transcript = own_guide or script.engine_id not in PUREC
        cache_options = {'direction': direction, 'reading_mode': script.reading_mode,
                         'sampling_profile': script.sampling_profile,
                         'hiss_mode': script.hiss_mode}
        pronunciation_entries = (PronunciationDictionary(profile['sample_path']).load()
                                 if language == 'portuguese' else [])
        for line in voice_lines:
            if control:
                control.checkpoint()
            line.status = 'generating'
            line.error = ''
            line.generation_seconds = line.synthesized_seconds = 0.0
            line.model_load_seconds = line.profile_prepare_seconds = line.first_audio_seconds = 0.0
            thread_count = 6 if script.engine_id in ('qwen3-tts-purec-mixed',
                                                       'qwen3-tts-purec-int8') else 0
            spoken, _ = prepare_spoken_text(
                line.text, profile['sample_path'], language, pronunciation_entries)
            cache_key = synthesis_cache_key(line, profile, script.engine_id,
                                            thread_count or 6, engine_fingerprint,
                                            voice_fingerprints[assignment['profile_id']],
                                            spoken_text=spoken, **cache_options)
            target = output_root / f'{line.id}_{cache_key}.wav'
            duration, valid = _cached_wav_valid(target)
            line.cache_hit = valid
            if not valid:
                # Different character slots can intentionally share one saved
                # voice. Reuse a matching synthesis, but copy it to this line's
                # own WAV so timeline blocks remain independently addressable.
                for cached_path in output_root.glob(f'*_{cache_key}.wav'):
                    if cached_path == target:
                        continue
                    cached_duration, cached_valid = _cached_wav_valid(cached_path)
                    if not cached_valid:
                        continue
                    temp = target.with_suffix('.pending.wav')
                    try:
                        shutil.copyfile(cached_path, temp)
                        duration, valid = _cached_wav_valid(temp)
                        if valid:
                            os.replace(temp, target)
                            line.cache_hit = True
                            break
                    finally:
                        temp.unlink(missing_ok=True)
            if not valid:
                target.unlink(missing_ok=True)
                segments = (_split_narration_text(
                    spoken, _TEXT_CHUNK_CHARS[script.engine_id],
                    paragraphs=direction.paragraphs,
                    portuguese=(language == 'portuguese' and script.reading_mode != 'classic'))
                    if direction.paragraphs or script.reading_mode != 'classic'
                    else split_dialogue_text(spoken))
                chunk_root = output_root / 'chunks'
                chunk_root.mkdir(parents=True, exist_ok=True)
                chunk_paths: list[Path] = []
                all_chunk_hits = True
                line.generation_seconds = 0.0
                line.model_load_seconds = 0.0
                line.profile_prepare_seconds = 0.0
                line.first_audio_seconds = 0.0
                try:
                    for chunk_index, chunk_text in enumerate(segments, 1):
                        if control:
                            control.checkpoint()
                        segment_line = DialogueLine(id=line.id, number=line.number,
                                                    voice_id=line.voice_id, text=chunk_text)
                        segment_key = synthesis_cache_key(
                            segment_line, profile, script.engine_id, thread_count or 6,
                            engine_fingerprint, voice_fingerprints[assignment['profile_id']],
                            spoken_text=chunk_text, **cache_options)
                        segment_path = chunk_root / f'{line.id}_{segment_key[:16]}.wav'
                        _segment_duration, segment_valid = _cached_wav_valid(segment_path)
                        if not segment_valid:
                            all_chunk_hits = False
                            segment_path.unlink(missing_ok=True)
                            if stage and len(segments) > 1:
                                stage(f'Fala {line.number:03d} · parte {chunk_index}/{len(segments)}')
                            request = NarrationRequest(
                                text=chunk_text, voice=str(profile['sample_path']),
                                language=str(profile.get('language', 'portuguese')),
                                consent=True, project_path=project_path,
                                title=f'{script.id[:8]}_{line.number:04d}_{line.id[:8]}_p{chunk_index:03d}',
                                engine=script.engine_id,
                                reference_text=(str(profile.get('reference_text', '') or '')
                                    if use_transcript else ''),
                                reference_text_reviewed=(bool(profile.get(
                                    'reference_text_reviewed',False))
                                    if use_transcript else False),
                                thread_count=(6 if script.engine_id in ('qwen3-tts-purec-mixed',
                                                                         'qwen3-tts-purec-int8') else None),
                                direction=direction,
                                sampling_profile=script.sampling_profile,
                                hiss_mode=script.hiss_mode,
                                emotion_by_example=bool(own_guide))
                            result = generator(request, control=control, stage=stage)
                            line.generation_seconds += max(0.0, float(result.get('generation_seconds', 0.0) or 0.0))
                            model_load_seconds = max(0.0, float(result.get('model_load_seconds', 0.0) or 0.0))
                            profile_prepare_seconds = max(0.0, float(result.get('profile_prepare_seconds', 0.0) or 0.0))
                            line.model_load_seconds += model_load_seconds
                            line.profile_prepare_seconds += profile_prepare_seconds
                            model_load_total += model_load_seconds
                            profile_preparation_total += profile_prepare_seconds
                            script.model_load_seconds = model_load_total
                            script.profile_preparation_seconds = profile_preparation_total
                            first_audio = float(result.get('first_audio_chunk_seconds',
                                                           result.get('first_audio_seconds', 0.0)) or 0.0)
                            if line.first_audio_seconds <= 0 and first_audio > 0:
                                line.first_audio_seconds = first_audio
                            published_duration = _publish_take(request, result, segment_path, control)
                            if not result.get('cache_hit'):
                                line.synthesized_seconds += published_duration
                        chunk_paths.append(segment_path)
                        _write_checkpoint(script, Path(script.checkpoint_path))
                    line.cache_hit = all_chunk_hits
                    if len(chunk_paths) == 1:
                        shutil.copyfile(chunk_paths[0], target)
                    else:
                        _merge_wavs(chunk_paths, target, control=control,
                                    texts=segments if script.reading_mode != 'classic' else None)
                    duration, valid = _cached_wav_valid(target)
                    if not valid:
                        raise ValueError(f'A fala {line.number:03d} falhou na validação após unir as partes.')
                except Exception as exc:
                    line.status = 'pending' if control and control.cancelled else 'error'
                    line.error = str(exc)[:1000]
                    _write_checkpoint(script, Path(script.checkpoint_path))
                    raise
            line.status = 'generated'
            line.audio_path = str(target)
            line.duration = duration
            if script.reading_mode != 'classic':
                line.leading_quiet, line.trailing_quiet = quiet_edges(Path(line.audio_path))
            line.cache_key = cache_key
            line.error = ''
            done += 1
            if script.first_audio_ready_seconds <= 0:
                script.first_audio_ready_seconds = time.perf_counter() - started
            if progress:
                progress(done, total)
            _write_checkpoint(script, Path(script.checkpoint_path))
    script.lines = [by_id[line_id] for line_id in original_order]
    script.total_seconds = time.perf_counter() - started
    script.profile_preparation_seconds = profile_preparation_total
    script.model_load_seconds = model_load_total
    validate_script(script)
    _write_checkpoint(script, Path(script.checkpoint_path))
    return script

