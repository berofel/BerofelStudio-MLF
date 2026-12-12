"""Duração-alvo no relógio da sequência e montagem em todas as faixas."""
from bisect import bisect_right
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, replace
import math

from .automatic_cleanup import CutCandidate
from .action_scope import ScopeTarget
from .batch_editing import apply_reviewed_speedups
from .bce.discourse import DiscourseGraph, PAIRED
from .bce.duration import _subtract
from .bce.engine import Analysis
from .bce.visual_events import Span, _merge
from .silence_policy import EditKind, SilenceSettings, resolve_silence_action


def _to_timeline(clip, source_ms):
    return clip.timeline_start+(source_ms/1000-clip.start)/clip.speed


def _members_checked(project, clip):
    members=project.linked_av_members(clip.id)
    ids={member.id for member in members}
    if (not members or not project.can_edit_linked_av(clip.id) or
            clip.group_id and any(item.group_id==clip.group_id and item.id not in ids
                                  for item in project.clips)):
        return set()
    return ids


def _blocked_regions(project, members):
    """Other tracks are constraints, even when the analysis scope excludes them."""
    for item in project.clips:
        if item.id in members:
            continue
        left=math.floor(item.timeline_start*1000)
        right=math.ceil(item.timeline_end*1000)
        if right>left:
            yield Span(left,right)
    for marker in project.markers:
        at=round(float(marker.get('time',0))*1000)
        yield Span(max(0,at-1),max(1,at+1))


def _timeline_analysis(selected, analyses, approved):
    records=[]
    timing=[]
    for clip in selected:
        analysis=analyses.get(clip.id)
        if analysis is None:
            continue
        for window in analysis.timing_windows:
            left=max(window.start_ms,round(clip.start*1000))
            right=min(window.end_ms,round(clip.end*1000))
            a=round(_to_timeline(clip,left)*1000)
            b=round(_to_timeline(clip,right)*1000)
            if 0<=a<b:
                timing.append(replace(window,start_ms=a,end_ms=b))
        for index,item in enumerate(analysis.decisions):
            segment=item.segment
            if segment.editable:
                a=round(_to_timeline(clip,segment.start_ms)*1000)
                b=round(_to_timeline(clip,segment.end_ms)*1000)
                if 0<=a<b:
                    records.append((a,b,clip.id,index,item))
    records.sort(key=lambda item:item[:4])
    index_map={(clip_id,index):pos for pos,(_,_,clip_id,index,_) in enumerate(records)}
    decisions=[]
    acts=[]
    protected=[]
    reviews=[]
    accepted=[]
    for pos,(a,b,cid,index,decision) in enumerate(records):
        analysis=analyses[cid]
        # References across separate source renderings are validated against
        # their own guard and must remain intact in this shared clock.
        decisions.append(replace(decision,segment=replace(decision.segment,start_ms=a,end_ms=b)))
        acts.append(analysis.graph.acts[index])
        if index in analysis.protected_units:
            protected.append(pos)
        if index in analysis.review_units:
            reviews.append(pos)
        if (cid,index) in approved:
            accepted.append(pos)
    edges=[]
    for cid,analysis in analyses.items():
        for edge in analysis.graph.edges:
            dependent=index_map.get((cid,edge.dependent))
            antecedent=index_map.get((cid,edge.antecedent))
            if dependent is not None and antecedent is not None:
                edges.append(replace(edge,dependent=dependent,antecedent=antecedent))
            elif dependent is not None and edge.strength=='forte':
                protected.append(dependent)
            elif antecedent is not None and edge.strength=='forte':
                protected.append(antecedent)
            elif antecedent is not None and (cid,edge.antecedent) not in approved:
                protected.append(antecedent)
            elif (dependent is not None and edge.relation in PAIRED
                  and (cid,edge.dependent) not in approved):
                protected.append(dependent)
    analysis=Analysis(tuple(decisions),DiscourseGraph(tuple(acts),tuple(edges)),
                      timing_windows=tuple(timing),protected_units=tuple(sorted(set(protected))),
                      review_units=tuple(reviews))
    return analysis,tuple(accepted)


def duration_review_units(plan):
    """Eligible speech candidates that require a specific approval."""
    result={}
    for candidate in plan.candidates:
        if not candidate.id.startswith('bce:') or not candidate.requires_individual_review:
            continue
        start,end=map(int,candidate.id.rsplit(':',2)[1:])
        guard=plan.stats.get('bce_review',{}).get(candidate.clip_id,{})
        for index,(left,right,editable) in enumerate(guard.get('units',())):
            if editable and (start,end)==(left,right) and index not in guard.get('protected',()):
                result[candidate.id]=(candidate.clip_id,index)
                break
    return result


def _speech_boundary(plan,clip,item,fps):
    source_start,source_end=map(int,item.id.rsplit(':',2)[1:])
    left=math.floor((_to_timeline(clip,source_start)+1e-9)*fps)/fps
    right=math.ceil((_to_timeline(clip,source_end)-1e-9)*fps)/fps
    a=round(1000*(clip.start+(left-clip.timeline_start)*clip.speed))
    b=round(1000*(clip.start+(right-clip.timeline_start)*clip.speed))
    if a<0 or b<=a:
        return None
    guard=plan.stats.get('bce_review',{}).get(clip.id,{})
    if any(x<b and y>a and (x,y)!=(source_start,source_end)
           for x,y,_ in guard.get('units',())):
        return None
    if any(x<b and y>a for x,y in (*guard.get('pinned',()),*guard.get('timing',()))):
        return None
    scan=plan.context_visual.get(clip.id)
    if scan is not None:
        analysis=plan.context_analyses[clip.id]
        if analysis.review_visual((Span(a,b),),scan)[0].action!='sem_objecao':
            return None
    return Span(round(left*1000),round(right*1000))


def _filler_boundary(plan,clip,item,fps,words):
    start=clip.start+item.start
    end=clip.start+item.end
    left=math.floor((clip.timeline_start+item.start/clip.speed+1e-9)*fps)/fps
    right=math.ceil((clip.timeline_start+item.end/clip.speed-1e-9)*fps)/fps
    a=clip.start+(left-clip.timeline_start)*clip.speed
    b=clip.start+(right-clip.timeline_start)*clip.speed
    if (a<start-1e-7 or b>end+1e-7) and not words:
        return None
    for word in words:
        try:
            x,y=float(word['source_start']),float(word['source_end'])
        except (KeyError,TypeError,ValueError):
            continue
        if x<b-1e-7 and y>a+1e-7 and not (start<=x+1e-7 and y<=end+1e-7):
            return None
    scan=plan.context_visual.get(clip.id)
    if scan is not None:
        if a<0 or b<=a:
            return None
        interval=Span(round(a*1000),round(b*1000))
        analysis=plan.context_analyses.get(clip.id)
        if analysis is None:
            if not any(part.start_ms<=interval.start_ms<interval.end_ms<=part.end_ms
                       for part in scan.coverage):
                return None
        elif analysis.review_visual((interval,),scan)[0].action!='sem_objecao':
            return None
    return Span(round(left*1000),round(right*1000))


def _fixed_window(item,clip,span,fps,speed,guard):
    first=math.ceil((span.start_ms-.501)*fps/1000)
    last=math.floor((span.end_ms+.501)*fps/1000)
    if speed is not None:
        # Use an even number of frames for 2×. This keeps subsequent cuts on
        # their original frame lattice when the approved edits are combined.
        last-=(last-first)%2
    left,right=first/fps,last/fps
    a=round((clip.start+(left-clip.timeline_start)*clip.speed)*1000)
    b=round((clip.start+(right-clip.timeline_start)*clip.speed)*1000)
    if right-left<.05 or (speed is not None and b-a<150):
        return None
    if any(x<b and y>a for x,y in (*guard.get('timing',()),*guard.get('pinned',()))):
        return None
    guarded=set(guard.get('protected',()))|set(guard.get('review',()))
    if any(x<b and y>a and (speed is not None or not editable or index in guarded)
           for index,(x,y,editable) in enumerate(guard.get('units',()))):
        return None
    key=f'duration:{clip.id}:{first}:{last}'
    candidate=replace(item,start=(left-clip.timeline_start)*clip.speed,
                      end=(right-clip.timeline_start)*clip.speed,id=key,speed=speed,
                      reason=('Time Lapse 2× contabilizado na duração-alvo.' if speed is not None
                              else item.reason))
    saving=(right-left)*(1-clip.speed/speed) if speed else right-left
    return left,right,candidate,saving


def _fixed_edits(opportunities,plan,fps,settings,approved,apply_fixed):
    fixed=[]
    context=[]
    explicitly_reviewed=_merge(span for span,_,item in opportunities if item.id in approved)
    for span,clip,item in opportunities:
        if item.source_module=='filler':
            if not apply_fixed or any(span.overlaps(part) for part in explicitly_reviewed):
                continue
            speed=None
        elif item.source_module in ('silence','speedup'):
            decision=resolve_silence_action({'type':item.source_module},settings)
            if decision.kind is EditKind.KEEP:
                continue
            if decision.kind is EditKind.CUT:
                context.append((span,clip,item))
                continue
            if not apply_fixed or abs(clip.speed-1.)>1e-7:
                continue
            speed=decision.speed
        else:
            context.append((span,clip,item))
            continue
        guard=plan.stats.get('bce_review',{}).get(clip.id,{})
        fit=_fixed_window(item,clip,span,fps,speed,guard)
        if fit:
            fixed.append(fit)
    selected=[]
    for entry in sorted(fixed,key=lambda row:(row[0],-row[1],row[2].clip_id)):
        if not selected or entry[0]>=selected[-1][1]-1e-7:
            selected.append(entry)
    covered=_merge(Span(math.floor(left*1000+1e-7),math.ceil(right*1000-1e-7))
                   for left,right,_,_ in selected)
    residual=[]
    for span,clip,item in context:
        if item.id.startswith('bce:'):
            if not any(span.overlaps(interval) for interval in covered):
                residual.append((span,clip,item))
        else:
            residual.extend((part,clip,item) for part in _subtract((span,),covered))
    return selected,residual


def _overlapping_opportunities(cuts, opportunities, check):
    """Match opportunities to merged cuts, preserving review order within each cut."""
    ends = [cut.end_ms for cut in cuts]
    matches = [[] for _ in cuts]
    for number, opportunity in enumerate(opportunities):
        if number % 128 == 0:
            check()
        span = opportunity[0]
        index = bisect_right(ends, span.start_ms)
        while index < len(cuts) and cuts[index].start_ms < span.end_ms:
            matches[index].append(opportunity)
            index += 1
    return zip(cuts, matches)


def plan_sequence_duration(project, selected, plan, target_seconds, check=lambda:None, *,
                           approved_ids=(),silence_settings=None,lsa_rank=6):
    """Map cached source analyses to the sequence, then plan only real savings."""
    selected_by_id={clip.id:clip for clip in selected}
    fps=project.fps
    locked_after=max((clip.timeline_end for clip in project.clips
                      if not project.track_is_editable(clip.track_id)),default=0.)
    protected_transitions=max((clip.timeline_end for clip in project.clips
                               if clip.placed_transition),default=0.)
    earliest=max(locked_after,protected_transitions)
    opportunities=[]
    blockers={}
    review_units=duration_review_units(plan)
    approved={key:review_units[key] for key in approved_ids if key in review_units}
    transcripts={report['clip_id']:report.get('words',()) for report in plan.reports}
    for item in plan.candidates:
        check()
        clip=selected_by_id.get(item.clip_id)
        if clip is None or ((item.requires_individual_review or item.risk_flags) and item.id not in approved):
            continue
        if item.source_module not in ('silence','speedup','context','filler'):
            continue
        if clip.id not in blockers:
            members=_members_checked(project,clip)
            blockers[clip.id]=tuple(_merge(_blocked_regions(project,members))) if members else None
        barriers=blockers[clip.id]
        if barriers is None:
            continue
        # Silence rounds inward. Speech needs complete frames and can only
        # expand through boundaries that have been checked again.
        lower=max(earliest,clip.timeline_start+.05)
        upper=clip.timeline_end-.05
        if item.id.startswith('bce:') or item.source_module=='filler':
            boundary=(_speech_boundary(plan,clip,item,fps) if item.id.startswith('bce:')
                      else _filler_boundary(plan,clip,item,fps,transcripts.get(clip.id,())))
            if boundary is None:
                continue
            a,b=boundary.start_ms,boundary.end_ms
            if a<math.ceil(lower*1000-1e-7) or b>math.floor(upper*1000+1e-7):
                continue
            if any(boundary.overlaps(part) for part in barriers):
                continue
        else:
            left=max(lower,clip.timeline_start+item.start/clip.speed)
            right=min(upper,clip.timeline_start+item.end/clip.speed)
            a=math.ceil(math.ceil((left-1e-9)*fps)*1000/fps)
            b=math.floor(math.floor((right+1e-9)*fps)*1000/fps)
        if b-a<50:
            continue
        for span in _subtract((Span(a,b),),barriers):
            if span.end_ms-span.start_ms>=50:
                opportunities.append((span,clip,item))
    settings=silence_settings or SilenceSettings(remove_silence=True)
    fixed,opportunities=_fixed_edits(opportunities,plan,fps,settings,approved,
                                    target_seconds<project.duration)
    fixed_saving=sum(saving for _,_,_,saving in fixed)
    analysis,accepted=_timeline_analysis(selected,plan.context_analyses,set(approved.values()))
    duration=analysis.plan_duration(round((target_seconds+fixed_saving)*1000),
        math.ceil(project.duration*1000),
        removable=tuple(span for span,_,_ in opportunities),approved_review_units=accepted,
        check_cancel=check,visually_checked_windows=plan.stats.get('visually_checked_windows',False),
        lsa_rank=lsa_rank)
    speech_cuts=[]
    gaps=[]
    accepted_cuts={}
    for window, matches in _overlapping_opportunities(duration.cuts, opportunities, check):
        check()
        for eligible,clip,item in matches:
            a=max(window.start_ms,eligible.start_ms)
            b=min(window.end_ms,eligible.end_ms)
            if item.id.startswith('bce:'):
                start=round(1000*(clip.timeline_start+item.start/clip.speed))
                end=round(1000*(clip.timeline_start+item.end/clip.speed))
                if not window.start_ms<=start<end<=window.end_ms:
                    continue
                speech_cuts.append((eligible,clip,item))
            elif b>a:
                gaps.append((Span(a,b),clip,item))
    speech_windows=_merge(span for span,_,_ in speech_cuts)
    result=[]
    for span,clip,item in (*speech_cuts,*((part,clip,item) for gap,clip,item in gaps
                                         for part in _subtract((gap,),speech_windows))):
        a,b=span.start_ms,span.end_ms
        left=math.ceil((a-.501)*fps/1000)/fps
        right=math.floor((b+.501)*fps/1000)/fps
        if right-left<.05:
            continue
        # Linked audio and video may supply identical evidence. Keep one
        # operation per absolute interval before the native AV split.
        key=f'duration:{clip.id}:{round(left*fps)}:{round(right*fps)}'
        module='silence' if item.source_module in ('silence','speedup') else 'context'
        needs_unit_approval = item.id in approved
        result.append((left,right,CutCandidate(clip.id,
            (left-clip.timeline_start)*clip.speed,(right-clip.timeline_start)*clip.speed,
            'Corte para atingir a duração-alvo.',item.evidence,item.score,module,
            key,(),needs_unit_approval)))
        if needs_unit_approval:
            accepted_cuts[key]=approved[item.id][1]
    ordered=[]
    for left,right,candidate in sorted(result,key=lambda row:(row[0],-row[1],row[2].clip_id)):
        if not ordered or left>=ordered[-1][1]-1e-7:
            ordered.append((left,right,candidate))
    plan.candidates=[item for _,_,item in sorted((*ordered,*((a,b,item) for a,b,item,_ in fixed)),
                                                key=lambda row:row[0])]
    plan.stats['duration_approved_units']=accepted_cuts
    plan.stats['duration_preview']=asdict(duration)
    details=plan.stats['duration_preview']
    details['target_ms']=round(target_seconds*1000)
    details['fixed_savings_ms']=round(fixed_saving*1000)
    details['timelapse_savings_ms']=round(1000*sum(delta for _,_,item,delta in fixed if item.speed))
    details['filler_savings_ms']=details['fixed_savings_ms']-details['timelapse_savings_ms']
    details['protected_minimum_ms']-=details['fixed_savings_ms']
    details['estimated_ms']=round(1000*(project.duration-fixed_saving-
                                       sum(right-left for left,right,_ in ordered)))
    details['protected_minimum_ms']=min(details['protected_minimum_ms'],details['estimated_ms'])
    actual_cuts=_merge(Span(round(1000*a),round(1000*b))
        for a,b in (*((a,b) for a,b,_ in ordered),*((a,b) for a,b,item,_ in fixed if item.speed is None)))
    details['cuts']=tuple(asdict(span) for span in actual_cuts)
    details['kept']=tuple(asdict(span) for span in _subtract(
        (Span(0,details['original_ms']),),actual_cuts))
    details['speedups']=tuple(dict(start_ms=round(a*1000),end_ms=round(b*1000),
                                   speed=item.speed,saved_ms=round(delta*1000))
                             for a,b,item,delta in fixed if item.speed is not None)
    # Keep the original sequence clock so comparisons between modules use
    # one reference and the selected operations are counted only once.
    operations=sorted((*fixed,*((a,b,item,b-a) for a,b,item in ordered)),key=lambda row:row[0])
    details['actions']=tuple(dict(start_ms=round(a*1000),end_ms=round(b*1000),
                                  source_module=item.source_module,saved_ms=round(delta*1000))
                             for a,b,item,delta in operations)
    if details['protected_minimum_ms']>details['target_ms']:
        details['status']='inviavel'
    elif details['target_ms']-details['estimated_ms']>max(1000,details['target_ms']//50):
        details['status']='abaixo_da_meta'
    return plan


def apply_sequence_cuts(project, choices, check=lambda:None):
    """Update editable lanes together on the caller's disposable project."""
    by_clip={}
    for item in choices:
        by_clip.setdefault(item['clip_id'],[]).append(item)
    edits=[]
    owners={}
    for cid,items in by_clip.items():
        clip=project.clip(cid)
        if clip is None:
            raise ValueError('Um bloco da prévia saiu da sequência.')
        members=_members_checked(project,clip)
        if not members or members.intersection(owners):
            raise ValueError('O vínculo entre os blocos mudou.')
        for member in members:
            owners[member]=cid
        for item in items:
            left=clip.timeline_start+item['a']/clip.speed
            right=clip.timeline_start+item['b']/clip.speed
            if left<clip.timeline_start+.049 or right>clip.timeline_end-.049 or right-left<.049:
                raise ValueError('O corte deixaria uma sobra curta demais.')
            for other in project.clips:
                if other.id not in members and other.timeline_start<right-1e-7 and other.timeline_end>left+1e-7:
                    raise ValueError('Uma sobreposição impede o corte sincronizado.')
                if (other.timeline_end>left and (not project.track_is_editable(other.track_id)
                                                or other.placed_transition)):
                    raise ValueError('O corte deslocaria um bloqueio ou uma transição.')
            edits.append((left,right,cid))
    edits.sort()
    for (a,b,cid),(c,d,next_id) in zip(edits,edits[1:]):
        if c<b-1e-7 or cid==next_id and c-b<.041:
            raise ValueError('Dois cortes se sobrepõem ou deixam uma sobra curta demais.')
    boundaries=[]
    removed=[0.]
    for a,b,_ in edits:
        boundaries.append(b)
        removed.append(removed[-1]+b-a)
    original_starts={clip.id:clip.timeline_start for clip in project.clips}
    original_ids=set(original_starts)
    for cid,items in by_clip.items():
        check()
        clip=project.clip(cid)
        existing={item.id for item in project.clips}
        project.cut_intervals(cid,[(item['a']/clip.speed,item['b']/clip.speed) for item in items])
        for item in project.clips:
            if item.id not in existing and item.kind!='text':
                original_starts[item.id]=clip.timeline_start
    captions_by_anchor = defaultdict(list)
    for item in project.clips:
        if item.generated_by == 'auto_caption' and item.caption_anchor_clip_id:
            captions_by_anchor[item.caption_anchor_clip_id].append(item)
    for item in project.clips:
        check()
        if item.generated_by=='auto_caption' and item.caption_anchor_clip_id:
            continue
        index=bisect_right(boundaries,original_starts.get(item.id,item.timeline_start)+1e-7)
        if index:
            item.timeline_start-=removed[index]
            project._sync_auto_captions(item, captions_by_anchor.get(item.id, ()))
    for marker in project.markers:
        index=bisect_right(boundaries,float(marker.get('time',0.))+1e-7)
        if index:
            marker['time']=round(marker['time']-removed[index],6)
    return tuple(item.id for item in project.clips if item.id not in original_ids)


def apply_sequence_edits(project,choices,control=None):
    """Apply the approved cuts and Time Lapse actions to a working copy."""
    check=control.checkpoint if control else lambda:None
    speedups=[item for item in choices if item.get('type')=='speedup']
    cuts=[item for item in choices if item.get('type')!='speedup']
    original_ids={clip.id for clip in project.clips}
    originals={}
    cut_bounds=[]
    for cut in cuts:
        source=project.clip(cut['clip_id'])
        if source is None:
            raise ValueError('Um bloco da prévia saiu da sequência.')
        cut_bounds.append((source.timeline_start+cut['a']/source.speed,
                           source.timeline_start+cut['b']/source.speed))
    accelerated=[]
    for item in speedups:
        check()
        clip=project.clip(item['clip_id'])
        if clip is None or abs(clip.speed-1.)>1e-7 or item.get('speed')!=2.:
            raise ValueError('O intervalo Time Lapse não pode ser acelerado nesta sequência.')
        if not _members_checked(project,clip):
            raise ValueError('O vínculo do Time Lapse mudou.')
        left=clip.timeline_start+item['a']
        right=clip.timeline_start+item['b']
        if any(other.timeline_end>left and (other.placed_transition or
                 not project.track_is_editable(other.track_id)) for other in project.clips):
            raise ValueError('O Time Lapse deslocaria uma faixa bloqueada ou uma transição.')
        if any(left<other_end-1e-7 and right>other_start+1e-7
               for other_start,other_end in (*cut_bounds,*accelerated)):
            raise ValueError('Um Time Lapse se sobrepõe a outra edição selecionada.')
        accelerated.append((left,right))
        originals[clip.id]=deepcopy(clip)
    if cuts:
        apply_sequence_cuts(project,cuts,check)
    targets=[]
    for item in project.clips:
        if any(item.track_id==original.track_id and item.source==original.source and
               (item.director_source_id or item.id)==(original.director_source_id or original.id)
               for original in originals.values()):
            targets.append(ScopeTarget(item.id,item.start,item.end,item.timeline_start,
                                       item.timeline_end,item.track_id))
    result=apply_reviewed_speedups(project,originals,targets,speedups,control=control)
    if result['skipped'] or len(result['applied'])!=len(speedups):
        raise ValueError('A montagem da duração-alvo ficou incompatível com o Time Lapse. '+
                         ' '.join(result['skipped']))
    return tuple(item.id for item in project.clips if item.id not in original_ids),result
