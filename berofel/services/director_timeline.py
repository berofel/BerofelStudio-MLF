"""Persistência privada e execução nativa das propostas do Diretor por Voz."""
from contextlib import contextmanager
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from berofel.core.project import Clip
from berofel.core.transition_placement import place_transition, transition_junctions
from .action_scope import ScopeTarget
from .automatic_cleanup import _sentences, _visual_scan
from .batch_editing import apply_reviewed_cuts, apply_reviewed_speedups
from .bce.duration import _subtract
from .bce.discourse import build_graph
from .bce.engine import Segment
from .bce.visual_events import Span, _merge
from .bce.voice_director import (EDIT_KINDS, Action, Anchor, Junction, Preset, TimelineSlice, current_scene,
    apply_approved, load_occurrences, map_interval, occurrence_records,
    propose_voice, reconcile, restore_occurrence, validate_edit_conflicts)
from .caption_actions import create_auto_captions, create_manual_caption, scoped_cues
from .caption_styles import CAPTION_PRESETS, apply_style
from .context_review import project_edit_fingerprint
from .director_commands import detect_spoken_commands
from .ffmpeg import media_info
from .sequence_duration import apply_sequence_cuts
from .transcript_coverage import words_in_clip

DIRECTOR_MIME='application/x-berofel-director-preset'
TIMELINE_ANCHOR='director:timeline'
_TEMPLATE_FIELDS=('title','text','opacity','volume','scale','pos_x','pos_y','font_size',
                  'font_family','font_color','stroke_color','stroke_width','text_alignment',
                  'fade_in','fade_out','audio_fade_in','audio_fade_out','rotation','keyframes')


def director_folder():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home())/'BerofelStudio'/'director'


def load_presets(folder=None):
    path=(folder or director_folder())/'presets.json'
    if not path.is_file():
        return {}
    document=json.loads(path.read_text(encoding='utf-8'))
    if document.get('version')!=1:
        raise ValueError('Versão da biblioteca de direção incompatível.')
    return document['presets']


def save_presets(records, folder=None):
    folder=folder or director_folder()
    folder.mkdir(parents=True,exist_ok=True)
    temporary=None
    try:
        with NamedTemporaryFile(mode='w',encoding='utf-8',suffix='.tmp',
                                dir=folder,delete=False) as stream:
            temporary=Path(stream.name)
            json.dump({'version':1,'presets':records},stream,ensure_ascii=False)
        temporary.replace(folder/'presets.json')
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def import_asset(source, folder=None):
    source=Path(source)
    destination=(folder or director_folder())/'assets'
    destination.mkdir(parents=True,exist_ok=True)
    key=sha256()
    temporary=None
    try:
        with source.open('rb') as reader, NamedTemporaryFile(dir=destination,delete=False) as writer:
            temporary=Path(writer.name)
            while block:=reader.read(1024*1024):
                key.update(block)
                writer.write(block)
        target=destination/(key.hexdigest()+source.suffix.lower())
        if not target.exists():
            temporary.replace(target)
        return str(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def preset_from_record(preset_id, record, track, *, tracks=()):
    fields=dict(record['preset'])
    actions=[]
    for entry in fields['actions']:
        item=dict(entry)
        name=item.pop('target_track_name','')
        if name:
            matches=[lane for lane in tracks if lane.name==name]
            if len(matches)!=1:
                raise ValueError(f'A faixa “{name}” do preset precisa existir uma vez na sequência.')
            item.update(track_id=matches[0].id,explicit_track=True)
        else:
            item['track_id']=item.get('track_id') or track
        actions.append(Action(**item))
    fields['actions']=tuple(actions)
    return Preset(id=preset_id,**fields)


def template_actions(clips, project):
    first=min(clip.timeline_start for clip in clips)
    kinds={'video':'video','image':'imagem','audio':'som','text':'legenda'}
    for clip in clips:
        if clip.kind not in kinds:
            continue
        details={name:deepcopy(getattr(clip,name)) for name in _TEMPLATE_FIELDS if hasattr(clip,name)}
        details.update(offset=clip.timeline_start-first,start=clip.start,end=clip.end,
                       speed=clip.speed,kind=clip.kind,source_length=clip.source_length,
                       canvas=[project.width,project.height])
        yield {'id':clip.id,'kind':kinds[clip.kind],'track_id':'',
               'asset_id':import_asset(clip.source) if clip.kind!='text' else '',
               'clip_template':details}


def clip_scope(clip):
    return Span(round(clip.start*1000),round(clip.end*1000))


def previous_director_context(clip,clips,cached_words,lookback_ms):
    """Look through contiguous descendants of the same use of the source."""
    scope=clip_scope(clip)
    if not lookback_ms:
        return scope,()
    start_limit=max(0,scope.start_ms-lookback_ms)
    root=clip.director_source_id or clip.id
    parts=[part for part in clips if part.id!=clip.id and part.track_id==clip.track_id
           and part.source==clip.source and (part.director_source_id or part.id)==root]
    current=clip
    cached=[]
    while round(current.start*1000)>start_limit:
        matches=[part for part in parts if abs(part.end-current.start)<.003 and
                 abs(part.timeline_end-current.timeline_start)<.003]
        if len(matches)!=1:
            break
        current=matches[0]
        parts.remove(current)
        cached.extend(word for word in cached_words(current)
                      if float(word['source_end'])*1000>=start_limit)
    return Span(max(start_limit,round(current.start*1000)),scope.end_ms),tuple(cached)


def _retrospective_context(sentences,windows,cues,check):
    windows=_merge(windows)
    if not windows:
        return ()
    command_spans=[cue.span for cue in cues]
    segments=[]
    for words in sentences:
        check()
        start,end=round(words[0].start*1000),round(words[-1].end*1000)
        if start>=end or not any(window.start_ms<=start<end<=window.end_ms for window in windows):
            continue
        span=Span(start,end)
        if any(span.overlaps(command) for command in command_spans):
            continue
        if any(word.probability<.4 for word in words):
            continue
        speakers={word.speaker for word in words if word.speaker is not None}
        if len(speakers)>1:
            continue
        segments.append(Segment(start,end,' '.join(word.text for word in words),
                                speaker=next(iter(speakers),'')))
    segments.sort(key=lambda item:(item.start_ms,item.end_ms))
    context={Span(item.start_ms,item.end_ms) for item in segments}
    graph=build_graph(segments,check)
    for edge in graph.edges:
        first,last=segments[edge.antecedent],segments[edge.dependent]
        if (edge.relation in ('resposta','causa','resultado','contraste') and
                first.start_ms<last.end_ms and any(window.start_ms<=first.start_ms and
                last.end_ms<=window.end_ms for window in windows)):
            # Treat a question and its reply, or a cause and its outcome,
            # as a candidate start rather than dropping the first clause.
            context.discard(Span(last.start_ms,last.end_ms))
            context.add(Span(first.start_ms,last.end_ms))
    return tuple(sorted(context))


def voice_proposals(clip, presets, words, revision, *, speech=(), check=lambda:None,
                    lookback_scope=None, previous_words=()):
    silence=[(clip.start+left['end'],clip.start+right['start'])
             for left,right in zip(speech,speech[1:]) if right['start']-left['end']>=.22]
    presets=tuple(presets)
    sentences=_sentences(words,clip.start,silence)
    cues,spoken,dialogue=detect_spoken_commands(sentences,presets,check)
    scope=lookback_scope or clip_scope(clip)
    if speech:
        dialogue=tuple(part for part in dialogue if any(
            part.start_ms<round((clip.start+span['end'])*1000)
            and part.end_ms>round((clip.start+span['start'])*1000) for span in speech))
    def propose(signals=(),context=(),scene_cuts=()):
        return propose_voice(presets,cues,clip_id=clip.director_source_id or clip.id,
            source_track_id=clip.track_id,scope=scope,
            revision=revision,dialogue=dialogue,signals=signals,context=context,scene_cuts=scene_cuts,
            check_cancel=check)
    proposals=propose()
    retrospective={preset.id for preset in presets if preset.anchor=='anterior'}
    windows=tuple(dict.fromkeys(item.interval for item in proposals if item.preset_id in retrospective))
    scene_presets={preset.id for preset in presets if preset.anchor=='cena_atual'}
    scene_windows=tuple(item.interval for item in proposals if item.preset_id in scene_presets)
    prior=_sentences(previous_words,scope.start_ms/1000,()) if previous_words else []
    context=_retrospective_context((*prior,*sentences),windows,cues,check)
    visual_note=''
    events=()
    scene_cuts=()
    if (windows or scene_windows) and clip.kind=='video' and Path(clip.source).is_file():
        scan=_visual_scan(clip.source,tuple(_merge((*windows,*scene_windows))),check)
        scene_cuts=_scene_boundaries(scan)
        events=tuple(event.span for event in scan.events if event.kind in (
            'mudanca_brusca','mudanca_na_regiao','movimento_atipico','pulso_de_luz'))
        if events:
            visual_note='\nLimites retrospectivos usam indícios de mudança na imagem.'
        elif not scan.coverage or scan.warnings:
            visual_note='\nCobertura visual incompleta. Confira o trecho manualmente.'
    if context or events or scene_cuts:
        proposals=propose(events,context,scene_cuts)
    phrases={cue.id:cue.text for cue in cues}
    return tuple(replace(item,anchor=replace(item.anchor,clip_id=clip.id,
                    source_occurrence=clip.director_source_id or clip.id),
                         cue_key=phrases[item.cue_id],
                         note=f'{item.note}{visual_note if item.preset_id in retrospective else ""}'
                              f'{_context_note(item,context)}'
                              f'\nFala: {spoken[item.cue_id]}')
                 for item in proposals)


def _context_note(proposal,context):
    interval=proposal.interval
    return ('\nAbertura sugerida a partir das falas temporizadas.'
            if interval.end_ms==proposal.anchor.span.start_ms and
            any(span.start_ms==interval.start_ms for span in context) else '')


def _scene_boundaries(scan):
    return tuple(min(event.span.end_ms-1,event.span.start_ms+scan.sample_step_ms)
                 for event in scan.events if event.kind=='mudanca_brusca' and
                 any(part.start_ms<=event.span.start_ms<event.span.end_ms<=part.end_ms
                     for part in scan.coverage))


def manual_scene_proposal(clip,preset,proposal,source_at,check=lambda:None):
    scope=proposal.scope or clip_scope(clip)
    point=min(max(round(source_at*1000),scope.start_ms),scope.end_ms-1)
    cue=Span(point,point+1)
    window,_,_=current_scene(cue,scope,preset)
    boundaries=()
    if clip.kind=='video' and Path(clip.source).is_file():
        boundaries=_scene_boundaries(_visual_scan(clip.source,(window,),check))
    interval,alternatives,note=current_scene(cue,scope,preset,boundaries)
    return replace(proposal,interval=interval,alternatives=alternatives,note=note)


def attach_junction_choices(project,proposal,*,position=None):
    if proposal.junction_duration_ms is None:
        return proposal
    if position is None:
        try:
            position=director_preview_position(project,proposal,proposal.anchor.span.start_ms/1000)
        except ValueError:
            return replace(proposal,junctions=(),selected_junction=None,
                           note=proposal.note+'\nA fala não está em um ponto disponível na timeline.')
    tracks={action.track_id for action in proposal.actions if action.kind=='transicao'}
    lanes=tracks or {track.id for track in project.tracks if not track.hidden}
    choices=[]
    for lane in sorted(lanes):
        for left,right,margin in transition_junctions(project,lane,position=position,
                                                     radius=proposal.junction_radius_ms/1000):
            distance=abs(right.timeline_start-position)
            choices.append((distance,Junction(left.id,right.id,lane,
                            round(project.fps*right.timeline_start),int(margin*1000+1e-6))))
    choices=tuple(item for _,item in sorted(choices,key=lambda pair:(pair[0],pair[1].frame,
                  pair[1].track_id,pair[1].right_id))[:5])
    condition=('Escolha uma junção existente na revisão.' if choices else
               'Nenhuma junção editável com margem nessa janela. Ajuste a posição ou o raio do preset.')
    return replace(proposal,junctions=choices,selected_junction=None,
                   note='\n'.join(filter(None,(proposal.note,condition))))


def _validated_junction(project,proposal,*,allow_placed=True):
    choice=proposal.selected_junction
    if choice is None:
        raise ValueError('Escolha uma junção existente antes de aplicar.')
    right=project.clip(choice.right_id)
    left=project.clip(choice.left_id)
    if (right is None or left is None or left.track_id!=choice.track_id or
            right.track_id!=choice.track_id or not project.track_is_editable(choice.track_id)):
        raise ValueError('A junção escolhida já não está disponível na faixa.')
    if allow_placed and right.placed_transition.get('left_id')==left.id:
        record=right.placed_transition
        return left,right,float(record['cut_time']),float(record['duration'])
    for earlier,later,margin in transition_junctions(project,choice.track_id,position=right.timeline_start):
        if (earlier.id,later.id)==(left.id,right.id):
            return left,right,right.timeline_start,margin
    raise ValueError('A junção escolhida perdeu a continuidade ou a margem de mídia.')


def _junction_protection(project,item):
    if item.protection is not None:
        return item.protection
    proposal=item.proposal
    left,right,at,margin=_validated_junction(project,proposal)
    incoming=right.placed_transition.get('left_id')==left.id
    start=min(at,right.timeline_start) if incoming else at
    end=min(project.duration,max(at+proposal.junction_duration_ms/1000,start+margin if incoming else at))
    return Span(round(start*1000),round(end*1000))


def saved_occurrences(project):
    return load_occurrences(project.voice_director) if project.voice_director else ()


def reconcile_director(project, proposals, *, preserve_pending=False):
    """Accept small ASR timing shifts only for a unique physical occurrence."""
    previous=saved_occurrences(project)
    existing={item.proposal.id for item in previous}
    claimed={item.id for item in proposals if item.id in existing}
    remapped=[]
    for item in proposals:
        matching=[]
        if item.cue_key and item.id not in existing:
            for occurrence in previous:
                old=occurrence.proposal
                if (old.id in claimed or old.preset_id!=item.preset_id or
                        old.cue_key!=item.cue_key or
                        old.anchor.source_track_id!=item.anchor.source_track_id or
                        (old.anchor.source_occurrence or old.anchor.clip_id)!=
                        (item.anchor.source_occurrence or item.anchor.clip_id)):
                    continue
                a,b=old.anchor.span,item.anchor.span
                if a.overlaps(b) and max(abs(a.start_ms-b.start_ms),abs(a.end_ms-b.end_ms))<=200:
                    matching.append(old.id)
        if len(matching)==1:
            claimed.add(matching[0])
            item=replace(item,id=matching[0])
        remapped.append(item)
    merged=reconcile(previous,remapped)
    keys={item.proposal.id for item in merged}
    roots={_source_key(item) for item in remapped}
    retained=tuple(item for item in previous if item.proposal.id not in keys and
                   (preserve_pending or _source_key(item.proposal) not in roots))
    return (*merged,*retained),tuple(remapped)


def protection_for_clips(project, clips):
    by_id={}
    timeline=[]
    for occurrence in saved_occurrences(project):
        if occurrence.state not in ('aplicado','aprovado','ajustado'):
            continue
        proposal=occurrence.proposal
        span=occurrence.protection or proposal.interval
        if proposal.selected_junction is not None:
            try:
                timeline.append(_junction_protection(project,occurrence))
            except ValueError:
                pass  # The journal can still show an unavailable junction for review.
            if proposal.cue_key and proposal.anchor.clip_id!=TIMELINE_ANCHOR:
                key=proposal.anchor.source_occurrence or proposal.anchor.clip_id
                by_id.setdefault(key,[]).append(proposal.anchor.span)
            continue
        if proposal.anchor.clip_id==TIMELINE_ANCHOR:
            timeline.append(span)
            continue
        windows=by_id.setdefault(proposal.anchor.source_occurrence or proposal.anchor.clip_id,[])
        windows.append(span)
        if proposal.cue_key:
            windows.append(proposal.anchor.span)
    result={}
    for clip in clips:
        bounds=list((*by_id.get(clip.id,()),*by_id.get(clip.director_source_id,())))
        for span in timeline:
            left=max(clip.timeline_start,span.start_ms/1000)
            right=min(clip.timeline_end,span.end_ms/1000)
            a=round(1000*(clip.start+(left-clip.timeline_start)*clip.speed))
            b=round(1000*(clip.start+(right-clip.timeline_start)*clip.speed))
            if b>a:
                bounds.append(Span(a,b))
        if bounds:
            result[clip.id]=tuple(dict.fromkeys(bounds))
    return result


def validate_director_protections(project,findings):
    ids={finding['clip_id'] for finding in findings}
    clips={clip.id:clip for clip in project.clips if clip.id in ids}
    pins=protection_for_clips(project,clips.values())
    for finding in findings:
        cid=finding['clip_id']
        if cid not in pins:
            continue
        clip=clips[cid]
        left=round((clip.start+float(finding['a']))*1000)
        right=round((clip.start+float(finding['b']))*1000)
        if any(left<pin.end_ms and right>pin.start_ms for pin in pins[cid]):
            raise ValueError('A edição cruza um trecho protegido pelo Diretor por Voz.')


def _director_parts(project,anchor):
    fps=project.fps
    if anchor.clip_id==TIMELINE_ANCHOR:
        part=TimelineSlice(anchor,round(fps*anchor.span.start_ms/1000),
                           round(fps*anchor.span.end_ms/1000))
        return ((None,part),)
    root=anchor.source_occurrence or anchor.clip_id
    lineage={clip.id:clip for clip in project.clips
             if clip.kind in ('audio','video') and clip.track_id==anchor.source_track_id
             and (clip.id==anchor.clip_id or (clip.director_source_id or clip.id)==root)}
    end_handles={}
    for owner in project.clips:
        placed=owner.placed_transition
        if not placed:
            continue
        left_id=placed.get('left_id')
        outgoing=next((part for part in project.linked_av_members(left_id) if part.id in lineage),None)
        incoming=next((part for part in project.linked_av_members(owner.id) if part.id in lineage),None)
        if outgoing is None or incoming is None or outgoing.speed!=incoming.speed:
            continue
        nominal=placed.get('before',{}).get(outgoing.id,{}).get('end',outgoing.end)
        seam=outgoing.timeline_start+(nominal-outgoing.start)/outgoing.speed
        # A native transition on an unbroken source adds only handles.
        # Both sides refer to the same frames within the overlap.
        if abs(nominal-incoming.start)<.001 and abs(seam-incoming.timeline_start)<.5/fps:
            end_handles[outgoing.id]=nominal
    parts=[]
    for clip in lineage.values():
        nominal=end_handles.get(clip.id,clip.end)
        scope=Span(round(clip.start*1000),round(nominal*1000))
        first=round(fps*clip.timeline_start)
        last=round(fps*(clip.timeline_start+(nominal-clip.start)/clip.speed))
        if last>first:
            parts.append((clip,TimelineSlice(replace(anchor,span=scope),first,last)))
    return tuple(parts)


def mapped_director_interval(project, proposal, *, removed=()):
    anchor=proposal.anchor
    rows=[row for row in _director_parts(project,anchor) if row[1].anchor.span.overlaps(proposal.interval)]
    parts=[span for _,span in rows]
    matches=[clip for clip,_ in rows if clip is not None]
    windows=tuple(_subtract((proposal.interval,),_merge(removed))) if removed else (proposal.interval,)
    if not windows:
        raise ValueError('O efeito não tem mídia restante após os cortes aprovados.')
    frames=[map_interval(anchor,window,parts) for window in windows]
    if any(left[1]>right[0] for left,right in zip(frames,frames[1:])):
        raise ValueError('Os trechos mantidos se sobrepõem na timeline.')
    return (frames[0][0],frames[-1][1]),tuple(matches)


def _source_key(proposal):
    anchor=proposal.anchor
    return anchor.source_occurrence or anchor.clip_id,anchor.source_track_id


def _applied_removals(occurrences):
    result={}
    for item in occurrences:
        if item.state not in ('aplicado','ajustado'):
            continue
        proposal=item.proposal
        for action in proposal.actions:
            if action.kind=='remover' and action.id in item.approved_actions:
                result.setdefault(_source_key(proposal),[]).append(action.edit_interval(proposal.interval))
    return result


def _tracks_effect(clip,key):
    return (clip.director_occurrence_id or clip.group_id)==key


def _protected_proposal(item):
    proposal=item.proposal
    if item.protection is None:
        return proposal
    anchor=proposal.anchor
    if anchor.clip_id==TIMELINE_ANCHOR:
        anchor=replace(anchor,span=item.protection)
    return replace(proposal,anchor=anchor,interval=item.protection,scope=None)


def occurrence_timeline_span(project,item):
    if item.proposal.selected_junction is not None:
        span=_junction_protection(project,item)
        return span.start_ms/1000,span.end_ms/1000
    proposal=_protected_proposal(item)
    removed=_applied_removals(saved_occurrences(project)).get(_source_key(proposal),())
    bounds,_=mapped_director_interval(project,proposal,removed=removed)
    return tuple(frame/project.fps for frame in bounds)


def director_preview_position(project,proposal,source_seconds):
    source_ms=round(source_seconds*1000)
    parts=[part for _,part in _director_parts(project,proposal.anchor)]
    matches=[part for part in parts if part.anchor.span.start_ms<=source_ms<part.anchor.span.end_ms]
    if len(matches)!=1:
        raise ValueError('O ponto não corresponde a um único trecho disponível.')
    part=matches[0]
    span=part.anchor.span
    ratio=Fraction(source_ms-span.start_ms,span.end_ms-span.start_ms)
    frame=part.first_frame+round(ratio*(part.end_frame-part.first_frame))
    return frame/project.fps


def refresh_saved_proposal(project,item):
    proposal=item.proposal
    removed=_applied_removals(saved_occurrences(project)).get(_source_key(proposal),())
    mapped_director_interval(project,proposal,removed=removed)
    if proposal.cue_key and item.state in ('descartado','em_revisao'):
        mapped_director_interval(project,replace(proposal,interval=proposal.anchor.span,scope=None))
    if proposal.junction_duration_ms is not None:
        if proposal.selected_junction is None:
            proposal=attach_junction_choices(project,proposal)
        else:
            _validated_junction(project,proposal)
    return replace(proposal,revision=project_edit_fingerprint(project))


def restore_director_discard(project,item):
    records=saved_occurrences(project)
    if item not in records:
        raise ValueError('O registro da ocorrência mudou. Abra a lista novamente.')
    restored=restore_occurrence(item,refresh_saved_proposal(project,item))
    result=deepcopy(project)
    result.voice_director=occurrence_records(restored if previous.proposal.id==item.proposal.id else previous
                                              for previous in records)
    return result


def adjust_director_protection(project,item,*,from_group=False,interval=None):
    records=saved_occurrences(project)
    if item not in records:
        raise ValueError('O registro da ocorrência mudou. Abra a lista novamente.')
    if item.state not in ('aplicado','ajustado'):
        raise ValueError('A proteção manual exige uma ocorrência já aplicada.')
    proposal=item.proposal
    if from_group:
        assets=[clip for clip in project.clips if _tracks_effect(clip,proposal.id)]
        if not assets:
            raise ValueError('A ocorrência não possui efeitos na timeline para medir.')
        timeline=(round(min(clip.timeline_start for clip in assets)*project.fps),
                  round(max(clip.timeline_end for clip in assets)*project.fps))
        if proposal.anchor.clip_id==TIMELINE_ANCHOR or proposal.selected_junction is not None:
            interval=Span(*(round(frame*1000/project.fps) for frame in timeline))
        else:
            possible=[part for _,part in _director_parts(project,proposal.anchor)]
            source=[]
            for index,frame in enumerate(timeline):
                matches=[part for part in possible if (part.first_frame<=frame<part.end_frame
                         if index==0 else part.first_frame<frame<=part.end_frame)]
                if len(matches)!=1:
                    raise ValueError('O grupo foi movido para fora da origem ou para um ponto ambíguo.')
                part=matches[0]
                ratio=Fraction(frame-part.first_frame,part.end_frame-part.first_frame)
                span=part.anchor.span
                source.append(span.start_ms+round(ratio*(span.end_ms-span.start_ms)))
            interval=Span(*source)
    if interval is None:
        raise ValueError('Informe o intervalo da proteção.')
    on_timeline=proposal.anchor.clip_id==TIMELINE_ANCHOR or proposal.selected_junction is not None
    if (on_timeline and
            interval.end_ms>round(project.duration*1000)):
        raise ValueError('A proteção está além do fim da timeline.')
    adjusted=replace(item,state='ajustado',protection=interval)
    removed=_applied_removals(records).get(_source_key(proposal),())
    if on_timeline:
        mapped=(round(interval.start_ms*project.fps/1000),round(interval.end_ms*project.fps/1000))
        if mapped[0]>=mapped[1]:
            raise ValueError('A proteção precisa abranger pelo menos um frame.')
    else:
        mapped,_=mapped_director_interval(project,_protected_proposal(adjusted),removed=removed)
    if from_group and mapped!=timeline:
        raise ValueError('As bordas do grupo não correspondem aos mesmos frames da origem.')
    result=deepcopy(project)
    result.voice_director=occurrence_records(adjusted if previous.proposal.id==item.proposal.id else previous
                                              for previous in records)
    return result


def reanchor_director_assets(before, after):
    """Follow surviving source frames after an edit while retaining manual offsets."""
    entries={item.proposal.id:item for item in saved_occurrences(before)
             if item.state in ('aplicado','ajustado')}
    old_clips={clip.id:clip for clip in before.clips}
    old_markers={item['id']:item for item in before.markers if 'id' in item}
    removed=_applied_removals(entries.values())
    shifted={}
    for key,entry in entries.items():
        if (not any(_tracks_effect(clip,key) for clip in after.clips) and
                not any(marker.get('director_occurrence')==key for marker in after.markers)):
            continue
        if entry.proposal.anchor.clip_id==TIMELINE_ANCHOR or entry.proposal.selected_junction is not None:
            offsets=[clip.timeline_start-old_clips[clip.id].timeline_start for clip in after.clips
                     if _tracks_effect(clip,key) and clip.id in old_clips]
            offsets.extend(float(marker['time'])-float(old_markers[marker['id']]['time'])
                           for marker in after.markers if marker.get('director_occurrence')==key
                           and marker.get('id') in old_markers)
            if offsets and max(offsets)-min(offsets)>1e-4:
                raise ValueError('Os efeitos sairiam de sincronia com a proteção da timeline.')
            if offsets and abs(offsets[0])>=.001:
                span=(_junction_protection(before,entry) if entry.proposal.selected_junction is not None
                      else entry.protection or entry.proposal.interval)
                delta=round(1000*offsets[0])
                shifted[key]=Span(span.start_ms+delta,span.end_ms+delta)
            continue
        try:
            proposal=_protected_proposal(entry)
            windows=removed.get(_source_key(proposal),())
            old,_=mapped_director_interval(before,proposal,removed=windows)
        except ValueError:
            continue  # The occurrence already needed review before this edit.
        new,_=mapped_director_interval(after,proposal,removed=windows)
        delta=(new[0]-old[0])/after.fps
        for clip in after.clips:
            previous=old_clips.get(clip.id)
            if not _tracks_effect(clip,key) or previous is None:
                continue
            wanted=previous.timeline_start+delta
            if abs(wanted-clip.timeline_start)>1e-7:
                if wanted<0 or not after.track_is_editable(clip.track_id):
                    raise ValueError('Um efeito do Diretor não pode acompanhar a nova posição.')
                clip.timeline_start=wanted
        for marker in after.markers:
            previous=old_markers.get(marker.get('id'))
            if marker.get('director_occurrence')==key and previous is not None:
                marker['time']=round(max(0.,previous['time']+delta),6)
    if shifted:
        after.voice_director=occurrence_records(
            replace(item,protection=shifted.get(item.proposal.id,item.protection))
            for item in saved_occurrences(after))
    return shifted


def apply_occurrences(project, occurrences, accumulated=None, *, recognized_words=()):
    executor=_TimelineExecutor(project,recognized_words)
    updated=apply_approved(occurrences,executor,revision=project_edit_fingerprint(project))
    if accumulated:
        updated=tuple(replace(item,approved_actions=item.approved_actions |
                              accumulated.get(item.proposal.id,frozenset())) for item in updated)
        executor.save_occurrences(updated)
    return executor.project


class _TimelineExecutor:
    def __init__(self, project, recognized_words=()):
        self.project=deepcopy(project)
        self.mapped={}
        self.parts={}
        self.recognized_words=recognized_words
        self.removed=_applied_removals(saved_occurrences(project))
        self.shifted_protection={}

    @contextmanager
    def transaction(self,revision):
        if revision!=project_edit_fingerprint(self.project):
            raise ValueError('A timeline mudou. Atualize a revisão.')
        yield

    def validate_batch(self, queue):
        project=self.project
        fps=project.fps
        edits=defaultdict(list)
        for occurrence,action in queue:
            proposal=occurrence.proposal
            anchor=proposal.anchor
            if not project.track_is_editable(action.track_id):
                raise ValueError('A faixa de destino está bloqueada ou ausente.')
            if proposal.junction_duration_ms is not None:
                left,right,at,_=_validated_junction(project,proposal,allow_placed=action.kind!='transicao')
                end=min(project.duration,at+proposal.junction_duration_ms/1000)
                self.mapped[proposal.id,action.id]=(None,at,end)
                self.parts[proposal.id]=()
                if action.kind=='transicao':
                    if action.track_id!=right.track_id:
                        raise ValueError('A transição usa uma faixa diferente da junção escolhida.')
                    frame=round(fps*at)
                    lanes={member.track_id for base in (left,right)
                           for member in project.linked_av_members(base.id)}|{action.track_id}
                    for lane in lanes:
                        edits[lane].append((Span(frame,frame+1),action.kind))
                continue
            if anchor.clip_id==TIMELINE_ANCHOR and action.kind not in (
                    'marcador','legenda','imagem','video','efeito','musica','som','animacao','estilo_legenda'):
                raise ValueError('Esta ação exige um bloco de origem na posição escolhida.')
            is_edit=action.kind in EDIT_KINDS
            selected=replace(proposal,interval=action.edit_interval(proposal.interval)) if is_edit else proposal
            removed=self.removed.get(_source_key(proposal),()) if not is_edit else ()
            (left,right),parts=mapped_director_interval(project,selected,removed=removed)
            clip=parts[0] if len(parts)==1 else None
            if action.kind in ('corte','transicao'):
                source_at=selected.interval.start_ms
                candidates=[part for part in parts if clip_scope(part).start_ms<=source_at<
                            clip_scope(part).end_ms]
                clip=candidates[0] if len(candidates)==1 else None
            if clip is None and is_edit:
                raise ValueError('A edição atravessa uma divisão de origem. Ajuste os limites.')
            self.mapped[proposal.id,action.id]=(clip.id if clip else anchor.clip_id,left/fps,right/fps)
            self.parts[proposal.id]=parts
            if clip is not None and not project.can_edit_linked_av(clip.id) and action.kind in (
                    'corte','remover','velocidade','transicao'):
                raise ValueError('Uma faixa vinculada ao clipe está bloqueada.')
            if action.kind in ('imagem','efeito','video','musica','som') and not Path(action.asset_id).is_file():
                raise ValueError('O arquivo do efeito está ausente. Atualize o preset.')
            if action.kind in ('corte','remover','velocidade') and (clip is None or action.track_id!=clip.track_id):
                raise ValueError('A ação de edição precisa usar a faixa da gravação.')
            if action.kind=='ocultar_comando' and (not proposal.isolated_cue or
                                                  action.track_id!=anchor.source_track_id):
                raise ValueError('Só é possível silenciar um comando isolado na faixa da gravação.')
            if action.kind in ('remover','velocidade') and any(
                    item.placed_transition and item.timeline_end>left/fps and
                    (action.kind=='velocidade' or action.close_gap is True or
                     clip.id in item.placed_transition.get('after',{}))
                    for item in project.clips):
                raise ValueError('Essa alteração afetaria uma transição existente.')
            if is_edit:
                for track in {member.track_id for member in project.linked_av_members(clip.id)}|{action.track_id}:
                    edits[track].append((Span(left,right),action.kind))
        validate_edit_conflicts(edits)

    def apply_batch(self, queue):
        project=self.project
        edits=[item for item in queue if item[1].kind in EDIT_KINDS]
        effects=[item for item in queue if item[1].kind not in EDIT_KINDS]
        # Later edits are performed first so native ripple doesn't invalidate
        # earlier boundaries. Transitions need the final junctions.
        edits.sort(key=lambda entry:(entry[1].kind=='transicao',
            -self.mapped[entry[0].proposal.id,entry[1].id][1],entry[1].kind!='corte'))
        saved_project=deepcopy(project) if edits and saved_occurrences(project) else None
        for index,entry in enumerate((*edits,*effects)):
            if index==len(edits) and saved_project is not None:
                self.shifted_protection.update(reanchor_director_assets(saved_project,project))
            occurrence,action=entry
            if edits:
                self.validate_batch((entry,))
            proposal=occurrence.proposal
            clip_id,at,end=self.mapped[proposal.id,action.id]
            clip=project.clip(clip_id)
            if clip is not None:
                clip.director_source_id=clip.director_source_id or clip.id
            group=proposal.id
            if action.clip_template:
                inserted=self._apply_template(action,at,end,group)
                if action.duck_gain is not None:
                    self._duck_music(inserted,proposal,action.duck_gain)
            elif action.kind=='marcador':
                project.add_marker(at,action.asset_id or 'Diretor por Voz')['director_occurrence']=group
            elif action.kind=='proteger':
                continue
            elif action.kind=='ocultar_comando':
                self._mute_command(proposal)
            elif action.kind in ('imagem','efeito','video','musica','som'):
                kind='image' if action.kind=='imagem' or Path(action.asset_id).suffix.lower() in {
                    '.png','.jpg','.jpeg','.webp','.bmp'} else 'audio' if action.kind in ('musica','som') else 'video'
                length=media_info(action.asset_id)[0] if kind!='image' else end-at
                if length<=0:
                    raise ValueError('A duração do recurso não pôde ser lida.')
                inserted=project.add_clip(Clip(action.asset_id,0,min(end-at,length),kind=kind,
                    track_id=action.track_id,timeline_start=at,group_id=group,source_length=length,
                    director_occurrence_id=group))
                if action.duck_gain is not None:
                    self._duck_music(inserted,proposal,action.duck_gain)
            elif action.kind=='legenda' and action.asset_id:
                caption=create_manual_caption(project,action.asset_id,at,end,track_id=action.track_id)
                caption.group_id=group
                caption.director_occurrence_id=group
            elif action.kind=='legenda':
                parts=self.parts[proposal.id]
                if not parts:
                    raise ValueError('Selecione uma gravação com palavras para gerar legendas.')
                scopes=[]
                for source in parts:
                    a=max(source.start,proposal.interval.start_ms/1000)
                    b=min(source.end,proposal.interval.end_ms/1000)
                    left=source.timeline_start+(a-source.start)/source.speed
                    right=source.timeline_start+(b-source.start)/source.speed
                    scopes.append(ScopeTarget(source.id,a,b,left,right,source.track_id))
                transcript=None
                if self.recognized_words:
                    path=str(Path(parts[0].source).resolve())
                    transcript=[{**word,'source':path} for word in self.recognized_words]
                added=create_auto_captions(project,scopes,transcript=transcript,
                                           track_id=action.track_id if action.explicit_track else None)
                if not added and not scoped_cues(project,scopes,transcript=transcript):
                    raise ValueError('Nenhuma palavra temporizada está disponível para este intervalo.')
                for caption in added:
                    caption.group_id=group
                    caption.director_occurrence_id=group
            elif action.kind in ('animacao','estilo_legenda'):
                tolerance=.5/project.fps
                captions=[item for item in project.clips if item.kind=='text' and
                          item.timeline_start>=at-tolerance and item.timeline_end<=end+tolerance and
                          (not action.explicit_track or item.track_id==action.track_id) and
                          project.track_is_editable(item.track_id)]
                if not captions:
                    raise ValueError('Selecione um trecho que contenha legendas editáveis por inteiro.')
                if action.kind=='animacao':
                    if action.asset_id not in ('word','letter'):
                        raise ValueError('Modo de revelação não disponível.')
                    for caption in captions:
                        caption.caption_reveal=action.asset_id
                else:
                    index=next((n for n,preset in enumerate(CAPTION_PRESETS,1)
                                if preset[0]==action.asset_id),None)
                    if index is None:
                        raise ValueError('Estilo de legenda não disponível.')
                    for caption in captions:
                        apply_style(caption,index)
            elif action.kind=='transicao':
                choice=proposal.selected_junction
                junction=(choice.left_id,choice.right_id) if choice is not None else None
                duration=(proposal.junction_duration_ms/1000 if junction is not None
                          else min(10.,end-at))
                place_transition(project,action.track_id,at,duration,
                                 action.asset_id or 'dissolve',junction=junction)
            elif action.kind=='corte':
                ids={member.id for member in project.linked_av_members(clip_id)}
                if len(project.split_at_timeline(ids,at))!=len(ids):
                    raise ValueError('Não há margem para dividir todos os blocos vinculados.')
            elif action.kind in ('remover','velocidade'):
                interval=action.edit_interval(proposal.interval)
                a=interval.start_ms/1000
                b=interval.end_ms/1000
                target=ScopeTarget(clip_id,clip.start,clip.end,clip.timeline_start,clip.timeline_end,clip.track_id)
                finding={'clip_id':clip_id,'a':a-clip.start,'b':b-clip.start}
                if action.kind=='velocidade':
                    finding.update(type='speedup',speed=action.speed)
                    result=apply_reviewed_speedups(project,{clip_id:deepcopy(clip)},[target],[finding])
                    if not result['applied']:
                        raise ValueError('A velocidade não pôde ser aplicada: '+' '.join(result['skipped']))
                else:
                    if not project.can_edit_linked_av(clip_id):
                        raise ValueError('Existe uma faixa vinculada bloqueada.')
                    if action.close_gap is True:
                        apply_sequence_cuts(project,[finding])
                    else:
                        survivors=apply_reviewed_cuts(project,[target],[finding])
                        if action.close_gap is False:
                            self._keep_cut_gap(clip,interval,survivors)
                    self.removed.setdefault(_source_key(proposal),[]).append(interval)
            else:
                raise ValueError('Esta ação ainda não é executável neste editor.')
        if edits and not effects and saved_project is not None:
            self.shifted_protection.update(reanchor_director_assets(saved_project,project))

    def save_occurrences(self, occurrences):
        self.project.voice_director=occurrence_records(replace(item,
            protection=self.shifted_protection.get(item.proposal.id,item.protection))
            for item in occurrences)

    def _keep_cut_gap(self,clip,interval,survivors):
        length=(interval.end_ms-interval.start_ms)/1000/clip.speed
        for target in survivors:
            part=self.project.clip(target.original_id)
            if round(part.start*1000)<interval.end_ms:
                continue
            for member in self.project.linked_av_members(part.id):
                member.timeline_start=round(member.timeline_start+length,6)
                self.project._sync_auto_captions(member)

    def _mute_command(self,proposal):
        from berofel.core.motion import interpolate
        source_cue=replace(proposal,interval=proposal.anchor.span)
        (first,last),parts=mapped_director_interval(self.project,source_cue)
        if not parts:
            raise ValueError('A fala do comando não está disponível.')
        fps=self.project.fps
        targets={}
        for source in parts:
            for clip in self.project.linked_av_members(source.id):
                if clip.include_audio:
                    if not self.project.track_is_editable(clip.track_id):
                        raise ValueError('A faixa de áudio do comando está bloqueada.')
                    targets[clip.id]=clip
        if not targets:
            raise ValueError('O comando não tem áudio ativo para silenciar.')
        for clip in targets.values():
            a=max(0.,first/fps-clip.timeline_start)
            b=min(clip.duration,last/fps-clip.timeline_start)
            if b-a<=.03:
                raise ValueError('A fala não tem margem suficiente para silenciar neste bloco.')
            ramp=min(.012,(b-a)/4.)
            keys=[{'t':at,'value':value} for at,value in
                  ((a,1.),(a+ramp,0.),(b-ramp,0.),(b,1.))]
            existing=clip.keyframes.get('director_mute',[])
            times=sorted({round(point['t'],5) for point in (*existing,*keys)})
            clip.keyframes['director_mute']=[
                {'t':at,'value':min(interpolate(existing,at,1.),interpolate(keys,at,1.)),
                 'easing':'linear'} for at in times]

    def _duck_music(self,music,proposal,gain):
        from math import isfinite
        if music.kind!='audio' or music.keyframes.get('volume'):
            raise ValueError('A redução sob a fala exige música sem curva de volume já editada.')
        speeches=[]
        for source in self.parts[proposal.id]:
            words=self.recognized_words or words_in_clip(self.project,source)
            for word in words:
                try:
                    left,right=float(word['source_start']),float(word['source_end'])
                except (KeyError,ValueError,TypeError):
                    continue
                if not isfinite(left) or not isfinite(right) or right<=left:
                    continue
                first=source.timeline_start+(max(left,source.start)-source.start)/source.speed
                last=source.timeline_start+(min(right,source.end)-source.start)/source.speed
                first=max(0.,first-music.timeline_start)
                last=min(music.duration,last-music.timeline_start)
                if last>first:
                    speeches.append((first,last))
        if not speeches:
            raise ValueError('Transcreva um trecho de fala na gravação selecionada para reduzir a música.')
        intervals=[]
        for left,right in sorted(speeches):
            if intervals and left-intervals[-1][1]<.32:
                intervals[-1]=(intervals[-1][0],max(right,intervals[-1][1]))
            else:
                intervals.append((left,right))
        points={}
        for left,right in intervals:
            for at,scale in ((max(0.,left-.08),1.),(left,gain),(right,gain),
                             (min(music.duration,right+.19),1.)):
                key=round(at,5)
                points[key]=min(scale,points.get(key,1.))
        music.keyframes['volume']=[{'t':at,'value':music.volume*value,'easing':'linear'}
                                   for at,value in sorted(points.items())]

    def _apply_template(self,action,at,end,group):
        from berofel.core.motion import slice_keyframes
        template=action.clip_template
        start=float(template['start'])
        speed=float(template['speed'])
        offset=float(template['offset'])
        duration=min(end-at-offset,(float(template['end'])-start)/speed)
        if duration<=0:
            raise ValueError('O intervalo escolhido é curto demais para este preset.')
        props={key:deepcopy(template[key]) for key in _TEMPLATE_FIELDS if key in template}
        canvas=template.get('canvas')
        if canvas:
            for field,ratio in (('pos_x',self.project.width/canvas[0]),
                                ('pos_y',self.project.height/canvas[1])):
                if field in props:props[field]=round(props[field]*ratio)
                for point in props.get('keyframes',{}).get(field,()):
                    point['value']*=ratio
        if 'keyframes' in props:
            props['keyframes']=slice_keyframes(props['keyframes'],0,duration)
        for first,last in (('fade_in','fade_out'),('audio_fade_in','audio_fade_out')):
            total=props.get(first,0.)+props.get(last,0.)
            if total>duration:
                for field in (first,last):
                    props[field]=props.get(field,0.)*duration/total
        return self.project.add_clip(Clip(action.asset_id,start,start+duration*speed,
            kind=template['kind'],track_id=action.track_id,timeline_start=at+offset,
            speed=speed,source_length=template['source_length'],group_id=group,
            director_occurrence_id=group,**props))
