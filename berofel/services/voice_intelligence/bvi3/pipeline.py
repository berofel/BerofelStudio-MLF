"""Reference orchestrator, separate from Berofel UI/worker. Callbacks adapt real services.
Never launches synthesis or plays audio without explicit invocation by host.
"""
from dataclasses import dataclass
import numpy as np
from .acoustic import analyze,signal,summary
from .alignment import align
from .prosody import edit_plan,gain_envelope,pitch_commands,append_missing_pause,edge_quiet,join,continuity_gain
from .render import pitch_dynamic
from .director import tokens,STYLES

@dataclass
class Processed:
    audio:np.ndarray; report:dict

def process_raw(sentence, audio, sr, spoken_words, *, recognized=None, reference=None, focus_indices=(), ffmpeg=None, allow_dynamic_pitch=False, contour=None):
    """No ASR calls inside: pass existing raw-time recognition; focus indices refer to NORMALIZED spoken words.
    Host uses explicit source-to-spoken mapping; never guess indices after normalization.
    Global tempo plan is returned, not applied: use host's existing atempo with final re-alignment.
    """
    x=signal(audio); duration=len(x)/sr
    if not len(x) or np.max(np.abs(x))<1e-6:raise ValueError('WAV vazio ou silencioso')
    if sentence.intensity==0 or sentence.style=='neutral':return Processed(x.copy(),{'operations':[],'status':'bypass','raw_frames':len(x),'final_frames':len(x),'tempo_requested':1.,'pause_target_ms':0})
    a=align(spoken_words,recognized,duration) if recognized is not None else None
    content_ok=bool(a and a['wer'] is not None and a['wer']<=.10 and a['coverage']>=.8 and a['timestamps_valid'])
    regions=[(a['matches'][k].start,a['matches'][k].end) for k in focus_indices if a and k in a['matches']]
    curves=analyze(x,sr); p=edit_plan(sentence,curves,reference=reference,word_count=len(spoken_words),duration=duration,focus_regions=regions,alignment_ok=content_ok,content_ok=content_ok,contour=contour)
    y,reduction=gain_envelope(x,sr,p); report={'operations':[],'status':'processed','analysis':summary(curves),'plan_reasons':p.reasons,'tempo_requested':p.tempo,'tempo_applied':1.,'pause_target_ms':p.pause_ms,'raw_frames':len(x),'alignment_coverage':a['coverage'] if a else None,'wer':a['wer'] if a else None}
    if not np.array_equal(x,y):report['operations'].append({'type':'gain_envelope','peak_protection_db':reduction})
    if ffmpeg and allow_dynamic_pitch and content_ok:
        y,pitch_report=pitch_dynamic(y,sr,pitch_commands(p),ffmpeg);report['pitch']=pitch_report
        if pitch_report.get('applied'):report['operations'].append({'type':'dynamic_pitch',**pitch_report})
    else:report['pitch']={'applied':False,'reason':'disabled_or_unverified'}
    report['final_frames']=len(y);report['time_mapping']={'kind':'identity_sample_count_only','phonetic_alignment_requires_review':bool(report['pitch'].get('applied'))}
    return Processed(y,report)

def assemble(parts,sr,*,overlap_quiet=False):
    """parts in narrative order: (Sentence, Processed). Return audio and exact segment boundaries.
    Pause is added ONLY between segments. Fades/overlap are restricted to quiet edges.
    No final masterization; use editor's existing non-destructive loudnorm.
    """
    parts=list(parts); chunks=[]; manifest=[]; total=0; previous=None
    for i,(sentence,processed) in enumerate(parts):
        x=signal(processed.audio).copy(); ops=list(processed.report.get('operations',[])); overlap=0
        if previous is not None and previous[0].speaker==sentence.speaker and previous[0].intensity>0 and sentence.intensity>0 and sentence.style!='neutral':
            old_s,old_p=previous;old_energy=old_p.report.get('analysis',{}).get('speech_rms_db');new_energy=processed.report.get('analysis',{}).get('speech_rms_db');
            target=STYLES[sentence.style][4]*sentence.intensity-STYLES[old_s.style][4]*old_s.intensity;g=continuity_gain(old_energy,new_energy,target)
            if abs(g)>.15 and len(x):
                # ramp correction over first 200 ms only, smooth decay, protect peak without global attenuation.
                n=min(len(x),round(sr*.2));u=np.linspace(1,0,n);candidate=x.copy();candidate[:n]*=10**(g*(u*u*(3-2*u))/20)
                if np.max(np.abs(candidate))<=max(.98,float(np.max(np.abs(x)))):x=candidate;ops.append({'type':'continuity_gain','db':g})
        if i+1<len(parts) and processed.report.get('pause_target_ms',0)>0:
            x,added=append_missing_pause(x,sr,processed.report['pause_target_ms'],next_head_samples=edge_quiet(parts[i+1][1].audio,sr,tail=False));
            if added:ops.append({'type':'pause','added_frames':added})
        # Default no overlap: preserve exact boundaries. Optional quiet overlap only when preceding gap exceeds target by >=10 ms.
        if overlap_quiet and chunks and previous is not None and sentence.intensity>0 and previous[0].intensity>0:
            prev_target=round(sr*previous[1].report.get('pause_target_ms',0)/1000)
            gap=edge_quiet(chunks[-1],sr)+edge_quiet(x,sr,tail=False)
            if gap>=prev_target+round(sr*.01):
                joined,overlap=join(chunks[-1],x,sr,allow_overlap=True)
                if overlap:
                    oldlen=len(chunks[-1]);chunks[-1]=joined[:oldlen-overlap];x=joined[oldlen-overlap:];total-=overlap
                    manifest[-1]['end_frame']=total;ops.append({'type':'quiet_crossfade','overlap_frames':overlap})
        start=total;chunks.append(x);total+=len(x)
        manifest.append({'index':sentence.index,'start_frame':start,'end_frame':total,'emotion_requested':sentence.emotion,'style':sentence.style,'intensity':sentence.intensity,'speech_act':sentence.speech_act,'focus_words':list(sentence.focus),'applied_operations':ops,'report':{k:v for k,v in processed.report.items() if k!='operations'}});previous=(sentence,processed)
    return np.concatenate(chunks) if chunks else np.array([],np.float32),manifest
