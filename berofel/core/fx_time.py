"""Piecewise ramps through the existing clip/source-time model."""
from copy import deepcopy
from dataclasses import replace

from .motion import retime_keyframes, slice_keyframes
from .project import new_id

CURVES=('linear','smooth','ease-in','ease-out')


def _ramp_speed(start,end,progress,curve):
    if curve=='smooth':
        progress=progress*progress*(3-2*progress)
    elif curve=='ease-in':
        progress*=progress
    elif curve=='ease-out':
        progress=1-(1-progress)**2
    return start+(end-start)*progress


def speed_ramp(project, clip_id, first_speed, last_speed, sections=6, curve='smooth'):
    """Validate and edit a disposable project. Every surviving source frame is
    covered by one section, with identical bounds and rates for linked A/V."""
    if (not .25<=first_speed<=10 or not .25<=last_speed<=10 or
            curve not in CURVES or not 2<=sections<=12):
        raise ValueError('A rampa aceita velocidades de 0,25× a 10× e de 2 a 12 etapas.')
    clip=project.clip(clip_id)
    members=project.linked_av_members(clip_id)
    if not members or not clip or not all(project.track_is_editable(c.track_id) for c in members):
        raise ValueError('Escolha um vídeo ou áudio em faixas editáveis.')
    if any(member.reverse_time for member in members):
        raise ValueError('Desative a reversão antes de aplicar a rampa.')
    member_ids={member.id for member in members}
    if clip.group_id and any(c.group_id==clip.group_id and c.id not in member_ids
                            for c in project.clips):
        raise ValueError('A rampa requer um clipe isolado ou um par de áudio e vídeo vinculado.')
    if any(owner.id in member_ids or record.get('left_id') in member_ids
           for owner in project.clips if (record:=owner.placed_transition)):
        raise ValueError('Remova a transição existente na borda antes de aplicar a rampa.')
    rates=[_ramp_speed(first_speed,last_speed,(index+.5)/sections,curve)
           for index in range(sections)]
    source_span=clip.end-clip.start
    dt=source_span/sum(rates)
    frame_time=max(1/project.fps,.035)
    if dt<2*frame_time or source_span<=0:
        raise ValueError('Reduza a quantidade de etapas. Cada etapa precisa de pelo menos dois quadros.')
    boundaries=[clip.start]
    for rate in rates:
        boundaries.append(boundaries[-1]+rate*dt)
    boundaries[-1]=clip.end
    captions=[c for c in project.clips if c.caption_anchor_clip_id in member_ids]
    if any(not project.track_is_editable(c.track_id) for c in captions):
        raise ValueError('Uma legenda vinculada está em uma faixa bloqueada.')
    # Protect existing spoken words and manually revised captions at section
    # boundaries. The normal caption repartitioning can then preserve the text.
    protected=[]
    for cue in captions:
        if cue.text!=cue.caption_generated_text or not cue.caption_words:
            if cue.caption_source_start is not None and cue.caption_source_end is not None:
                protected.append((float(cue.caption_source_start),float(cue.caption_source_end)))
        else:
            protected.extend((float(word['source_start']),float(word['source_end']))
                             for word in cue.caption_words)
    if any(a+.005<boundary<b-.005 for a,b in protected for boundary in boundaries[1:-1]):
        raise ValueError('Uma etapa cairia dentro de uma palavra ou legenda revisada. Altere o número de etapas.')
    new_start,new_end=clip.timeline_start,clip.timeline_start+sections*dt
    caption_ids={caption.id for caption in captions}
    affected_tracks={member.track_id for member in members}
    for other in project.clips:
        if other.id in member_ids or other.id in caption_ids:
            continue
        if other.track_id in affected_tracks and (
                other.timeline_start<new_end-1e-7 and other.timeline_end>new_start+1e-7):
            raise ValueError('A rampa criaria sobreposição. Libere espaço na faixa.')
        if other.kind=='text' and other.timeline_start<max(new_end,clip.timeline_end) and other.timeline_end>new_start:
            raise ValueError('Há uma legenda sobreposta sem vínculo com o clipe.')
    groups=[new_id() if len(members)>1 else '' for _ in rates]
    by_id={}
    for member in members:
        pieces=[]
        for index,rate in enumerate(rates):
            start,end=boundaries[index:index+2]
            local_start=(start-member.start)/member.speed
            local_end=(end-member.start)/member.speed
            points=slice_keyframes(member.keyframes,max(0,local_start),local_end)
            pieces.append(replace(member,id=new_id(),start=start,end=end,speed=rate,
                timeline_start=new_start+index*dt,keyframes=retime_keyframes(points,member.speed/rate),
                fx=deepcopy(member.fx),group_id=groups[index],
                fade_in=min(member.fade_in,dt) if not index else 0.,
                audio_fade_in=min(member.audio_fade_in,dt) if not index else 0.,
                fade_out=min(member.fade_out,dt) if index==sections-1 else 0.,
                audio_fade_out=min(member.audio_fade_out,dt) if index==sections-1 else 0.))
        by_id[member.id]=pieces
    project.clips[:]=[piece for existing in project.clips
                      for piece in by_id.get(existing.id,[existing])]
    for original_id,pieces in by_id.items():
        project._reanchor_auto_captions(original_id,pieces)
    return [piece.id for piece in by_id[clip_id]]
