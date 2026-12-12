"""Temporal analysis with batched fixed-window YIN (FFT correlation). No neural model."""
from dataclasses import dataclass
import numpy as np
import math

@dataclass
class Curves:
    time:np.ndarray; f0:np.ndarray; confidence:np.ndarray; voiced:np.ndarray; rms_db:np.ndarray
    sample_rate:int; hop:int

def signal(x):
    x=np.asarray(x,dtype=np.float32)
    if x.ndim!=1 or not np.isfinite(x).all():raise ValueError('PCM mono finito obrigatório')
    return x

def analyze(x,sr=24000,*,min_f0=65.,max_f0=400.,hop_ms=10.,frame_ms=40.,batch=128,threshold=.20):
    x=signal(x)
    if not 0<min_f0<max_f0<sr/2 or not 0<hop_ms<=100 or not 0<frame_ms<=200 or batch<1:raise ValueError('configuração inválida')
    hop=max(1,round(sr*hop_ms/1000)); lo=max(2,math.floor(sr/max_f0));hi=math.ceil(sr/min_f0)
    # compare N samples at every lag, including the largest lag; >=2 periods at min F0.
    n=max(round(sr*frame_ms/1000),2*hi); size=n+hi+1; half=size//2
    centers=np.arange(0,len(x),hop,dtype=np.int64); padded=np.pad(x,(half,size-half)); starts=centers
    f=np.full(len(centers),np.nan,np.float32); conf=np.zeros(len(centers),np.float32); rms=np.full(len(centers),-120.,np.float32)
    if len(centers)==0:return Curves(centers.astype(float),f,conf,np.zeros(0,bool),rms,sr,hop)
    fft_len=1<<(size+n-2).bit_length(); lag=np.arange(hi+2); ew=max(1,round(sr*.020)); l=(size-ew)//2
    for off in range(0,len(centers),batch):
        idx=starts[off:off+batch]; frames=padded[idx[:,None]+np.arange(size)].astype(np.float64)
        power=np.mean(frames[:,l:l+ew]**2,axis=1); rms[off:off+len(idx)]=10*np.log10(np.maximum(power,1e-12))
        frames-=frames.mean(axis=1,keepdims=True); a=frames[:,:n]
        # cross-correlation of first N samples against shifted N-sample windows.
        corr=np.fft.irfft(np.conj(np.fft.rfft(a,n=fft_len,axis=1))*np.fft.rfft(frames,n=fft_len,axis=1),n=fft_len,axis=1)[:,:hi+2]
        cs=np.concatenate([np.zeros((len(idx),1)),np.cumsum(frames**2,axis=1)],axis=1)
        # size supports lag hi+1 inclusive.
        d=np.maximum(0.,cs[:,n:n+hi+2]-cs[:,:hi+2]+cs[:,n,None]-2*corr)
        cm=np.ones_like(d); cm[:,1:]=d[:,1:]*lag[1:]/np.maximum(np.cumsum(d[:,1:],axis=1),1e-20)
        for j,row in enumerate(cm):
            k0=off+j
            if power[j]<1e-7 or np.var(frames[j])<1e-8:continue
            cand=np.flatnonzero((row[lo:hi+1]<threshold)&(row[lo:hi+1]<=row[lo-1:hi])&(row[lo:hi+1]<=row[lo+1:hi+2]))
            if not len(cand):continue
            k=int(cand[0]+lo); denom=row[k-1]-2*row[k]+row[k+1]
            delta=0. if abs(denom)<1e-12 else np.clip(.5*(row[k-1]-row[k+1])/denom,-.5,.5)
            hz=sr/(k+delta); confidence=1-row[k]
            # boundary frames and quiet/noisy frames are excluded from edits.
            if centers[k0]<half or centers[k0]+(size-half)>len(x):continue
            if min_f0<=hz<=max_f0 and confidence>=1-threshold:f[k0]=hz;conf[k0]=confidence
    return Curves(centers/sr,f,conf,np.isfinite(f),rms,sr,hop)

def summary(c):
    f=c.f0[c.voiced]; speech=c.rms_db[c.rms_db>-45]
    return {'f0_median':float(np.median(f)) if len(f)>=5 else None,'f0_range_st':float(12*np.log2(np.percentile(f,90)/np.percentile(f,10))) if len(f)>=5 else None,
            'speech_rms_db':float(np.median(speech)) if len(speech)>=5 else None,'voiced_fraction':float(np.mean(c.voiced)) if len(c.time) else 0.,'voiced_frames':len(f)}

def baseline(records):
    """Caller must supply approved comparable neutral results, same voice/model/backend."""
    result={}
    for key in ('f0_median','f0_range_st','speech_rms_db','wpm'):
        vals=[float(r[key]) for r in records if r.get(key) is not None and math.isfinite(float(r[key])) and (key=='speech_rms_db' or r[key]>0)]
        if len(vals)>=3:
            m=float(np.median(vals));result[key]=m;result[key+'_mad']=float(np.median(np.abs(np.array(vals)-m)));result[key+'_n']=len(vals)
    return result

def prototype_distance(features, prototype, scales, weights, *, min_features=3):
    terms=[]
    for key,w in weights.items():
        a,b,s=features.get(key),prototype.get(key),scales.get(key)
        if a is not None and b is not None and s is not None and all(math.isfinite(v) for v in (a,b,s,w)) and s>0 and w>0:terms.append((w,((a-b)/s)**2))
    if len(terms)<min_features:return None
    return sum(w*d for w,d in terms)/sum(w for w,d in terms)
