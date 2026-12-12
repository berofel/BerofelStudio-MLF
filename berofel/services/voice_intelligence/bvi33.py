"""BVI 3.3 alpha: post-DSP protected cleanup at native 24 kHz. No model or UI."""
from dataclasses import dataclass, asdict
import hashlib, time, re, unicodedata
import numpy as np
from .bvi32.core import (audio, Frames, Region, Segment, validate_segments, db,
                         EPS, frame_envelope, noise_frames)
from .bvi32.master import master

VERSION = '3.3-alpha.1'
SR = 24000
BANDS = ((50,150),(150,300),(300,600),(600,1200),(1200,2400),
         (2400,4800),(4800,8000),(8000,11500))

@dataclass(frozen=True)
class Config:
    denoise_db: float = 9.0
    eq: bool = True
    compress: bool = True
    continuity: bool = True
    mastering: bool = False  # host chooses ONE final master
    target_lufs: float = -16.0
    max_seconds: float = 600.0

@dataclass(frozen=True)
class Word:
    start: int
    end: int
    text: str = ''  # already matched to expected text; offsets on INPUT samples

@dataclass
class Result:
    audio: np.ndarray
    report: dict


def _interval(a,b,n):
    if not isinstance(a,(int,np.integer)) or not isinstance(b,(int,np.integer)) or not 0<=a<b<=n:
        raise ValueError('invalid sample interval')
    return int(a),int(b)


def _mask(f, intervals, full=True):
    m=np.zeros(len(f.centers),bool)
    for a,b in intervals:
        a,b=_interval(a,b,len(f.x))
        m |= f.inside(a,b) if full else ((f.centers+f.nfft//2>a)&(f.centers-f.nfft//2<b))
    return m


def _sample_mask(f, intervals):
    return _mask(f,intervals,False)


def pitch_probe(x, *, floor=35., ceiling=600., max_frames=480):
    """Fixed-overlap YIN difference using FFT correlation, reference-only sparse frames.
    Three periods in the comparison part, plus max lag. No zero F0 for unvoiced.
    Raw periodicity is a proxy; not a clinical roughness/HNR measurement.
    """
    x=audio(x)
    if not 30<=floor<ceiling<=800 or not isinstance(max_frames,int) or max_frames<1:
        raise ValueError('pitch range')
    lagmax=int(np.ceil(SR/floor)); lagmin=max(2,int(np.floor(SR/ceiling)))
    base=3*lagmax; size=base+lagmax
    if len(x)<size:return {'f0_hz':[],'periodicity':[],'centers':[],'cmnd':[],'examined':0,'evaluated_centers':[],'window_ms':size/SR*1000}
    starts=np.arange(0,len(x)-size+1,round(.03*SR))
    if len(starts)>max_frames:starts=starts[np.linspace(0,len(starts)-1,max_frames,dtype=int)]
    f0=[]; periodic=[]; centers=[]; confid=[]; examined=0; evaluated=[]
    nfft=1<<(2*size-1).bit_length()
    for offset in starts:
        z=x[offset:offset+size].astype(np.float64);z-=z.mean()
        if np.sqrt(np.mean(z*z))<10**(-62/20):continue
        examined+=1; evaluated.append(int(offset+size//2)); a=z[:base]; ea=np.dot(a,a)
        # dot(a,z[t:t+base]) for each nonnegative lag
        c=np.fft.irfft(np.conj(np.fft.rfft(a,nfft))*np.fft.rfft(z,nfft),nfft)[:lagmax+1]
        cs=np.r_[0.,np.cumsum(z*z)];lags=np.arange(lagmax+1)
        eb=cs[base+lags]-cs[lags]
        d=np.maximum(ea+eb-2*c,0);cm=np.ones_like(d)
        cm[1:]=d[1:]*lags[1:]/np.maximum(np.cumsum(d[1:]),EPS)
        candidates=np.flatnonzero((cm[1:-1]<=cm[:-2])&(cm[1:-1]<cm[2:]))+1
        candidates=candidates[(candidates>=lagmin)&(candidates<=lagmax)]
        good=candidates[cm[candidates]<.22]
        if not len(good):continue
        k=int(good[0]);r=float(c[k]/max(np.sqrt(ea*eb[k]),EPS))
        if r<.65:continue
        den=cm[k-1]-2*cm[k]+cm[k+1]
        off=float(np.clip(.5*(cm[k-1]-cm[k+1])/den,-.5,.5)) if den>EPS else 0.
        hz=SR/(k+off)
        if not floor*.98<=hz<=ceiling*1.02:continue
        f0.append(float(hz));periodic.append(float(np.clip(r,0,1)));centers.append(int(offset+size//2));confid.append(float(cm[k]))
    return {'f0_hz':f0,'periodicity':periodic,'centers':centers,'cmnd':confid,'examined':examined,'evaluated_centers':evaluated,'window_ms':size/SR*1000}


def _stats(v):
    v=np.asarray(v,float)
    if not len(v):return None
    m=float(np.median(v));return {'median':m,'p10':float(np.percentile(v,10)),
        'p90':float(np.percentile(v,90)),'mad':float(np.median(abs(v-m)))}


def _features(f):
    p=f.power; total=np.maximum(p[:,(f.freq>=50)&(f.freq<11500)].sum(axis=1),EPS)
    b=np.stack([db(p[:,(f.freq>=a)&(f.freq<b)].sum(axis=1)/total) for a,b in BANDS],axis=1)
    hi=p[:,(f.freq>=4800)&(f.freq<10000)].sum(axis=1);lo=p[:,(f.freq>=300)&(f.freq<4800)].sum(axis=1)
    return b, db((hi+EPS)/(lo+EPS))


def calibrate_voice(reference, *, speaker, backend, model_key, reference_key,
                    speech_regions, style='neutral', comparable=False):
    """Authorized, clean reference only. Regions must contain speech, not whole noisy file.
    comparable=True only if matched phonetic coverage/style to the generated text;
    otherwise register and texture still useful, EQ stays off.
    """
    x=audio(reference)
    if not all((speaker,backend,model_key,reference_key,style)):raise ValueError('provenance required')
    if len(x)>SR*120:raise ValueError('reference maximum 120s; choose approved windows')
    regions=[_interval(a,b,len(x)) for a,b in speech_regions]
    regions.sort()
    if not regions or any(b>c for (_,b),(c,_) in zip(regions,regions[1:])):raise ValueError('invalid speech regions')
    # Broad first pass; choose voice-specific range, never derive F0 from amplitude.
    probe=pitch_probe(x); keep=np.array([any(a<=t-probe['window_ms']*SR/2000 and t+probe['window_ms']*SR/2000<=b for a,b in regions) for t in probe['centers']],bool)
    v=np.asarray(probe['f0_hz'])[keep]; r=np.asarray(probe['periodicity'])[keep]
    if len(v)>=12:
        low=float(np.clip(np.percentile(v,10)*.55,35,150));high=float(np.clip(np.percentile(v,90)*1.9,200,800))
        p2=pitch_probe(x,floor=low,ceiling=high)
        m=np.array([any(a<=t-p2['window_ms']*SR/2000 and t+p2['window_ms']*SR/2000<=b for a,b in regions) for t in p2['centers']],bool)
        v2=np.asarray(p2['f0_hz'])[m];r2=np.asarray(p2['periodicity'])[m]
        # Do not accept octave-jump regression on the narrowed analysis.
        if len(v2)>=12 and abs(12*np.log2(np.median(v2)/np.median(v)))<3:v,r=v2,r2
    else:low,high=35.,600.
    f=Frames.build(x);selected=_mask(f,regions)&(f.level>-65)
    bands,sib=_features(f); fs=_stats(v);rs=_stats(r)
    # Labels are engineering buckets only; controls use continuous values.
    examined_local=sum(any(a<=t-probe['window_ms']*SR/2000 and t+probe['window_ms']*SR/2000<=b for a,b in regions) for t in probe['evaluated_centers'])
    reliable=len(v)>=12 and int(keep.sum())/max(examined_local,1)>=.15
    median=fs['median'] if reliable else None
    label='indeterminado' if median is None else ('grave' if median<110 else ('aguda' if median>190 else 'media'))
    # Low periodicity is uncertain, not evidence of noise or a medical diagnosis.
    coverage=float(int(keep.sum())/max(examined_local,1))
    texture='indeterminada' if not reliable else ('irregular_ou_mista' if rs['p10']<.85 or coverage<.65 else 'periodica')
    return dict(version=VERSION,speaker=speaker,backend=backend,model_key=model_key,reference_key=reference_key,
        style=style,comparable=bool(comparable),register=label,f0=fs,periodicity=rs,
        pitch_reliable=bool(reliable),pitch_floor_hz=low,pitch_ceiling_hz=high,
        texture=texture,periodic_frame_fraction=coverage,pitch_frames=int(len(v)),spectral_frames=int(selected.sum()),
        band_stats=[_stats(bands[selected,i]) for i in range(len(BANDS))],
        sibilance=_stats(sib[selected]),level=_stats(f.level[selected]),
        pcm_sha256=hashlib.sha256(x.astype('<f4').tobytes()).hexdigest())


def parameters(profile):
    reliable=bool(profile and profile.get('pitch_reliable') and profile.get('f0'))
    f=float(profile['f0']['median']) if reliable else None
    irregular=(not reliable or profile.get('texture')!='periodica')
    # More protection as F0 falls; never boost/cut based on pitch alone.
    low=float(np.clip((160-f)/100,0,1)) if f is not None else 1.
    uncertainty=1. if irregular else 0.
    return {'speech_cap_db':float(np.clip(4.5-1.2*low-1.1*uncertainty,1.5,4.5)),
            'tail_cap_db':1.0,'eq_cap_db':1.5 if irregular else 2.,
            'compress_cap_db':1.0 if irregular else 1.5,
            'low_register_protection':low,'texture_uncertain':bool(irregular)}


def _verified_noise(f, segments, regions, words, asr_complete=False):
    selected=np.zeros(len(f.centers),bool)
    wm=_sample_mask(f,[(max(0,w.start-2400),min(len(f.x),w.end+2400)) for w in words])
    for r in regions:
        a,b=_interval(r.start,r.end,len(f.x))
        if r.source not in ('measured_no_speech','verified_raw_tail'):raise ValueError('noise provenance')
        if not any(s.real_start is not None and s.real_start<=a<b<=s.real_end for s in segments):raise ValueError('noise outside real source')
        # Caller verifies non-speech and excludes breath. Zeros cannot train noise estimate.
        selected |= f.inside(a,b)&(f.level>-78)&(f.level<-25)&~wm
    source='verified_intervals'
    if selected.sum()<12 and asr_complete and words:
        # Reuse the existing stationary-edge heuristic ONLY with complete, mapped
        # recognition of every segment; exclude an additional 180ms around words.
        auto,kind=noise_frames(f,segments,())
        if kind=='heuristic_stationary_edges':
            near=_sample_mask(f,[(max(0,w.start-4320),min(len(f.x),w.end+4320)) for w in words])
            auto &= ~near
            selected=auto;source='heuristic_asr_gap'
    if selected.sum()<12:return selected,None,'insufficient_verified_noise'
    spread=float(np.ptp(np.percentile(f.level[selected],[10,90])))
    if spread>8:return selected,None,'noise_nonstationary'
    p=f.power[selected]; noise=np.median(p,axis=0)*1.25
    # Heterogeneous spectral profiles: do not force same noise estimate on entire narration.
    norm=p/np.maximum(p.sum(axis=1,keepdims=True),EPS)
    splits=np.array_split(norm,2); med=[np.median(a,axis=0) for a in splits]
    med=[a/max(a.sum(),EPS) for a in med]
    if np.sum(abs(med[0]-med[1]))>.8:return selected,None,'noise_spectral_mismatch'
    return selected,noise,source


def _protection(f, segments, words, quiet, params):
    cap=np.full(len(f.centers),params['speech_cap_db'],np.float32)
    cap[quiet]=12.
    tails=[]
    for s in segments:
        a=s.real_start if s.real_start is not None else s.start
        b=s.real_end if s.real_end is not None else s.end
        # Protect physical tail plus last recognized word (even before a natural pause).
        tails.append((max(a,b-round(.60*SR)),b))
        ws=[w for w in words if a<=w.start<w.end<=b]
        if ws:
            e=max(w.end for w in ws);tails.append((max(a,e-round(.60*SR)),min(b,e+round(.12*SR))))
        # Quiet acoustic edges not assumed speech-free just because low RMS.
        local=f.inside(a,b)
        if local.any():
            med=float(np.median(f.level[local])); weak=local&(f.level<med-18)&~quiet
            cap[weak]=np.minimum(cap[weak],1.5)
    if not segments:tails=[(max(0,len(f.x)-round(.60*SR)),len(f.x))]
    tail=_sample_mask(f,tails)&~quiet
    cap[tail]=np.minimum(cap[tail],params['tail_cap_db'])
    for w in words:
        m=_sample_mask(f,[(max(0,w.start-2400),min(len(f.x),w.end+2400))]); cap[m]=np.minimum(cap[m],params['speech_cap_db'])
    return cap,tails


def _smooth(mask, floor):
    prev=np.ones(mask.shape[1],np.float32)
    for i,g in enumerate(mask):
        g=g.copy();g[1:-1]=.2*g[:-2]+.6*g[1:-1]+.2*g[2:]
        a=np.where(g>prev,.15,.72)
        # Clamp AFTER smoothing: never inherit deep suppression into a protected frame.
        prev=np.maximum(floor[i],a*prev+(1-a)*g).astype(np.float32);mask[i]=prev
    return mask


def tail_guard(before, after, tails, *, max_loss_db=1.6):
    """Length-preserving stages only. Coherent projection is a conservative proxy,
    not ASR. Reject whole candidate on excessive local attenuation or phase change.
    """
    x=audio(before); y=audio(after)
    if len(x)!=len(y):return {'ok':False,'reason':'length_changed'}
    worst=0.;checked=0; step=round(.02*SR)
    for a,b in tails:
        a,b=_interval(a,b,len(x))
        for i in range(a,b,step):
            u=x[i:min(b,i+step)].astype(float);v=y[i:min(b,i+step)].astype(float)
            energy=np.dot(u,u)
            if len(u)<step//2 or energy/len(u)<10**(-75/10):continue
            # Retains coherent signal even if broadband energy decreases.
            gain=np.dot(u,v)/max(energy,EPS)
            loss=-20*np.log10(max(gain,1e-8));worst=max(worst,float(loss));checked+=1
    return {'ok':worst<=max_loss_db,'worst_coherent_loss_db':worst,'checked_windows':checked,
            'reason':'within_proxy_limit' if worst<=max_loss_db else 'tail_attenuation_or_phase_change'}


def _accept(x,y,tails,limit=1.6):
    if len(y)!=len(x) or not np.isfinite(y).all() or np.max(abs(y))>max(np.max(abs(x))+1e-6,1.):
        return x.copy(),{'ok':False,'reason':'invalid_output'}
    guard=tail_guard(x,y,tails,max_loss_db=limit)
    return (y if guard['ok'] else x.copy()),guard


def _profile_match(p, speaker, style, backend, model_key):
    return bool(p and p.get('version')==VERSION and p.get('speaker')==speaker and
                p.get('style')==style and p.get('backend')==backend and p.get('model_key')==model_key)


def process(x, segments=(), noise_regions=(), *, words=(), profiles=(), backend,
            model_key, config=Config(), ffmpeg=None, cancel=None, asr_complete=False):
    """Replace BVI32 post-stage, not stack on top. Input = assembled BVI31 pre-master.
    No trimming, no speed/pitch changes, no new model. Profiles selected by exact provenance.
    """
    x=audio(x);t=time.perf_counter();segments=validate_segments(segments,len(x));words=list(words); profiles=list(profiles)
    if not backend or not model_key:raise ValueError('runtime provenance required')
    keys=[tuple(p.get(k) for k in ('speaker','style','backend','model_key')) for p in profiles]
    if len(set(keys))!=len(keys):raise ValueError('ambiguous profile calibration')
    for w in words:_interval(w.start,w.end,len(x))
    if not (0<=config.denoise_db<=12 and 0<config.max_seconds<=600 and -30<=config.target_lufs<=-12):raise ValueError('config')
    report={'version':VERSION,'operations':[],'frames':len(x),'sample_rate':SR,'time_mapping':'identity_samples',
            'content_verified':False,'identity_verified':False,'emotion_verified':False,'config':asdict(config)}
    def check():
        if cancel and cancel():raise InterruptedError('cancelled')
    if len(x)>SR*config.max_seconds:report.update(status='review',reason='duration_limit');return Result(x.copy(),report)
    check();f=Frames.build(x);segments=list(segments)
    # Profile by segment; a missing style calibration may use neutral only for protection, never EQ.
    chosen=[]
    for s in segments:
        exact=next((p for p in profiles if _profile_match(p,s.speaker,s.style,backend,model_key)),None)
        base=exact or next((p for p in profiles if _profile_match(p,s.speaker,'neutral',backend,model_key)),None)
        chosen.append((s,exact,parameters(base)))
    global_params=parameters(None);quiet,noise,source=_verified_noise(f,segments,noise_regions,words,asr_complete=asr_complete)
    cap,tails=_protection(f,segments,words,quiet,global_params)
    # Exclude only the interiors of actually selected, verified acoustic noise runs
    # from the tail proxy. Keep margins and any word-overlapping frames protected.
    runs=np.split(np.flatnonzero(quiet),np.where(np.diff(np.flatnonzero(quiet))>1)[0]+1)
    exclusions=[(int(f.centers[r[0]]),int(f.centers[r[-1]])) for r in runs if len(r)>=3] if source=='verified_intervals' else []
    protected=[]
    for a,b in tails:
        pieces=[(a,b)]
        for c,d in exclusions:
            pieces=[part for u,v in pieces for part in ((u,min(v,c)),(max(u,d),v)) if part[0]<part[1]] if c<b and d>a else pieces
        protected.extend(pieces)
    tails=protected
    for s,exact,par in chosen:
        loc=f.inside(s.start,s.end)&~quiet
        # Raise only ordinary speech cap, never tail/weak protection.
        ordinary=loc&(cap>1.5);cap[ordinary]=par['speech_cap_db']
    report['profiles']=[{'start':s.start,'style':s.style,'register':p.get('register') if p else None,'parameters':par,'matched_style_calibration':bool(p and p.get('comparable'))} for s,p,par in chosen]
    report['noise_profile']=source;y=x.copy()
    if noise is not None and config.denoise_db>0:
        max_db=min(config.denoise_db,6.) if source=='heuristic_asr_gap' else config.denoise_db
        floors=10**(-np.minimum(cap,max_db)/20)[:,None]
        mask=np.maximum(floors,1-noise[None,:]/np.maximum(f.power,EPS)).astype(np.float32)
        # Do not attenuate strong spectral components more than ~0.45 dB.
        mask=np.where(f.power>20*noise[None,:],np.maximum(mask,.95),mask).astype(np.float32)
        check();candidate=f.render(_smooth(mask,floors));del mask
        out=Frames.build(candidate,SR,spectral=False);reduction=float(np.median(f.level[quiet]-out.level[quiet]))
        z,g=_accept(y,candidate,tails);ok=g['ok'] and reduction>=1.
        if ok:y=z
        report['operations'].append(dict(type='denoise',status='applied' if ok else 'rejected',quiet_reduction_db=reduction,tail_guard=g))
    else:report['operations'].append(dict(type='denoise',status='skipped',reason=source if noise is None else 'disabled'))
    del f;check()
    # Calibrated EQ/de-esser per style, one continuous STFT; attenuation only, tails protected.
    if config.eq and any(p and p.get('comparable') and p.get('spectral_frames',0)>=30 for _,p,_ in chosen):
        f=Frames.build(y);bands,sib=_features(f);mask=np.ones_like(f.power);freq=f.freq
        mids=np.array([np.sqrt(a*b) for a,b in BANDS]);changes=[]
        for s,p,par in chosen:
            if not p or not p.get('comparable') or p.get('spectral_frames',0)<30:continue
            ref=p.get('band_stats');ss=p.get('sibilance');local=f.inside(s.start,s.end)&(f.level>-55)
            if local.sum()<30 or not ss or not ref or any(v is None for v in ref):continue
            target=np.array([v['median'] for v in ref]);tol=np.maximum(2.,np.array([3*1.4826*v['mad'] for v in ref]))
            g=-np.clip(.3*(np.median(bands[local],axis=0)-target-tol),0,par['eq_cap_db'])
            curve=np.interp(np.log2(np.maximum(freq,35)),np.log2(mids),g,left=0,right=0)
            idx=np.flatnonzero(local);excess=np.clip(.25*(sib[idx]-ss['p90']-3),0,1.5)
            shape=np.interp(freq,[0,3500,4800,9000,11000,12000],[0,0,1,1,0,0])
            mask[idx]=10**(np.maximum(-2.,curve[None,:]-excess[:,None]*shape)/20)
            changes.append({'start':s.start,'band_gain_db':g.tolist()})
        # A 0.5 dB cap for the EQ stage in final regions, combined guard below.
        tail=_sample_mask(f,tails);floor=np.where(tail,10**(-.5/20),10**(-2/20))[:,None]
        candidate=f.render(_smooth(np.maximum(mask,floor),floor));del mask,f
        z,g=_accept(y,candidate,tails,limit=.8)
        if g['ok']:y=z
        report['operations'].append(dict(type='matched_eq',status='applied' if changes and g['ok'] else 'skipped_or_rejected',changes=changes,tail_guard=g))
    else:report['operations'].append(dict(type='matched_eq',status='skipped',reason='no_comparable_style_reference_or_disabled'))
    check()
    # Compression never adds makeup, never attacks soft tails. No global automatic level matching.
    if config.compress:
        f=Frames.build(y,SR,spectral=False);goal=np.zeros_like(f.level);plans=[]
        for s,p,par in chosen:
            sel=f.inside(s.start,s.end);active=sel&(f.level>-55)
            if active.sum()<30:continue
            l=f.level[active];dynamic=float(np.ptp(np.percentile(l,[10,95])));threshold=float(np.percentile(l,85))
            ratio=float(np.clip(1+max(0,dynamic-25)/15,1,2.0))
            goal[sel]=-np.minimum(par['compress_cap_db'],np.maximum(0,f.level[sel]-threshold)*(1-1/ratio))
            plans.append({'start':s.start,'threshold':threshold,'ratio':ratio})
        tail=_sample_mask(f,tails);goal[tail]=0.;g=np.zeros_like(goal);prev=0.
        for i,v in enumerate(goal):
            a=np.exp(-f.hop/(SR*(.015 if v<prev else .18)));prev=a*prev+(1-a)*v;g[i]=max(prev,-.15) if tail[i] else prev
        candidate=frame_envelope(y,f,g);del f
        z,guard=_accept(y,candidate,tails,limit=.4)
        if guard['ok']:y=z
        report['operations'].append(dict(type='compressor',status='applied' if guard['ok'] and np.min(g)<-.01 else 'skipped_or_rejected',plans=plans,tail_guard=guard))
    check()
    if config.continuity and segments:
        # Same BVI32 residual-level principle, but no automatic fades on quiet speech.
        ff=Frames.build(y,SR,spectral=False);levels=[];groups={}
        for i,seg in enumerate(segments):
            active=ff.inside(seg.start,seg.end)&(ff.level>-55)
            level=float(np.median(ff.level[active])) if active.sum()>=25 else None
            levels.append(level)
            if seg.speaker and seg.target_db is not None and level is not None:
                groups.setdefault(seg.speaker,[]).append(level-seg.target_db)
        candidate=y.copy();changes=[]
        for i,seg in enumerate(segments):
            if len(groups.get(seg.speaker,[]))<3 or levels[i] is None or seg.target_db is None:continue
            gain=float(np.clip(.35*(np.median(groups[seg.speaker])+seg.target_db-levels[i]),-0.7,.7))
            if abs(gain)<.2:continue
            n=seg.end-seg.start;ramp=min(n//2,round(.12*SR));env=np.full(n,gain,np.float32)
            if ramp>1:
                u=np.linspace(0,1,ramp);u=u*u*(3-2*u);env[:ramp]*=u;env[-ramp:]*=u[::-1]
            candidate[seg.start:seg.end]*=10**(env/20)
            changes.append({'start':seg.start,'gain_db':gain})
        z,guard=_accept(y,candidate,tails,limit=.8)
        if guard['ok']:y=z
        report['operations'].append(dict(type='residual_leveler',status='applied' if guard['ok'] and changes else 'skipped_or_rejected',tail_guard=guard,changes=changes))
    check();y,g=_accept(x,y,tails,limit=1.8);report['cumulative_tail_guard']=g
    if not g['ok']:report['operations_rolled_back']=True
    # Preserve relative planned dynamic contrast; only compare original active frames.
    if len(segments)>=2 and not report.get('operations_rolled_back'):
        a=Frames.build(x,SR,spectral=False);b=Frames.build(y,SR,spectral=False);d=[]
        for seg in segments:
            sel=a.inside(seg.start,seg.end)&(a.level>-55)
            if sel.sum()>=25:d.append(float(np.median(b.level[sel]-a.level[sel])))
        spread=float(np.ptp(d)) if len(d)>=2 else None;report['relative_gain_spread_db']=spread
        if spread is not None and spread>2.5:y=x.copy();report['operations_rolled_back']=True;report['rollback']='relative_emotional_contrast'
    if config.mastering:
        # Global linear master changes absolute RMS uniformly; validate separately from local tail guard.
        check();y,r=master(y,SR,ffmpeg,target=config.target_lufs);report['operations'].append({'type':'mastering',**r})
    check()
    if len(y)!=len(x) or not np.isfinite(y).all():y=x.copy();report['operations_rolled_back']=True
    report.update(status='review' if report.get('operations_rolled_back') else ('unchanged' if np.array_equal(x,y) else 'processed_unverified'),elapsed_seconds=time.perf_counter()-t)
    return Result(y,report)


def _tokens(text):
    return re.findall(r'[^\W_]+',unicodedata.normalize('NFC',text).casefold(),flags=re.UNICODE)


def _wer(a,b):
    d=list(range(len(b)+1))
    for i,x in enumerate(a,1):
        z=[i]
        for j,y in enumerate(b,1):z.append(min(z[-1]+1,d[j]+1,d[j-1]+(x!=y)))
        d=z
    return d[-1]/max(1,len(a))


def content_gate(expected, raw_asr, final_asr):
    """Use same existing PT-BR normalizer before calling. ASR evidence, not certainty.
    No automatic approval of an already incomplete raw segment. No retry instruction
    based solely on ambiguous ASR. Caller confirms with repeat/inspection when needed.
    """
    a=_tokens(expected);b=_tokens(raw_asr or '');c=_tokens(final_asr or '')
    if not a or not b or not c:return {'status':'review','reason':'missing_asr_evidence'}
    k=min(3,len(a));wr=_wer(a,b);wf=_wer(a,c)
    if b[-k:]!=a[-k:]:return {'status':'review_raw','reason':'raw_suffix_mismatch','raw_wer':wr,'final_wer':wf}
    if c[-k:]!=a[-k:] or wf>wr+1e-9:return {'status':'reject_candidate','reason':'new_asr_divergence','raw_wer':wr,'final_wer':wf}
    if wf>0 or wr>0:return {'status':'review','reason':'remaining_asr_divergence','raw_wer':wr,'final_wer':wf}
    return {'status':'asr_no_new_divergence','raw_wer':wr,'final_wer':wf,'perceptual_verified':False}


def inspect_clicks(x, *, limit=200):
    """Detect candidate isolated impulses, not every plosive or creaky glottal pulse.
    This is diagnostic only; never interpolate solely because a peak is high.
    """
    x=audio(x);a=x.astype(np.float64);d=np.diff(a);ids=np.flatnonzero((d[:-1]*d[1:]<0)&(np.minimum(abs(d[:-1]),abs(d[1:]))>.025))+1
    result=[];h=round(.004*SR);h2=round(.0005*SR)
    for i in ids:
        if i<h or i+h>=len(a):continue
        lo=d[i-h:i-h2];hi=d[i+h2:i+h];ctx=np.r_[lo,hi];med=np.median(ctx);mad=np.median(abs(ctx-med))
        local=max(.001,1.4826*mad,float(np.percentile(abs(ctx),90))*.35)
        peak=min(abs(d[i-1]),abs(d[i]));return_error=abs(a[i-1]-a[i+1])
        if peak>12*local and return_error<peak*.2:
            result.append({'sample':int(i),'strength':float(peak/local)})
            if len(result)>=limit:break
    return result


def repair_introduced_clicks(before, after, *, same_sample_mapping=False):
    """Automatic repair only when a phase-coherent earlier stage proves a NEW
    isolated spike; otherwise leave unchanged. Not for raw Qwen or time/pitch change.
    """
    x=audio(before);y=audio(after)
    if not same_sample_mapping or len(x)!=len(y):return y.copy(),{'status':'review','reason':'no_exact_mapping'}
    z=y.copy();positions=[];h=round(.004*SR)
    for q in inspect_clicks(y):
        i=q['sample'];u=np.r_[x[i-h:i-2],x[i+3:i+h]].astype(float);v=np.r_[y[i-h:i-2],y[i+3:i+h]].astype(float)
        den=np.dot(u,u)
        if den<1e-10:continue
        gain=np.dot(u,v)/den
        if not .75<=gain<=1.1:continue
        if np.linalg.norm(v-gain*u)> .08*max(np.linalg.norm(v),1e-8):continue
        predicted=float(x[i]*gain);jump=min(abs(float(y[i]-y[i-1])),abs(float(y[i]-y[i+1])))
        if abs(float(y[i])-predicted)<.8*jump or abs(predicted-float(y[i-1]))>.25*jump or abs(predicted-float(y[i+1]))>.25*jump:continue
        z[i]=predicted;positions.append(i)
    return z,{'status':'applied' if positions else 'unchanged','repaired_samples':positions,'length_preserved':True}
