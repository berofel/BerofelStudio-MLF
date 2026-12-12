"""Clone Fidelity Engine 3.4. Deterministic CPU tools; no neural weights, UI or IO to network.
All PCM is mono float, 24 kHz. Host provides Qwen/Parakeet/VAD and authoritative provenance.
"""
from dataclasses import dataclass, asdict
import hashlib, json, os, re, tempfile, unicodedata
from pathlib import Path
import numpy as np

VERSION = '3.4-alpha.1'
SR = 24000
EPS = 1e-15
BANDS = ((50,150),(150,300),(300,600),(600,1200),(1200,2400),(2400,4800),(4800,8000),(8000,11500))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest_ok(s):
    return isinstance(s,str) and re.fullmatch('[0-9a-f]{64}',s) is not None


def key(value):
    return sha(json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8'))


def pcm(x):
    a=np.asarray(x)
    if a.ndim!=1 or a.dtype.kind!='f' or not a.size or not np.isfinite(a).all() or np.max(np.abs(a))>1.000001:
        raise ValueError('PCM mono float normalizado, finito, não vazio')
    return np.asarray(a,dtype=np.float32)


def pcm_hash(x):
    return sha(pcm(x).astype('<f4').tobytes())


def vector(raw):
    if not isinstance(raw,(bytes,bytearray)) or len(raw)!=4096:
        raise ValueError('esperado .bin raw float32 LE 1024 do encoder 0.6B verificado')
    v=np.frombuffer(raw,dtype='<f4').astype(np.float64)
    if not np.isfinite(v).all() or np.linalg.norm(v)<1e-8:
        raise ValueError('embedding inválido')
    return v


def unit(v):
    return v/np.linalg.norm(v)


def cosine(a,b):
    return float(np.clip(unit(vector(a))@unit(vector(b)),-1,1))


def vector_bytes(x):
    out=np.asarray(x,dtype='<f4').tobytes();vector(out);return out


@dataclass(frozen=True)
class Scope:
    """Fingerprint all inputs; no defaults for hashes or backend."""
    voice_id: str
    reference_set_sha: str
    approved_embedding_sha: str
    encoder_sha: str
    model_sha: str
    executable_sha: str
    frontend_sha: str
    sampling_sha: str
    emotion_sha: str
    dsp_sha: str
    backend: str
    language: str
    transport: str
    def __post_init__(self):
        for n,v in asdict(self).items():
            if n.endswith('_sha'):
                if not digest_ok(v):raise ValueError(n)
            elif not isinstance(v,str) or not v.strip():raise ValueError(n)
    @property
    def id(self):return key({'version':VERSION,**asdict(self)})


def intervals(spans,n):
    out=[]
    for a,b in spans:
        if not isinstance(a,(int,np.integer)) or not isinstance(b,(int,np.integer)) or not 0<=a<b<=n:raise ValueError('intervalo inválido')
        out.append((int(a),int(b)))
    out.sort();merged=[]
    for a,b in out:
        if merged and a<=merged[-1][1]:merged[-1]=(merged[-1][0],max(b,merged[-1][1]))
        else:merged.append((a,b))
    return merged


def intersects(a,b,spans):return any(a<d and b>c for c,d in spans)


def energy(x):return float(np.mean(np.square(x,dtype=np.float64)))


def db(p):return float(10*np.log10(max(float(p),EPS)))


def tokens(t):return re.findall(r'[^\W_]+',unicodedata.normalize('NFC',t or '').casefold())


def word_error(expected,actual):
    a,b=tokens(expected),tokens(actual)
    if not a or not b:return None
    d=list(range(len(b)+1))
    for i,w in enumerate(a,1):
        r=[i]
        for j,v in enumerate(b,1):r.append(min(d[j]+1,r[-1]+1,d[j-1]+(w!=v)))
        d=r
    k=min(3,len(a));return {'wer':d[-1]/len(a),'suffix_ok':a[-k:]==b[-k:],'exact':a==b}


def robust(v):
    a=np.asarray(v,dtype=float)
    if a.ndim!=1 or not len(a) or not np.isfinite(a).all():raise ValueError('estatística inválida')
    m=float(np.median(a));return {'median':m,'mad':float(np.median(abs(a-m))),'p10':float(np.quantile(a,.1)),'p90':float(np.quantile(a,.9)),'n':len(a)}


def reference_stats(x, speech_spans, noise_spans=(), *, verified_single_speaker=False, transcript=None, transcript_reviewed=False):
    """No speaker/phoneme inference: trusted host supplies VAD and reviewed reference labels.
    Noise spans must be actual recorded non-speech, never inserted zero padding.
    """
    x=pcm(x);n=len(x);s=intervals(speech_spans,n);q=intervals(noise_spans,n)
    if n>120*SR:raise ValueError('reference >120s; select windows first')
    if any(intersects(a,b,s) for a,b in q):raise ValueError('speech/noise overlap')
    count=sum(b-a for a,b in s);active=np.concatenate([x[a:b] for a,b in s]) if s else np.empty(0,np.float32)
    # Digital zero spans and too-short noise windows are not a noise sample.
    nq=[energy(x[a:b]) for a,b in q if b-a>=int(.08*SR) and np.count_nonzero(x[a:b])/(b-a)>.9 and energy(x[a:b])>10**(-85/10)]
    snr=None
    if len(nq)>=2 and count:
        p=float(np.median(nq));spread=max(map(db,nq))-min(map(db,nq))
        if spread<=8:snr=db(max(energy(active)-p,EPS))-db(p)
    clip=float(np.mean(np.abs(active)>=.999)) if count else 1.
    w=tokens(transcript) if transcript_reviewed else []
    # Fixed-length reviewed lexical proxy, not a phoneme count; no ranking advantage for mere duration.
    diversity=float(np.mean([len(set(w[i:i+20]))/20 for i in range(0,len(w)-19,20)])) if len(w)>=20 else None
    return {'pcm_sha':pcm_hash(x),'seconds':n/SR,'speech_seconds':count/SR,'speech_fraction':count/n,
            'rms_dbfs':db(energy(active)) if count else None,'clip_fraction':clip,'snr_proxy_db':snr,
            'lexical_diversity_proxy':diversity,'single_speaker_verified':bool(verified_single_speaker),'transcript_reviewed':bool(transcript_reviewed and w)}


def windows(x, speech_spans, lengths=(10,20,30,45), max_candidates=24):
    """Propose contiguous windows only, aligned to trusted speech interval edges where possible.
    Host MUST review boundary integrity/transcript before extracting ICL codes.
    No concatenation of distant snippets or removal of interior pauses.
    """
    x=pcm(x);n=len(x);sp=intervals(speech_spans,n)
    if not 1<=max_candidates<=64:raise ValueError('candidate budget')
    starts=sorted({0,*[max(0,a-int(.15*SR)) for a,b in sp]})
    if len(starts)>32:starts=[starts[i] for i in np.linspace(0,len(starts)-1,32,dtype=int)]
    candidates=[]
    for length in lengths:
        if not 5<=length<=60:raise ValueError('window length')
        target=int(length*SR)
        choices=[]
        for a in starts:
            b=min(n,a+target)
            # seek actual end of speech and keep 150ms; do not cut a speech interval
            ends=[min(n,v+int(.15*SR)) for u,v in sp if a+target*.65<=v<=b]
            if ends:b=ends[-1]
            if b-a<5*SR or any(u<b<v for u,v in sp) or any(u<a<v for u,v in sp):continue
            cov=sum(max(0,min(v,b)-max(u,a)) for u,v in sp)/(b-a)
            if cov>=.4:choices.append((a,b,cov))
        choices.sort(key=lambda z:(-z[2],abs(z[1]-z[0]-target),z[0]))
        candidates.extend(choices[:max(1,max_candidates//len(lengths))])
    unique={ (a,b):c for a,b,c in candidates }
    return [{'start':a,'end':b,'speech_fraction':c,'boundary_review_required':True} for (a,b),c in list(unique.items())[:max_candidates]]


def rank_references(items):
    """items: dicts reference_stats + id + optional independent anchor_similarity [0,1].
    Missing metrics do not become zero or perfect. Rank only with comparable common metrics.
    Returns proposals, not approved enrollment.
    """
    rows=[]
    for r in items:
        if not r['single_speaker_verified'] or r['speech_seconds']<5 or r['clip_fraction']>.005 or r['rms_dbfs'] is None or r['rms_dbfs']< -55:continue
        fields={'coverage':min(1,r['speech_fraction']/.8),'clipping':float(np.clip(1-r['clip_fraction']/.005,0,1)),
                'noise':None if r['snr_proxy_db'] is None else float(np.clip((r['snr_proxy_db']-8)/25,0,1)),
                'diversity':r.get('lexical_diversity_proxy'),'identity':r.get('anchor_similarity')}
        if any(v is not None and (not np.isfinite(v) or not 0<=v<=1) for v in fields.values()):raise ValueError('reference score')
        rows.append((r,fields))
    if not rows:return []
    weights={'coverage':.20,'clipping':.10,'noise':.25,'diversity':.20,'identity':.25}
    common=[k for k in weights if all(f[k] is not None for _,f in rows)]
    return sorted([{'id':r['id'],'score':sum(weights[k]*f[k] for k in common)/sum(weights[k] for k in common),
                    'metrics_used':common,'missing':[k for k in weights if k not in common],'status':'candidate_only'} for r,f in rows],key=lambda r:(-r['score'],r['id']))


def enrollment_candidates(anchor, references, *, min_anchor_similarity=None, min_pair_similarity=None):
    """references list of (id, raw_bytes, quality_weight), already authorized, same encoder.
    No universal identity threshold. Without approved calibration, only original.
    Return bytes privately to host; never write them to reports.
    """
    a=vector(anchor);out={'approved_original':bytes(anchor)}
    if min_anchor_similarity is None or min_pair_similarity is None:return out,{'status':'thresholds_unknown'}
    if not all(np.isfinite(v) and 0<=v<=1 for v in (min_anchor_similarity,min_pair_similarity)):raise ValueError('threshold')
    if len({r[0] for r in references})!=len(references):raise ValueError('duplicate ids')
    accepted=[];seen=set()
    for ident,raw,w in references:
        v=vector(raw)
        if not np.isfinite(w) or not 0<w<=1:raise ValueError('quality weight')
        h=sha(raw)
        if h in seen:continue
        seen.add(h)
        if unit(v)@unit(a)>=min_anchor_similarity:accepted.append((ident,v,float(w)))
    if len(accepted)<3:return out,{'status':'insufficient_compatible_references','n':len(accepted)}
    u=np.stack([unit(v) for _,v,_ in accepted]);sim=u@u.T
    med=np.array([np.median(np.delete(row,i)) for i,row in enumerate(sim)])
    # all pairwise compatibility is required for fusion; no silently selecting a questionable cluster
    if np.min(sim[np.triu_indices(len(u),1)])<min_pair_similarity:return out,{'status':'inconsistent_references','n':len(accepted)}
    idx=int(np.argmax(med));out['medoid']=vector_bytes(accepted[idx][1])
    weights=np.array([w for _,_,w in accepted]);c=unit(weights@u)*np.median([np.linalg.norm(v) for _,v,_ in accepted])
    if unit(c)@unit(a)>=min_anchor_similarity:out['centroid_candidate']=vector_bytes(c)
    return out,{'status':'candidates_only','n':len(accepted),'medoid_id':accepted[idx][0],'min_pair_similarity':float(np.min(sim[np.triu_indices(len(u),1)]))}


def emotion_candidate(anchor, direction, alpha, *, cosine_floor):
    """Optional offline candidate ONLY, never overrides current BVI31 transform or mutates anchor."""
    x=vector(anchor);d=unit(vector(direction));norm=np.linalg.norm(x)
    if not np.isfinite(alpha) or not 0<=alpha<=.35 or not 0<=cosine_floor<=1:raise ValueError('emotion range')
    def y(s):return unit(x+s*norm*d)*norm
    lo,hi=0.,float(alpha)
    if unit(x)@unit(y(hi))<cosine_floor:
        for _ in range(32):
            m=(lo+hi)/2
            if unit(x)@unit(y(m))>=cosine_floor:lo=m
            else:hi=m
        alpha=lo
    raw=bytes(anchor) if alpha==0 else vector_bytes(y(alpha))
    return raw,{'effective_alpha':float(alpha),'geometry_cosine':cosine(anchor,raw),'anchor_sha':sha(anchor),'output_sha':sha(raw),'candidate_only':True}


def mode_available(mode, *, actual_probe_passed, transcript_reviewed=False, transcript_sha=None, reference_sha=None, codes_reference_sha=None):
    """Help flags alone do not satisfy actual_probe_passed. ICL text/codes bound to same WAV."""
    if mode not in ('xvector','icl'):raise ValueError('mode')
    if not actual_probe_passed:return False
    if mode=='xvector':return True
    return bool(transcript_reviewed and digest_ok(transcript_sha) and digest_ok(reference_sha) and reference_sha==codes_reference_sha)


def features(x, *, max_frames=256):
    """Diagnostics: relative spectrum, 13 MFCC-like coefficients (excluding c0 in comparison).
    Not encoder internals. Native 24k, fixed configuration and sampled frames.
    Use only same text/phonetic region, style, channel, preprocessing and mapping.
    """
    x=pcm(x);N=1024;hop=256
    if not 1<=max_frames<=2048:raise ValueError('frame budget')
    if len(x)<N:return None
    starts=np.arange(0,len(x)-N+1,hop)
    if len(starts)>max_frames:starts=starts[np.linspace(0,len(starts)-1,max_frames,dtype=int)]
    fr=x[starts[:,None]+np.arange(N)];r=np.mean(fr.astype(float)**2,axis=1)
    keep=r>max(10**(-65/10),float(np.quantile(r,.9))*1e-3)
    if np.count_nonzero(keep)<3:return None
    p=np.abs(np.fft.rfft(fr[keep]*np.hanning(N),axis=1))**2
    freq=np.fft.rfftfreq(N,1/SR);p/=np.maximum(p.sum(axis=1,keepdims=True),EPS)
    bands=np.stack([10*np.log10(np.maximum(p[:,(freq>=a)&(freq<b)].sum(axis=1),EPS)) for a,b in BANDS],axis=1)
    mel=lambda f:2595*np.log10(1+f/700)
    hz=lambda m:700*(10**(m/2595)-1)
    edges=hz(np.linspace(mel(50),mel(11500),42));m=np.maximum(0,np.minimum((freq[None,:]-edges[:-2,None])/(edges[1:-1,None]-edges[:-2,None]),(edges[2:,None]-freq[None,:])/(edges[2:,None]-edges[1:-1,None])))
    logmel=np.log(np.maximum(p@m.T,EPS));basis=np.cos(np.pi/40*(np.arange(40)+.5)[None,:]*np.arange(1,14)[:,None])*np.sqrt(2/40)
    mfcc=logmel@basis.T
    return {'bands_db':np.median(bands,axis=0).tolist(),'mfcc':np.median(mfcc,axis=0).tolist(),'rms_dbfs':db(energy(x)),'n':len(p)}


def formants(frame, *, f0_hz, order=24, ceiling=5500):
    """Experimental LPC autocorrelation/Levinson-Durbin, not Praat Burg.
    Call only on reviewed stable vowel spans. Reject uncertain/irregular frames via host.
    Native 24k with default LPC order 24; experimental, not a standardized formant estimator.
    No formant modification. Returns candidates, not assigned F1-F4 labels.
    """
    x=pcm(frame).astype(float)
    if not 35<=f0_hz<=400 or not 8<=order<=32 or not 3500<=ceiling<=6500 or not .025*SR<=len(x)<=.1*SR:return []
    x=x-x.mean();x=np.r_[x[0],x[1:]-.97*x[:-1]]*np.hanning(len(x))
    r=np.array([np.dot(x[:len(x)-i],x[i:]) for i in range(order+1)])
    if r[0]<1e-8:return []
    a=np.array([1.]);e=r[0]*(1+1e-6)
    for k in range(1,order+1):
        v=-(r[k]+np.dot(a[1:],r[k-1:0:-1]))/e
        if not np.isfinite(v) or abs(v)>=.999:return []
        a=np.r_[a,0.]+v*np.r_[0.,a[::-1]];e*=1-v*v
        if e<r[0]*1e-9:return []
    roots=np.roots(a);out=[]
    for z in roots:
        if z.imag<=0 or not 0<abs(z)<1:continue
        f=SR*np.angle(z)/(2*np.pi);bw=-SR*np.log(abs(z))/np.pi
        if 150<=f<=ceiling and 25<=bw<=650:out.append({'hz':float(f),'bandwidth_hz':float(bw)})
    return sorted(out,key=lambda q:q['hz'])


def spectral_delta(a,b):
    if a is None or b is None:return None
    d=np.asarray(a['bands_db'])-np.asarray(b['bands_db']);m=np.asarray(a['mfcc'])-np.asarray(b['mfcc'])
    return {'band_rms_db':float(np.sqrt(np.mean(d*d))),'mfcc_rms':float(np.sqrt(np.mean(m*m))),'band_delta_db':d.tolist()}


def identity_score(output, heldout):
    """Only same encoder, same authorized speaker, genuine held-out WAV embeddings.
    Caller establishes provenance; never accept conditioning vector as output evidence.
    """
    if len(heldout)<2:raise ValueError('need >=2 genuine held-out clips')
    if len(set(map(sha,heldout)))!=len(heldout):raise ValueError('duplicate heldout')
    if sha(output) in set(map(sha,heldout)):raise ValueError('not independent output')
    return float(np.median([cosine(output,h) for h in heldout]))


def calibrate_tolerance(repeated_pairs, *, minimum=.002):
    """Same configuration, same text/style, independent seeds/runs; score differences.
    Explicitly experimental; minimum is a numerical floor, not speaker threshold.
    """
    a=np.asarray(repeated_pairs,dtype=float)
    if a.ndim!=2 or a.shape[1]!=2 or len(a)<6 or not np.isfinite(a).all() or np.max(np.abs(a))>1 or not 0<minimum<=.02:raise ValueError('need >=6 repeat pairs')
    d=np.abs(a[:,1]-a[:,0]);return float(max(minimum,np.quantile(d,.9)))


@dataclass(frozen=True)
class Trial:
    # Match key contains normalized text hash, style/strength plan hash, seed, split and case ID.
    case: str
    text_sha: str
    acting_sha: str
    seed: int
    split: str
    output_sha: str
    identity: float | None
    wer: float | None
    suffix_ok: bool | None
    # These fields represent real observations from held-out QA, not guesses.
    speech_complete: bool | None
    emotion_preserved: bool | None
    clip_fraction: float
    wall_seconds: float
    def __post_init__(self):
        if not self.case or self.split not in ('tune','heldout') or not all(digest_ok(v) for v in (self.text_sha,self.acting_sha,self.output_sha)):raise ValueError('trial provenance')
        if not isinstance(self.seed,int) or not np.isfinite(self.wall_seconds) or self.wall_seconds<0 or not 0<=self.clip_fraction<=1:raise ValueError('trial numeric')
        if self.identity is not None and (not np.isfinite(self.identity) or not -1<=self.identity<=1):raise ValueError('identity')
        if self.wer is not None and (not np.isfinite(self.wer) or self.wer<0):raise ValueError('wer')
    @property
    def pair(self):return (self.case,self.text_sha,self.acting_sha,self.seed,self.split)


def compare_trials(baseline, candidate, *, tolerance, min_heldout=4):
    """Compare only matched jobs. No promotion without actual held-out evidence and human approval.
    Identity must improve beyond measured repeat variability; require no confirmed content/emotion regression.
    Tuning cases are not used in the final score. Baseline defects need separate repair, not false approval.
    """
    if not np.isfinite(tolerance) or not 0<tolerance<=.2 or min_heldout<4:raise ValueError('tolerance')
    b={x.pair:x for x in baseline};c={x.pair:x for x in candidate}
    if len(b)!=len(baseline) or len(c)!=len(candidate) or b.keys()!=c.keys():return {'status':'review','reason':'unmatched_or_duplicate_cases'}
    held=[k for k in b if k[-1]=='heldout'];tune=[k for k in b if k[-1]=='tune']
    if len(held)<min_heldout or len({k[1] for k in held})<2 or len({k[3] for k in held})<2 or {k[1] for k in held}&{k[1] for k in tune}:return {'status':'review','reason':'insufficient_independent_holdout'}
    d=[]
    for k in held:
        x,y=b[k],c[k]
        if any(z is None for z in (x.identity,y.identity,x.wer,y.wer,x.suffix_ok,y.suffix_ok,x.speech_complete,y.speech_complete,y.emotion_preserved)):
            return {'status':'review','reason':'missing_real_evidence'}
        if not x.speech_complete or not x.suffix_ok:return {'status':'review','reason':'baseline_content_defect'}
        if not y.speech_complete or not y.suffix_ok or y.wer>x.wer+1e-9 or y.emotion_preserved is not True or y.clip_fraction>x.clip_fraction+1e-5:
            return {'status':'reject','reason':'content_emotion_or_clipping_regression','case':y.case}
        d.append(y.identity-x.identity)
    if min(d)<-tolerance:return {'status':'reject','reason':'identity_regression_in_case','worst_delta':float(min(d))}
    median=float(np.median(d));return {'status':'eligible_for_listening' if median>tolerance else 'keep_baseline',
        'median_delta':median,'worst_delta':float(min(d)),'tolerance':float(tolerance),'n':len(d),'human_approval_required':True,
        'baseline_wall_s':sum(b[k].wall_seconds for k in held),'candidate_wall_s':sum(c[k].wall_seconds for k in held)}


def dsp_guard(before,after,*,expected,raw_asr,final_asr,raw_embedding=None,final_embedding=None,heldout=(),tolerance=None,tail_spans=(),tail_loss_db=1.8, mapping_verified=False):
    """For SAME post-acting WAV only, no tempo/pitch or intentionally different sample mapping.
    No correction of raw identity: DSP gate selects original vs candidate.
    """
    x,y=pcm(before),pcm(after)
    if len(x)!=len(y) or not mapping_verified:return {'status':'reject','reason':'sample_mapping_unverified'}
    if pcm_hash(x)==pcm_hash(y):return {'status':'unchanged','reason':'exact_pcm_match'}
    if np.mean(abs(y)>=.999)>np.mean(abs(x)>=.999)+1e-5:return {'status':'reject','reason':'new_clipping'}
    q=intervals(tail_spans,len(x));loss=[]
    if not np.isfinite(tail_loss_db) or not 0<tail_loss_db<=3:raise ValueError('tail limit')
    # Remove constant global gain for local attenuation check, NOT for clipping. Compare only same mapping.
    base=float(np.dot(x.astype(float),y.astype(float))/max(np.dot(x.astype(float),x.astype(float)),EPS))
    if base<=0:return {'status':'reject','reason':'nonpositive_coherent_gain'}
    for a,b in q:
        for start in range(a,b,480):
            u=x[start:min(b,start+480)].astype(float);v=y[start:min(b,start+480)].astype(float)
            if len(u)<120 or energy(u)<10**(-75/10):continue
            g=float(u@v/max(u@u,EPS))/base;loss.append(-20*np.log10(max(g,EPS)))
    if loss and max(loss)>tail_loss_db:return {'status':'reject','reason':'tail_attenuation','worst_loss_db':float(max(loss))}
    a=word_error(expected,raw_asr);b=word_error(expected,final_asr)
    if a is not None and b is not None and a['suffix_ok'] and (not b['suffix_ok'] or b['wer']>a['wer']+1e-9):return {'status':'reject','reason':'new_asr_divergence'}
    if a is None or b is None or not a['exact'] or not b['exact'] or not loss:return {'status':'review','reason':'insufficient_content_or_tail_evidence'}
    if raw_embedding is None or final_embedding is None or tolerance is None or len(heldout)<2:return {'status':'review','reason':'identity_unverified'}
    if not np.isfinite(tolerance) or not 0<tolerance<=.2:raise ValueError('tolerance')
    delta=identity_score(final_embedding,heldout)-identity_score(raw_embedding,heldout)
    if delta < -tolerance:return {'status':'reject','reason':'output_identity_loss','delta':delta}
    return {'status':'no_measured_regression','delta':delta,'worst_tail_loss_db':float(max(loss)),'perceptual_verified':False}


def approval_record(scope, *, configuration, comparison, audition_approved, evidence_hashes):
    """Return private JSON; host saves with exclusive atomic write. No activation by metric alone."""
    if comparison.get('status')!='eligible_for_listening' or audition_approved is not True:raise ValueError('approval required')
    if len(set(evidence_hashes))<4 or not all(digest_ok(s) for s in evidence_hashes):raise ValueError('real evidence hashes required')
    if not isinstance(configuration,dict) or not configuration:raise ValueError('configuration')
    return {'scope':scope.id,'version':VERSION,'configuration':configuration,'configuration_sha':key(configuration),'evidence_hashes':list(evidence_hashes),'human_approved':True,'comparison':comparison}


def usable_record(record,scope):
    try:return record['scope']==scope.id and record['version']==VERSION and record['human_approved'] is True and record['configuration_sha']==key(record['configuration']) and record['comparison']['status']=='eligible_for_listening' and len(set(record['evidence_hashes']))>=4 and all(digest_ok(s) for s in record['evidence_hashes'])
    except (KeyError,TypeError,ValueError):return False


def save_record(path,record):
    """Create immutable approval record; do not replace original/cache pointer.
    Private host folder; Windows ACL remains host responsibility. Hardlink atomic no-replace.
    """
    p=Path(path);p.parent.mkdir(parents=True,exist_ok=True);data=json.dumps(record,ensure_ascii=False,sort_keys=True,allow_nan=False,indent=2).encode('utf-8')
    fd,name=tempfile.mkstemp(dir=p.parent,prefix='.bvi34-')
    try:
        with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        os.link(name,p) # fails rather than overwrite, including non-NTFS unsupported case
    finally:os.unlink(name)


def measure_trial(x, *, case, expected_normalized, acting_sha, seed, split, wall_seconds,
                  extract_output_embedding, transcribe_normalized, heldout,
                  speech_complete=None, emotion_preserved=None):
    """Host callbacks receive an independent read-only PCM copy (mono float24k).
    They must run the existing verified encoder/ASR on THIS PCM, not use input profile.
    None denotes unavailable evidence. Exceptions propagate; host records failed job.
    Human/explicit QA observations are separate from ASR and embedding proxies.
    """
    a=pcm(x).copy();a.flags.writeable=False
    emb=extract_output_embedding(a) if extract_output_embedding is not None else None
    txt=transcribe_normalized(a) if transcribe_normalized is not None else None
    w=word_error(expected_normalized,txt)
    score=identity_score(emb,heldout) if emb is not None and len(heldout)>=2 else None
    return Trial(case=case,text_sha=sha(expected_normalized.encode('utf-8')),acting_sha=acting_sha,
                 seed=seed,split=split,output_sha=pcm_hash(a),identity=score,
                 wer=w['wer'] if w else None,suffix_ok=w['suffix_ok'] if w else None,
                 speech_complete=speech_complete,emotion_preserved=emotion_preserved,
                 clip_fraction=float(np.mean(np.abs(a)>=.999)),wall_seconds=wall_seconds)


def paired_spectral_report(before,after,matched_spans,*,max_spans=24):
    """Explicit same phonetic content/acting spans (a,b,c,d,label), supplied by host.
    Not forced alignment, no inference of phonemes. Compare distributions only.
    Can diagnose pitch/tempo stages with different lengths if matches are validated.
    """
    x,y=pcm(before),pcm(after);out=[]
    if not 1<=max_spans<=64:raise ValueError('span budget')
    if len(matched_spans)>max_spans:
        matched_spans=[matched_spans[i] for i in np.linspace(0,len(matched_spans)-1,max_spans,dtype=int)]
    for a,b,c,d,label in matched_spans:
        intervals([(a,b)],len(x));intervals([(c,d)],len(y))
        delta=spectral_delta(features(x[a:b],max_frames=64),features(y[c:d],max_frames=64))
        if delta is not None:out.append({'label':str(label),'before':[int(a),int(b)],'after':[int(c),int(d)],**delta})
    return {'status':'diagnostic_only' if out else 'insufficient_spans','spans':out,
            'median_band_rms_db':float(np.median([v['band_rms_db'] for v in out])) if out else None}