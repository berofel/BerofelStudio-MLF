"""Validação final de limites BCE no relógio de frames da timeline."""
from __future__ import annotations

import math
import hashlib
import json
from dataclasses import asdict
from .bce.discourse import Dependency, DiscourseGraph


def project_edit_fingerprint(project):
    """Identidade do estado editável sem expor mídia ou transcrição no relatório."""
    state={'fps':project.fps,'width':project.width,'height':project.height,
           'tracks':[asdict(t) for t in project.tracks],
           'clips':[c.as_dict() for c in project.clips],
           'transcripts':project.transcripts,'ai_coverage':project.ai_coverage,
           'markers':project.markers,'timelapse_enabled':project.timelapse_enabled,
           'voice_director':project.voice_director}
    payload=json.dumps(state,sort_keys=True,ensure_ascii=False,default=str,
                       separators=(',',':')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def frame_checked_context_choices(project, choices, words_for_clip):
    """Devolve cópias com limites em frames ou falha antes de qualquer corte.

    O arredondamento nunca pode alcançar uma palavra fora da unidade aprovada.
    A verificação também considera sobreposições criadas pelo arredondamento.
    """
    fps=float(project.fps)
    if not math.isfinite(fps) or fps<=0:raise ValueError('FPS inválido no projeto.')
    checked=[]
    for finding in choices:
        item=dict(finding)
        if not str(item.get('candidate_id','')).startswith(('bce:','duration:')):
            checked.append(item);continue
        clip=project.clip(str(item.get('clip_id','')))
        if clip is None or clip.speed<=0:
            raise ValueError('Bloco contextual ausente ou velocidade inválida.')
        a,b=float(item['a']),float(item['b'])
        if not all(map(math.isfinite,(a,b))) or a<0 or b<=a or b>clip.end-clip.start+1e-7:
            raise ValueError('Intervalo contextual fora da mídia selecionada.')
        start_frame=(clip.timeline_start+a/clip.speed)*fps
        end_frame=(clip.timeline_start+b/clip.speed)*fps
        if item.get('type') in ('silencio','speedup'):
            first=math.ceil(start_frame-1e-7)
            last=math.floor(end_frame+1e-7)
        else:
            first,last=round(start_frame),round(end_frame)
        left=(first/fps-clip.timeline_start)*clip.speed
        right=(last/fps-clip.timeline_start)*clip.speed
        if left<-1e-7 or right>clip.end-clip.start+1e-7 or right-left<.03:
            raise ValueError('Arredondamento para frames saiu da seleção contextual.')
        for word in words_for_clip(clip):
            try:
                start=float(word['source_start'])-clip.start
                end=float(word['source_end'])-clip.start
            except (KeyError,TypeError,ValueError):continue
            if (end>left+1e-7 and start<right-1e-7 and
                    not (end>a+1e-7 and start<b-1e-7)):
                raise ValueError('Arredondamento alcançaria fala fora do trecho aprovado.')
        item['a']=max(0.,left);item['b']=min(clip.end-clip.start,right)
        checked.append(item)
    ordered=sorted(checked,key=lambda f:(str(f.get('clip_id','')),float(f['a'])))
    for left,right in zip(ordered,ordered[1:]):
        if (left.get('clip_id')==right.get('clip_id') and
                float(left['b'])>float(right['a'])+1e-7):
            raise ValueError('Arredondamento criou sugestões sobrepostas.')
    return checked


def validated_review_subset(choices, validate):
    """Keep compatible cuts, validating every addition with the accepted batch."""
    accepted = []
    checked = []
    blocked = []

    def add(batch):
        nonlocal checked
        try:
            normalized = validate([*accepted, *batch])
        except ValueError as exc:
            if len(batch) == 1:
                blocked.append((batch[0], str(exc)))
            else:
                middle = len(batch) // 2
                add(batch[:middle])
                add(batch[middle:])
        else:
            accepted.extend(batch)
            checked = normalized

    if choices:
        add(choices)
    return checked, blocked


def validate_bce_choices(project, choices, findings, *, authorize_review=False):
    """Revalida as remoções reais como conjunto, com aceites por unidade."""
    by_clip = {}
    for item in choices:
        by_clip.setdefault(item['clip_id'], []).append(item)
    for finding in findings:
        guard = finding.get('_bce_review')
        clip = project.clip(finding['clip_id'])
        if not guard or clip is None or clip.id not in by_clip:
            continue
        intervals = (
            (round(1000*(clip.start+item['a'])), round(1000*(clip.start+item['b'])), item)
            for item in by_clip[clip.id]
        )
        units = guard['units']
        removed = set()
        accepted = set()
        tolerance = math.ceil(500*clip.speed/project.fps)+1
        for start,end,item in intervals:
            if any(start < right and end > left for left,right in guard.get('pinned',())):
                raise ValueError('A operação alcançaria um trecho protegido pelo Diretor ou pela análise visual.')
            if any(start < right and end > left for left,right in guard['timing']):
                if not authorize_review and not item.get('requires_individual_review'):
                    raise ValueError('A operação cruza uma pausa de preparação para o desfecho.')
            for index,(left,right,editable) in enumerate(units):
                if start>=right or end<=left:
                    continue
                if index in guard['protected'] or not editable:
                    raise ValueError('A operação alcançaria uma fala protegida pelo Contexto.')
                has_unit_approval = (item.get('bce_unit') == index and
                                     item.get('requires_individual_review'))
                if index in guard['review'] and not (authorize_review or has_unit_approval):
                    raise ValueError('Esta fala exige aprovação individual na análise atual.')
                if item.get('type')!='speedup' and start<=left+tolerance and end>=right-tolerance:
                    removed.add(index)
                    if has_unit_approval:
                        accepted.add(index)
        graph = DiscourseGraph(((),)*len(units), tuple(Dependency(**edge) for edge in guard['edges']))
        for issue in graph.validate_removals(removed):
            if issue.action=='bloquear' or not authorize_review and issue.removed not in accepted:
                raise ValueError(f'A edição separaria falas relacionadas ({issue.edge.relation}).')
