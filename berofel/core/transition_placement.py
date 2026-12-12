"""Placement of timeline transitions on a copy of the current project."""
from copy import deepcopy
import math

from .editing import TRANSITION_STYLES
from .fx import REGISTRY

_FIELDS = ('timeline_start', 'start', 'end', 'fade_in', 'audio_fade_in', 'audio_fade_out',
           'keyframes', 'stack_order')


def _state(clip):
    return {field: deepcopy(getattr(clip, field)) for field in _FIELDS}


def _remove_placement(project, owner):
    record = owner.placed_transition
    if not record:
        raise ValueError('A transição já foi removida.')
    for clip_id, expected in record.get('after',{}).items():
        clip = project.clip(clip_id)
        if (clip is None or not project.track_is_editable(clip.track_id)
                or any(getattr(clip,field)!=value for field,value in expected.items())):
            raise ValueError('Os blocos da transição mudaram. Use Desfazer para preservar essas edições.')
    for clip_id, previous in record.get('before',{}).items():
        clip = project.clip(clip_id)
        for field, value in previous.items():
            setattr(clip, field, deepcopy(value))
        project._sync_auto_captions(clip)
    owner.placed_transition = {}


def _clip_members(project,clip):
    return project.linked_av_members(clip.id) if clip.kind=='video' else [clip]


def _junction_margin(project,left,right):
    members=(*_clip_members(project,left),*_clip_members(project,right))
    if any(not project.track_is_editable(clip.track_id) for clip in members):
        return 0.,0.
    known=max(left.end,left.source_length)
    if left.source==right.source:
        known=max(known,right.end,right.source_length)
    geometric=min(left.duration*.45,right.duration*.45)
    forward=geometric if left.kind=='image' else (known-left.end)/left.speed
    backward=geometric if right.kind=='image' else right.start/right.speed
    return min(geometric,forward),min(geometric,backward)


def transition_junctions(project,track_id,*,position=None,radius=.002):
    """Return only touching, editable pairs with verified source handles."""
    if not project.track_is_editable(track_id):
        return ()
    clips=sorted((clip for clip in project.clips if clip.track_id==track_id
                  and clip.kind in ('video','image')),key=lambda clip:clip.timeline_start)
    touched={key for clip in project.clips for key in clip.placed_transition.get('before',{})}
    pairs=[]
    for left,right in zip(clips,clips[1:]):
        if position is not None and abs(right.timeline_start-position)>radius:
            continue
        if (abs(left.timeline_end-right.timeline_start)>.002 or
                left.id in touched or right.id in touched):
            continue
        margin=max(_junction_margin(project,left,right))
        if margin>=.05:
            pairs.append((left,right,margin))
    return tuple(pairs)


def place_transition(project, track_id, at, duration, style, *, owner_id='', snap=.12,junction=None):
    """Split at a drop point when necessary, then apply the native transition.

    The caller supplies a disposable project copy and publishes it only on success.
    """
    preset = REGISTRY.get(style)
    native = preset is not None and preset.category=='transition'
    if ((style not in TRANSITION_STYLES and not native) or not math.isfinite(at)
            or not math.isfinite(duration) or duration < .05
            or not project.track_is_editable(track_id)):
        raise ValueError('Escolha uma faixa de vídeo editável e uma duração válida.')
    if owner_id:
        owner = project.clip(owner_id)
        if owner is None:
            raise ValueError('A transição original já não está disponível.')
        _remove_placement(project, owner)

    clips = sorted((clip for clip in project.clips if clip.track_id == track_id
                    and clip.kind in ('video', 'image')), key=lambda clip: clip.timeline_start)
    junctions = [(abs(right.timeline_start-at), left, right)
                 for left, right in zip(clips, clips[1:])
                 if abs(left.timeline_end-right.timeline_start) <= .002
                 and abs(right.timeline_start-at) <= snap]
    if native:
        eligible = [pair for pair in junctions if junction is None or
                    (pair[1].id,pair[2].id)==junction]
        if not eligible:
            raise ValueError('Solte junto ao corte entre dois clipes visuais adjacentes.')
        _, left, right = min(eligible,key=lambda pair:pair[0])
        if right.placed_transition:
            raise ValueError('Já há uma transição nessa junção.')
        if preset.operation!='cut':
            fps=max(1,project.fps)
            frames=min(int(right.duration*fps+1e-6),round(duration*fps))
            if left.duration<1/fps-1e-6 or frames<2:
                raise ValueError('A transição precisa de um quadro de saída e ao menos dois de entrada.')
            right.placed_transition={
                'version':preset.version, 'style':style, 'left_id':left.id,
                'cut_time':right.timeline_start, 'duration':frames/fps,
            }
        return right.id
    interior = not junctions
    if junction is not None:
        selected=next(((left,right,margin) for left,right,margin in
                       transition_junctions(project,track_id,position=at)
                       if (left.id,right.id)==junction),None)
        if selected is None:
            raise ValueError('A junção escolhida já não possui margem ou os blocos mudaram.')
        left,right,margin=selected
        duration=min(duration,margin)
        interior=False
    elif junctions:
        _, left, right = min(junctions, key=lambda entry: entry[0])
    else:
        containing = [clip for clip in clips
                      if clip.timeline_start+.05 < at < clip.timeline_end-.05]
        if len(containing) != 1:
            raise ValueError('Solte sobre um bloco visual ou sobre uma junção entre blocos.')
        original = containing[0]
        if original.placed_transition or any(original.id in clip.placed_transition.get('after',{})
                                             for clip in clips):
            raise ValueError('Mova a transição existente antes de criar outra nesse bloco.')
        members = project.linked_av_members(original.id)
        if not project.can_edit_linked_av(original.id):
            raise ValueError('Desbloqueie as faixas vinculadas para cortar o bloco.')
        if len(project.split_at_timeline({clip.id for clip in members}, at)) != len(members):
            raise ValueError('O corte está perto demais da borda do bloco.')
        pieces = [clip for clip in project.clips if clip.track_id == track_id
                  and clip.source == original.source and clip.kind == original.kind]
        left = next((clip for clip in pieces if abs(clip.timeline_end-at) < 1e-5
                     and abs(clip.start-original.start) < 1e-5),None)
        right = next((clip for clip in pieces if abs(clip.timeline_start-at) < 1e-5
                      and abs(clip.end-original.end) < 1e-5),None)
        if left is None or right is None:
            raise ValueError('Não foi possível localizar as duas partes do corte.')

    pair = {left.id, right.id}
    if any(pair.intersection(clip.placed_transition.get('after',{})) for clip in project.clips):
        raise ValueError('Já existe uma transição em um desses blocos.')
    before = {clip.id: _state(clip) for clip in project.clips}
    if junction is not None:
        forward,_=_junction_margin(project,left,right)
        if forward>=duration-1e-7:
            for clip in _clip_members(project,left):
                clip.end+=duration*clip.speed
        else:
            for clip in _clip_members(project,right):
                if clip.kind=='image':
                    clip.end+=duration*clip.speed
                else:
                    clip.start-=duration*clip.speed
                clip.keyframes={field:[{**point,'t':round(point['t']+duration,5)} for point in points]
                                for field,points in clip.keyframes.items()}
    elif (left.source==right.source and left.kind==right.kind and
            abs(left.speed-right.speed)<1e-7 and abs(left.end-right.start)<1e-5):
        # Use source handles after the cut so the incoming clip keeps its start
        # time and the original edit leaves no empty space at the end.
        if not project.can_edit_linked_av(left.id):
            raise ValueError('Desbloqueie as faixas vinculadas para aplicar a transição.')
        duration=max(.05,min(duration,left.duration*.45,right.duration*.45))
        for clip in project.linked_av_members(left.id):
            clip.end += duration*clip.speed
    if not project.transition_overlap(left.id, right.id, duration, style):
        raise ValueError('Os blocos ou o áudio vinculado não podem ser editados.')
    after = {clip.id: _state(clip) for clip in project.clips}
    changed = {clip_id for clip_id in before if before[clip_id] != after[clip_id]}
    right.placed_transition = {
        'style': style, 'duration': left.timeline_end-right.timeline_start,
        'left_id': left.id, 'cut_time': at if interior else before[right.id]['timeline_start'],
        'before': {clip_id: before[clip_id] for clip_id in changed},
        'after': {clip_id: after[clip_id] for clip_id in changed},
    }
    return right.id


def native_transitions(project):
    """Resolve junctions through persistent IDs. A moved or deleted clip can
    invalidate a junction without altering the clips or any other effects."""
    clips={clip.id:clip for clip in project.clips}
    by_right={}
    for right in project.clips:
        record=right.placed_transition
        preset=REGISTRY.get(record.get('style'))
        if preset is None or preset.category!='transition' or preset.operation=='cut':
            continue
        left=clips.get(record.get('left_id'))
        if (left is None or left.track_id!=right.track_id
                or left.kind not in ('video','image') or right.kind not in ('video','image')
                or abs(left.timeline_end-right.timeline_start)>.002):
            continue
        duration=min(float(record['duration']),right.duration)
        if duration>0 and math.isfinite(duration):
            by_right[right.id]=(preset,left.id,right.timeline_start,duration)
    return by_right
