"""Compatible profile resolution and bounded scheduling. No unverified downloads."""
from dataclasses import dataclass
from pathlib import Path
import hashlib, math, numpy as np
from .director import STYLES
STRENGTH={'neutral':0.,'joy':.18,'sadness':.23,'anger':.26,'fear':.24,'surprise':.25,'disgust':.24}
TOK={'joy':'joy','sadness':'sad','anger':'anger','fear':'fear','surprise':'surprise','disgust':'disgust'}

def validate_asset(path, *, expected_sha256):
    """Hash must come from reviewed provenance manifest, NOT from untrusted local file."""
    p=Path(path)
    with p.open('rb') as f: raw=f.read(4097)
    if len(raw)!=4096 or hashlib.sha256(raw).hexdigest()!=expected_sha256:raise ValueError('ativo incompatível ou hash incorreto')
    v=np.frombuffer(raw,dtype='<f4');n=float(np.linalg.norm(v.astype(float)))
    if not np.isfinite(v).all() or not math.isfinite(n) or n<1e-10:raise ValueError('vetor inválido')
    return v.copy()

@dataclass(frozen=True)
class Profile:
    # key includes model revision, backend, threads and effective file hash (adapter responsibility).
    key:str; voice_id:str; effective_emotion:str; mechanism:str; strength:float; path:str

@dataclass(frozen=True)
class Job:
    index:int; text:str; neutral:Profile; desired:Profile; importance:float=1.; independent:bool=True

def request_for(sentence):
    e=STYLES[sentence.style][0] if sentence.style!='neutral' else sentence.emotion
    if sentence.intensity==0:e='neutral'
    # dedicated profiles use fraction separately; existing resolver applies exact displacement.
    confidence=1. if sentence.manual else sentence.confidence
    effective=sentence.intensity*confidence
    bucket=0. if effective<.12 else min((.33,.67,1.),key=lambda x:abs(x-effective))
    if confidence<.12 or bucket==0:e='neutral'
    if e=='neutral':bucket=0.
    return {'emotion':e,'asset_token':TOK.get(e),'strength':STRENGTH[e]*bucket,'dedicated_fraction':bucket,'confidence':confidence}

def schedule(jobs, *, baseline_seconds, load_seconds, extra_ratio=.10, max_extra_profiles=3):
    """Select additional groups by total importance; neutral required per voice.
    No reordering for dependent segments. Returns selected jobs and ordered groups.
    Estimated budget only; host enforces real wall-clock deadline and cancel.
    """
    jobs=list(jobs)
    if len({j.index for j in jobs})!=len(jobs):raise ValueError('IDs duplicados')
    if not all(math.isfinite(x) and x>=0 for x in (baseline_seconds,load_seconds,extra_ratio)) or not 0<=extra_ratio<=1 or max_extra_profiles<0:raise ValueError('orçamento inválido')
    totals={}; neutrals={j.neutral.key for j in jobs}; identities={}
    for j in jobs:
        if j.neutral.voice_id!=j.desired.voice_id:raise ValueError('troca de identidade proibida')
        if not math.isfinite(j.importance) or j.importance<0:raise ValueError('prioridade inválida')
        for p in (j.neutral,j.desired):
            if p.key in identities and identities[p.key]!=p:raise ValueError('chave de perfil ambígua')
            identities[p.key]=p
        if j.desired.key not in neutrals:totals[j.desired.key]=totals.get(j.desired.key,0)+j.importance
    budget=baseline_seconds*extra_ratio; count=min(max_extra_profiles,int(budget/load_seconds)) if load_seconds>0 else 0
    independent=all(j.independent for j in jobs)
    chosen=set(sorted(totals,key=lambda k:(-totals[k],k))[:count]) if independent else set()
    selected={j.index:j.desired if j.desired.key in chosen or j.desired.key==j.neutral.key else j.neutral for j in jobs}
    groups=[]
    if independent:
        grouped={}
        for j in jobs:grouped.setdefault(selected[j.index].key,[]).append(j.index)
        groups=list(grouped.values())
    else:
        for j in jobs:
            if groups and selected[groups[-1][-1]].key==selected[j.index].key:groups[-1].append(j.index)
            else:groups.append([j.index])
    return {'selected':selected,'groups':groups,'fallback_indices':[j.index for j in jobs if selected[j.index]!=j.desired], 'estimated_extra_seconds':len(chosen)*load_seconds}

def bounded_vector(neutral, other, strength, *, floor=.98, dedicated=False):
    """Reference math for contract tests. Production should delegate to existing BVI 2.1 functions.
    Dedicated profile endpoints are not exempt from an explicit geometric limit here.
    """
    x=np.asarray(neutral,dtype=np.float64);d=np.asarray(other,dtype=np.float64)
    if any(v.shape!=(1024,) or not np.isfinite(v).all() or np.linalg.norm(v)<1e-12 for v in (x,d)):raise ValueError('embedding inválido')
    if not math.isfinite(strength) or not 0<=strength<=(1. if dedicated else .35) or not math.isfinite(floor) or not 0<=floor<=1:raise ValueError('força/piso inválido')
    n=np.linalg.norm(x)
    def candidate(a):
        y=(1-a)*x+a*d if dedicated else x+a*n*d/np.linalg.norm(d)
        ny=np.linalg.norm(y)
        if ny<1e-12:return None,-1.
        if not dedicated:y=y*n/ny
        result=y.astype('<f4');cos=float(np.dot(x,result.astype(float))/(n*np.linalg.norm(result.astype(float))))
        return result,min(1.,max(-1.,cos))
    y,c=candidate(strength)
    if y is None or c<floor:
        lo=0.;hi=strength
        for _ in range(24):
            mid=(lo+hi)/2;_,score=candidate(mid)
            if score>=floor:lo=mid
            else:hi=mid
        strength=lo;y,c=candidate(lo)
    return y,strength,c

def cache_vector(root, vector, *, encoder_revision, model_revision):
    """Private directory supplied by application. No personal data in repo."""
    import os,tempfile,json
    if not encoder_revision or not model_revision or 'unknown' in (encoder_revision,model_revision):raise ValueError('identidade do encoder/modelo deve ser conhecida ou hash local fixado')
    x=np.asarray(vector,dtype='<f4')
    if x.shape!=(1024,) or not np.isfinite(x).all() or np.linalg.norm(x.astype(float))<1e-12:raise ValueError('embedding inválido')
    raw=x.tobytes();key=hashlib.sha256(json.dumps([encoder_revision,model_revision,hashlib.sha256(raw).hexdigest()],separators=(',',':')).encode()).hexdigest()
    folder=Path(root);folder.mkdir(parents=True,exist_ok=True);dest=folder/(key+'.bin')
    if dest.is_file() and dest.read_bytes()==raw:return dest
    fd,tmp=tempfile.mkstemp(prefix='.pending-',dir=folder)
    try:
        with os.fdopen(fd,'wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
        os.replace(tmp,dest)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    return dest
