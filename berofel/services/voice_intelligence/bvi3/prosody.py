"""Conservative residual DSP, measured pauses and non-destructive joining."""
from dataclasses import dataclass
import math
import numpy as np
from .acoustic import signal, summary, analyze
from .director import STYLES

@dataclass
class EditPlan:
    time:np.ndarray; pitch_st:np.ndarray; gain_db:np.ndarray
    tempo:float; pause_ms:int; reasons:list

def smoothstep(u):
    u=np.clip(u,0,1);return u*u*(3-2*u)

def window(t,a,b,edge=.06):
    if b<=a:return np.zeros_like(t)
    edge=min(edge,(b-a)/2)
    return smoothstep((t-a)/edge)*smoothstep((b-t)/edge)

def edit_plan(sentence, curves, *, reference=None, word_count=None, duration=None, focus_regions=(), alignment_ok=False, content_ok=False, contour=None):
    """focus_regions: matched word intervals in raw WAV seconds. No phoneme claim.
    reference: approved comparable synthetic neutral stats; not arbitrary target Hz.
    """
    t=curves.time; z=np.zeros_like(t); pitch=z.copy(); gain=z.copy(); notes=[]; tempo=1.; reference=reference or {}
    _,speed,shift,span,energy,pause=STYLES[sentence.style]; i=sentence.intensity
    if i==0 or sentence.style=='neutral':return EditPlan(t,pitch,gain,1.,0,['disabled'])
    c=1. if sentence.manual else sentence.confidence; strength=i*c
    # Pitch median and range residual, retaining original microprosody. Requires calibrated comparable baseline.
    stats=summary(curves); med=stats['f0_median']; base=reference.get('f0_median'); ran=reference.get('f0_range_st'); current_range=stats['f0_range_st']
    if content_ok and med and base and stats['voiced_frames']>=10 and stats['voiced_fraction']>=.15:
        p=np.zeros_like(t);v=curves.voiced;p[v]=12*np.log2(curves.f0[v]/med)
        delta=12*math.log2(base/med)+shift*i
        if abs(delta)<.15:delta=0.
        ratio=1.
        if ran and current_range and current_range>.5:ratio=float(np.clip(ran*(1+(span-1)*i)/current_range,.85,1.15))
        pitch[v]=np.clip(delta*strength+(ratio-1)*p[v]*strength,-.8,.8)
        notes.append('pitch_residual_from_baseline')
    else:notes.append('pitch_skipped_no_comparable_baseline_or_content')
    base_energy=reference.get('speech_rms_db'); gen_energy=stats['speech_rms_db']
    if base_energy is not None and gen_energy is not None and content_ok:
        gain+=np.clip((base_energy+energy*i-gen_energy)*strength,-1.5,1.5);notes.append('energy_residual')
    elif energy: # No reference: modest stylistic gain, explicitly heuristic.
        gain+=np.clip(energy*strength*.35,-.7,.7);notes.append('energy_heuristic')
    if content_ok and alignment_ok:
        for a,b in focus_regions:
            if not (math.isfinite(a) and math.isfinite(b) and 0<=a<b<=float(duration or 0) and b-a>=.12):continue
            w=window(t,a,b); gain+=.6*strength*w
            # No arbitrary H* rise: focus pitch only expands existing local contour when baseline exists.
            if base and med and np.any(curves.voiced & (w>.5)):
                v=curves.voiced & (w>0);local=12*np.log2(curves.f0[v]/med);pitch[v]+=np.clip(local*.12*strength,-.3,.3)*w[v]
        notes.append('focus_word_envelope')
    # Guard: only tempo with trustworthy text and comparable measured WPM. Global change only.
    if content_ok and alignment_ok and reference.get('wpm') and word_count and duration and duration>0:
        actual=60*word_count/duration; target=reference['wpm']*(1+(speed-1)*i);ratio=target/actual
        if abs(ratio-1)>=.03:tempo=float(np.clip(ratio,.92,1.08));notes.append('tempo_residual')
    if content_ok and alignment_ok and contour is not None and base and med:
        from .calibration import contour_residual
        pitch+=contour_residual(curves,contour,strength=min(.3,strength),limit=.5)
        notes.append('empirical_contour_residual')
    # Bound and smooth pitch; never extrapolate values into unvoiced frames.
    if len(pitch)>=3:pitch=np.convolve(pitch,[.25,.5,.25],mode='same');pitch[~curves.voiced]=0
    pitch=np.clip(pitch,-1,1); gain=np.clip(gain,-2,2)
    pause_ms=round(250+(pause-250)*strength)
    return EditPlan(t,pitch,gain,tempo,pause_ms,notes)

def gain_envelope(x,sr,plan):
    x=signal(x)
    if not len(x) or not len(plan.time) or np.max(np.abs(plan.gain_db))<1e-6:return x.copy(),0.
    g=np.interp(np.arange(len(x))/sr,plan.time,plan.gain_db); y=x*10**(g/20)
    peak=float(np.max(np.abs(y))); original_peak=float(np.max(np.abs(x)))
    # Avoid boosting into clipping; never change a no-op. Global attenuation reported separately.
    reduction=min(0.,20*math.log10(max(.98,original_peak)/max(peak,1e-12)))
    y*=10**(reduction/20)
    return y.astype(np.float32),reduction

def edge_quiet(x,sr,*,tail=True,threshold_db=-50.,block_ms=5):
    x=signal(x); n=max(1,round(sr*block_ms/1000));a=x[::-1] if tail else x; count=0
    for k in range(0,len(a),n):
        block=a[k:k+n]
        if np.max(np.abs(block))>10**(threshold_db/20):break
        count+=len(block)
    return count

def append_missing_pause(x,sr,target_ms,*,next_head_samples=0,cap_ms=600):
    x=signal(x); existing=edge_quiet(x,sr)+max(0,int(next_head_samples)); add=max(0,min(round(sr*cap_ms/1000),round(sr*target_ms/1000)-existing))
    # Do not alter/cut a non-quiet tail; adding a gap is safe only at intended inter-segment boundary.
    return np.concatenate((x,np.zeros(add,np.float32))),add

def join(a,b,sr,*,max_ms=10,allow_overlap=False):
    """Only quiet edges may overlap, and only if caller certifies pause budget permits it."""
    a=signal(a);b=signal(b); n=min(round(sr*max_ms/1000),edge_quiet(a,sr),edge_quiet(b,sr,tail=False)) if allow_overlap else 0
    if n<2:return np.concatenate((a,b)),0
    t=np.linspace(0,1,n); overlap=a[-n:]*np.cos(np.pi*t/2)+b[:n]*np.sin(np.pi*t/2)
    return np.concatenate((a[:-n],overlap,b[n:])).astype(np.float32),n

def continuity_gain(previous_db,current_db,planned_delta_db):
    """planned_delta = next minus previous (dB). Preserve intentional changes."""
    if not all(v is not None and math.isfinite(v) for v in (previous_db,current_db,planned_delta_db)):return 0.
    return float(np.clip(.35*(previous_db+planned_delta_db-current_db),-1.5,1.5))

def pitch_commands(plan,*,step=.05,minimum_change=.03):
    """Return (time, ratio) commands, not arbitrary command strings. Tempo untouched."""
    if not len(plan.time) or np.max(np.abs(plan.pitch_st))<.03:return []
    times=np.arange(0,plan.time[-1]+1e-8,step); values=np.interp(times,plan.time,plan.pitch_st);out=[];last=0.
    for t,v in zip(times,values):
        if abs(v-last)>=minimum_change:
            out.append((float(t),float(2**(v/12))));last=v
    # Separate FFmpeg process per rendered segment; no reset beyond end of stream.
    return out
