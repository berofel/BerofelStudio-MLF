"""Política de aplicação para intervalos de silêncio/atividade sem fala."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class EditKind(str, Enum):
    KEEP = 'keep'
    CUT = 'cut'
    SPEED_CHANGE = 'speed_change'


@dataclass(frozen=True)
class SilenceAction:
    kind: EditKind
    speed: float | None = None


@dataclass(frozen=True)
class SilenceSettings:
    remove_silence: bool = False
    timelapse_enabled: bool = False


def resolve_silence_action(segment, settings: SilenceSettings) -> SilenceAction:
    """Resolve decisão independente da análise, protegendo fala/contexto."""
    if not settings.remove_silence:
        return SilenceAction(EditKind.KEEP)
    if not bool(segment.get('is_eligible_silence', segment.get('eligible', True))):
        return SilenceAction(EditKind.KEEP)
    if bool(segment.get('is_protected', segment.get('protected', False))):
        return SilenceAction(EditKind.KEEP)
    if settings.timelapse_enabled and bool(segment.get('has_audible_activity',
                                                       segment.get('type') == 'speedup')):
        return SilenceAction(EditKind.SPEED_CHANGE, 2.0)
    return SilenceAction(EditKind.CUT)


def apply_policy_to_finding(finding: dict, settings: SilenceSettings) -> dict | None:
    """Mapeia a evidência de intervalo para ação revisável já suportada pelo editor."""
    if finding.get('type') not in ('silencio', 'speedup'):
        return finding
    decision=resolve_silence_action({
        'is_eligible_silence': True,
        'is_protected': bool(finding.get('protected', False)),
        'has_audible_activity': bool(finding.get('type') == 'speedup'),
    },settings)
    if decision.kind is EditKind.KEEP:return None
    result=dict(finding)
    if decision.kind is EditKind.CUT:
        result['type']='silencio'
        result.pop('speed',None)
        if finding.get('type')=='speedup':
            result['note']=(str(finding.get('note',''))+
                ' A política Time lapse está desligada: o intervalo será recortado se aprovado.')
    else:
        result['type']='speedup';result['speed']=decision.speed
        result['note']=(str(finding.get('note',''))+
            ' Time lapse 2× habilitado; somente este intervalo sem fala será acelerado.')
    return result
