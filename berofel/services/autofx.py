"""Opt-in editorial suggestions using saved speech and acoustic evidence."""
from bisect import bisect_left
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from statistics import median

from berofel.core.fx import new_effect

STYLES = {
    'podcast': ('Podcast',('hit',), 55, 9.),
    'shorts': ('Shorts e Reels',('hit','enter_spin'), 85, 5.),
    'cinema': ('Cinematográfico',('hit',), 50, 12.),
    'tutorial': ('Tutorial',('hit','enter_bottom'), 60, 8.),
    'gameplay': ('Gameplay',('hit','loop_shake','enter_spin'), 88, 6.),
}
WEIGHTS = {'context':.35,'acoustic':.20,'semantic':.20,'quality':.15,'speech':.10}


@dataclass(frozen=True)
class Suggestion:
    clip_id: str
    time: float
    record: dict
    companions: tuple[dict,...]
    signals: dict
    score: float


def relevance(signals):
    present={key:float(value) for key,value in signals.items() if key in WEIGHTS
             and value is not None and isfinite(value) and 0<=value<=1}
    weight=sum(WEIGHTS[key] for key in present)
    return sum(WEIGHTS[key]*value for key,value in present.items())/weight if weight else 0.


def _peaks(start, end, tile, provider):
    if provider is None:
        return None
    if tile not in provider:
        return None
    when, step, values=provider[tile]
    low=max(0,int((start-when)/step))
    high=min(len(values),int((end-when)/step)+1)
    around=max(1,round(2/step))
    levels=[value for value in values[low:high] if 0<value<.98]
    baseline=[value for value in values[max(0,low-around):high+around] if 0<value<.98]
    if len(levels)<2 or len(baseline)<12 or any(value>=.98 for value in values[low:high]):
        return None
    center=median(baseline)
    spread=max(.035,1.4826*median(abs(p-center) for p in baseline))
    return min(1.,max(0.,(median(levels)-center)/(4*spread)))


def plan(project, clip_ids, style, *, waveform=None, clipper_candidates=(),
         intensity=None, spacing=None, bounds=(.35,.8), allowed=None):
    _, operators, default_intensity, default_spacing=STYLES[style]
    if allowed is not None:
        operators=tuple(token for token in operators if token in allowed)
    intensity=default_intensity if intensity is None else float(intensity)
    spacing=default_spacing if spacing is None else float(spacing)
    if not (0<=intensity<=100 and 1<=spacing<=120 and .15<=bounds[0]<=bounds[1]<=3):
        raise ValueError('Os limites do AutoFX estão fora da faixa.')
    if not operators or intensity==0:
        return []
    selected=set(clip_ids)
    tracks={track.id for track in project.tracks if not track.locked and not track.hidden}
    by_source={}
    for word in project.transcripts:
        try:
            start,end=float(word['source_start']),float(word['source_end'])
            if not isfinite(start+end) or start<0 or end<=start:
                continue
            by_source.setdefault(word['source'],[]).append((start,end,str(word['text'])))
        except (KeyError,ValueError,TypeError):
            continue
    for words in by_source.values():
        words.sort()

    quality={}
    for candidate in clipper_candidates:
        try:
            owner=str(candidate['clip_id'])
            start,end=float(candidate['source_start']),float(candidate['source_end'])
            score=float(candidate['score'])
            if 0<=score<=100 and end>start:
                semantic=candidate.get('semantic')
                quality.setdefault(owner,[]).append((candidate['source'],start,end,score/100,semantic))
        except (KeyError,ValueError,TypeError):
            continue
    occupied=[]
    candidates=[]
    for clip in project.clips:
        for record in clip.fx:
            if record.get('trigger')=='autofx' and record.get('enabled',True):
                source_at=float(record['anchor'])
                if clip.start <= source_at < clip.end:
                    occupied.append(clip.timeline_start+(source_at-clip.start)/clip.speed)
        if (clip.id not in selected or clip.track_id not in tracks or clip.kind!='video'
                or clip.speed>1.5 or clip.reverse_time):
            continue
        source=str(Path(clip.source).resolve())
        words=by_source.get(source,[])
        start_word=bisect_left(words,(clip.start,))
        tiles={}
        last_tile=None
        for index in range(start_word,len(words)):
            start,end,word=words[index]
            if start>=clip.end:
                break
            if end>clip.end or end-start<.12 or len(word.strip('.,!?'))<3:
                continue
            tile=int(start//60)*60
            if waveform is not None and tile!=last_tile:
                last_tile=tile
                try:
                    data=waveform.get_wave(clip.source,tile,request=False)
                    offset,step=float(data['offset']),float(data['step'])
                    if abs(offset-tile)<.05 and step>0 and len(data['peaks'])<=10000:
                        tiles={tile:(offset,step,data['peaks'])}
                except (KeyError,TypeError,ValueError):
                    tiles={}
            acoustic=_peaks(start,end,tile,tiles)
            question=index>start_word and words[index-1][2].endswith('?')
            context=.8 if question else .55 if word.endswith(('!','?')) else None
            ranked=max(((q,semantic) for path,lo,hi,q,semantic in quality.get(clip.id,())
                        if path==source and clip.start<=lo<=start<hi<=clip.end),
                       key=lambda item:item[0],default=None)
            clip_quality,semantic=ranked or (None,None)
            if context is None and (acoustic is None or acoustic<.55) and clip_quality is None:
                continue
            signals={'speech':1. if question else .5}
            for label,value in (('context',context),('acoustic',acoustic),
                                ('quality',clip_quality),('semantic',semantic)):
                if value is not None:
                    signals[label]=value
            score=relevance(signals)
            if score>=.56 and clip.duration>=bounds[0]:
                time=clip.timeline_start+(start-clip.start)/clip.speed
                candidates.append((-score,time,clip,start,end,signals))

    import bisect
    accepted=[]
    occupied.sort()
    last_token=None
    for reverse_score,time,clip,start,end,signals in sorted(candidates,key=lambda item:item[:2]):
        index=bisect_left(occupied,time)
        if (index>0 and time-occupied[index-1]<spacing or
                index<len(occupied) and occupied[index]-time<spacing):
            continue
        token=operators[len(accepted)%len(operators)]
        if token==last_token and len(operators)>1:
            token=operators[(len(accepted)+1)%len(operators)]
        duration=min(bounds[1],max(bounds[0],(end-start)/clip.speed+.25))
        anchor=max(clip.start,start-duration*.24*clip.speed)
        finish=min(clip.end,anchor+duration*clip.speed)
        if (finish-anchor)/clip.speed < bounds[0]:
            continue
        record=new_effect(clip,f'berofel.animation.{token}',{'intensity':intensity,'duration':duration})
        record.update(anchor=anchor,end=finish,trigger='autofx')
        companions=()
        if style=='cinema' and (allowed is None or 'cinema_color' in allowed):
            span=(finish-anchor)/clip.speed
            grade=new_effect(clip,'berofel.color.warm',{'intensity':0})
            grade.update(anchor=anchor,end=finish,trigger='autofx',intensity_keyframes=[
                {'t':0.,'value':0.,'easing':'smooth'},
                {'t':span*.43,'value':intensity*.44,'easing':'smooth'},
                {'t':span,'value':0.,'easing':'smooth'},
            ])
            companions=(grade,)
        accepted.append(Suggestion(clip.id,time,record,companions,signals,-reverse_score))
        bisect.insort(occupied,time)
        last_token=token
    return sorted(accepted,key=lambda item:item.time)
