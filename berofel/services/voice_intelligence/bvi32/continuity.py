"""Duration-preserving continuity; identity measurements do not claim perceived identity."""
import numpy as np
from .core import audio,Frames,validate_segments,rms_db,EPS,db


def level_and_join(x,segments,sr=24000):
    x=audio(x);segments=validate_segments(segments,len(x));f=Frames.build(x,sr,spectral=False);active=f.active();y=x.copy();report=[];levels=[]
    for s in segments:
        a,b=s.real_start if s.real_start is not None else s.start,s.real_end if s.real_end is not None else s.end
        v=f.level[f.inside(a,b)&active];levels.append(float(np.median(v)) if len(v)>=25 else None)
    # All targets are relative to the same reference in a speaker group. Unknown: no gain normalization.
    groups={}
    for i,s in enumerate(segments):
        if s.speaker and s.target_db is not None and levels[i] is not None:
            groups.setdefault(s.speaker,[]).append(levels[i]-s.target_db)
    bases={k:float(np.median(v)) for k,v in groups.items() if len(v)>=3}
    for i,s in enumerate(segments):
        if s.speaker not in bases or s.target_db is None or levels[i] is None:continue
        # only unexpected error; never override planned loud/quiet changes
        error=bases[s.speaker]+s.target_db-levels[i];g=float(np.clip(.35*error,-1.5,1.5))
        if abs(g)<.35:continue
        a,b=s.start,s.end;n=b-a; ramp=min(round(.12*sr),n//2);env=np.full(n,g,np.float32)
        if ramp>1:
            u=np.linspace(0,1,ramp);u=u*u*(3-2*u);env[:ramp]*=u;env[-ramp:]*=u[::-1]
        z=y[a:b]*10**(env/20)
        if np.max(abs(z))<=max(.98,np.max(abs(y[a:b]))):
            y[a:b]=z;report.append({'type':'level_residual','segment':i,'gain_db':g,'planned_relative_db':s.target_db})
    # Repair only clicks at quiet boundaries. Never crossfade voiced samples or alter length.
    n=round(sr*.006);h=round(sr*.025)
    for a,b in zip(segments,segments[1:]):
        if a.end!=b.start:continue
        p=b.start
        if p<h or p+h>len(y):continue
        left=y[p-h:p];right=y[p:p+h];jump=abs(float(y[p])-float(y[p-1]))
        if rms_db(left)>-38 or rms_db(right)>-38 or max(np.max(abs(left)),np.max(abs(right)))>.045:continue
        if jump<.003:continue
        u=np.linspace(0,1,n);fade=u*u*(3-2*u)
        y[p-n:p]*=fade[::-1];y[p:p+n]*=fade
        report.append({'type':'quiet_boundary_declick','sample':p,'fade_frames':n,'jump_before':jump,'jump_after':abs(float(y[p])-float(y[p-1]))})
    return y,report


def identity_anchor(vectors,weights=None):
    """Candidate center for authorized, same-speaker, same-encoder clean references.
    Do NOT auto-install or recursively update using synthetic audio."""
    a=np.asarray(vectors,np.float64)
    if a.ndim!=2 or a.shape[1]!=1024 or len(a)<3 or not np.isfinite(a).all():raise ValueError('need >=3 valid 1024d vectors')
    norm=np.linalg.norm(a,axis=1)
    if np.min(norm)<1e-8:raise ValueError('zero embedding')
    u=a/norm[:,None];w=np.ones(len(a)) if weights is None else np.asarray(weights,np.float64)
    if w.shape!=(len(a),) or not np.isfinite(w).all() or np.min(w)<0 or w.sum()<=0:raise ValueError('invalid weights')
    medoid=u[np.argmax(np.median(u@u.T,axis=1))];similar=u@medoid
    # Reject gross outliers; threshold heuristic, same-speaker authorization still required.
    keep=similar>=max(.75,float(np.median(similar)-.08))
    if keep.sum()<3:raise ValueError('inconsistent reference set')
    c=np.sum(u[keep]*w[keep,None],axis=0);cn=np.linalg.norm(c)
    if cn<1e-8:raise ValueError('degenerate center')
    return (c/cn*np.median(norm[keep])).astype('<f4'),{'used':int(keep.sum()),'rejected':int((~keep).sum()),'candidate_only':True}


def identity_distance(anchor,generated):
    a=np.asarray(anchor,np.float64);b=np.asarray(generated,np.float64)
    if a.shape!=(1024,) or b.shape!=a.shape or not np.isfinite(a).all() or not np.isfinite(b).all():raise ValueError('invalid embedding')
    n=np.linalg.norm(a)*np.linalg.norm(b)
    if n<1e-12:raise ValueError('zero embedding')
    return float(1-np.clip(np.dot(a,b)/n,-1,1))


def group_requests(units,*,max_chars=360,compatible=False):
    """Optional pre-synthesis plan; host must explicitly prove compatibility.
    Each unit: text, conditioning_hash, speaker, backend, params_key, boundary_before.
    Only adjacent units and exact settings. No emotional downgrade, no text duplication."""
    groups=[]
    for u in units:
        text=u['text'];key=tuple(u.get(k) for k in ('conditioning_hash','speaker','backend','params_key'))
        join=(compatible and all(key) and groups and groups[-1]['key']==key and u.get('boundary_before')=='continuation' and len(groups[-1]['text'])+1+len(text)<=max_chars)
        if join:groups[-1]['text']+=' '+text;groups[-1]['units'].append(u)
        else:groups.append({'text':text,'key':key,'units':[u]})
    return groups


def missing_pause_frames(target_ms,tail_real,head_real,already_inserted,sr=24000):
    """Only measured non-speech lengths. No guessing from waveform zeros; no trimming."""
    if not np.isfinite(target_ms) or not 0<=target_ms<=3000 or any(not isinstance(n,(int,np.integer)) or n<0 for n in (tail_real,head_real,already_inserted)):raise ValueError('invalid pause data')
    return max(0,round(sr*target_ms/1000)-tail_real-head_real-already_inserted)


def quiet_overlap(left,right,*,left_quiet_frames,right_quiet_frames,allowed_overlap_frames,sr=24000):
    """Optional pre-manifest crossfade, only on independently certified quiet boundaries.
    Returns exact overlap count. Do not apply to a finished manifest without rebuilding it.
    """
    a=audio(left);b=audio(right)
    if any(not isinstance(n,(int,np.integer)) or n<0 for n in (left_quiet_frames,right_quiet_frames,allowed_overlap_frames)):raise ValueError('invalid quiet lengths')
    n=min(left_quiet_frames,right_quiet_frames,allowed_overlap_frames,len(a),len(b),round(sr*.015))
    if n<2 or rms_db(a[-n:])>-38 or rms_db(b[:n])>-38 or max(np.max(abs(a[-n:])),np.max(abs(b[:n])))>.045:return np.concatenate((a,b)),0
    u=np.linspace(0,np.pi/2,n);mix=a[-n:]*np.cos(u)+b[:n]*np.sin(u)
    return np.concatenate((a[:-n],mix,b[n:])).astype(np.float32),n


def calibrate_identity(anchor,approved_generated,*,speaker,style,backend,encoder_key):
    """Use >=5 already human-approved generated samples of the SAME conditions.
    The reference remains immutable. No raw vectors are returned in the calibration report.
    """
    if not all((speaker,style,backend,encoder_key)):raise ValueError('identity provenance required')
    ds=np.asarray([identity_distance(anchor,x) for x in approved_generated],float)
    if len(ds)<5:raise ValueError('at least five approved outputs required')
    med=float(np.median(ds));mad=float(np.median(abs(ds-med)))
    # Conservative engineering warning, not a biometric acceptance threshold.
    limit=float(min(2.,max(np.percentile(ds,95),med+3*1.4826*mad)+.02))
    return {'speaker':speaker,'style':style,'backend':backend,'encoder_key':encoder_key,'count':len(ds),'median_distance':med,'warning_distance':limit}


def inspect_identity(anchor,generated,calibration,*,speaker,style,backend,encoder_key):
    distance=identity_distance(anchor,generated)
    keys=dict(speaker=speaker,style=style,backend=backend,encoder_key=encoder_key)
    if not calibration or any(calibration.get(k)!=v for k,v in keys.items()):return {'status':'unrated','distance':distance,'reason':'no_matching_calibration'}
    threshold=float(calibration['warning_distance'])
    if not np.isfinite(threshold) or not 0<=threshold<=2:raise ValueError('invalid calibration')
    return {'status':'review' if distance>threshold else 'within_calibrated_range','distance':distance,'threshold':threshold,'perceptual_identity_verified':False}
