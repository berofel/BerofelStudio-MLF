"""Local direction for a reading. Only settings accepted after listening are reused."""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ..ai_cache import digest
from ..audio_reference import REFERENCE_PREPARATION_VERSION

PUREC = ('qwen3-tts-purec-mixed', 'qwen3-tts-purec-int8')


@dataclass(frozen=True)
class ReadingDirection:
    paragraphs: bool = False
    guide_id: str = ''
    guide_revision: str = ''

    def __post_init__(self):
        if type(self.paragraphs) is not bool:
            raise ValueError('A divisão por parágrafos precisa ser verdadeira ou falsa.')
        if not all(isinstance(value, str) for value in (self.guide_id, self.guide_revision)):
            raise ValueError('Guia de interpretação inválida.')
        identifiers = (self.guide_id, self.guide_revision)
        if any(identifiers) and not all(re.fullmatch('[0-9a-f]{32}', value) for value in identifiers):
            raise ValueError('A guia precisa de perfil e revisão válidos.')


def profile_revision(profile: dict) -> str:
    return digest([REFERENCE_PREPARATION_VERSION, profile['id'], profile['sample_sha256'], profile.get('language'),
                   profile.get('reference_text', ''), profile.get('reference_text_reviewed', False)])


def resolve_guide(manager, direction: ReadingDirection, engine: str, language: str) -> dict:
    if engine not in PUREC:
        raise ValueError('A guia de interpretação separada exige Pure C Turbo ou Equilibrado.')
    try:
        profile = manager.get(direction.guide_id)
    except KeyError as exc:
        raise ValueError('A guia de interpretação foi removida. Escolha outra tomada.') from exc
    if not profile['authorized']:
        raise ValueError('A guia de interpretação precisa ser uma gravação autorizada.')
    if profile['language'] != language:
        raise ValueError('A guia deve estar no idioma selecionado para a locução.')
    if not profile['reference_text_reviewed'] or not profile['reference_text'].strip():
        raise ValueError('Confira e salve a transcrição da janela vocal da guia.')
    if profile_revision(profile) != direction.guide_revision:
        raise ValueError('A guia mudou desde a aprovação. Escolha a nova revisão e ouça novamente.')
    return profile


def _preference_file(manager, profile_id: str, engine: str, language: str) -> Path:
    if not re.fullmatch('[0-9a-f]{32}', profile_id):
        raise ValueError('Perfil de voz inválido.')
    return manager.intelligence / f'{profile_id}.{digest([engine, language])}.reading.json'


def approved_direction(manager, profile: dict, engine: str, language: str) -> ReadingDirection:
    path = _preference_file(manager, profile['id'], engine, language)
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return ReadingDirection()
    if not isinstance(record, dict) or record.get('version') != 1:
        raise ValueError('Preferência de locução incompatível. Aprove uma nova tomada.')
    if record.get('voice_revision') != profile_revision(profile):
        return ReadingDirection()
    try:
        reading = ReadingDirection(**record['direction'])
    except (KeyError, TypeError) as exc:
        raise ValueError('Preferência de locução inválida. Aprove uma nova tomada.') from exc
    if reading.guide_id:
        resolve_guide(manager, reading, engine, language)
    return reading


def remember_direction(manager, request) -> ReadingDirection:
    """Pin what the completed request used, even if UI controls have since changed."""
    profile = manager.get(request.voice_profile_id)
    if (not profile['authorized'] or profile_revision(profile) != request.voice_revision or
            Path(request.voice).resolve() != Path(profile['sample_path']).resolve()):
        raise ValueError('O perfil mudou desde a geração. Gere e confira uma nova tomada.')
    reading = request.direction
    if request.emotion_by_example and not reading.guide_id:
        if request.reference_text.strip() != profile['reference_text'].strip():
            raise ValueError('Salve a transcrição conferida no perfil antes de aprovar essa guia.')
        reading = ReadingDirection(reading.paragraphs, profile['id'], profile_revision(profile))
    if reading.guide_id:
        resolve_guide(manager, reading, request.engine, request.language)
    path = _preference_file(manager, profile['id'], request.engine, request.language)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {'version': 1, 'voice_revision': request.voice_revision, 'direction': asdict(reading)}
    fd, tmp = tempfile.mkstemp(prefix='.locucao-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return reading
