"""Offline mono DSP. No models, no network. All positions are sample indices."""
from dataclasses import dataclass
import numpy as np
EPS=1e-12

def audio(x):
    x=np.asarray(x,dtype=np.float32)
    if x.ndim!=1 or not len(x) or not np.isfinite(x).all() or np.max(np.abs(x))>1.001:
        raise ValueError('expected finite nonempty mono normalized PCM')
    return x

def db(p): return 10*np.log10(np.maximum(p,EPS))
def rms_db(x): return float(db(np.mean(np.asarray(x,dtype=np.float64)**2))) if len(x) else None

def bounds(a,b,n):
    if not isinstance(a,(int,np.integer)) or not isinstance(b,(int,np.integer)) or not 0<=a<b<=n: raise ValueError('invalid sample bounds')
    return int(a),int(b)

@dataclass(frozen=True)
class Region:
    start:int
    end:int
    source:str='measured_no_speech'

@dataclass(frozen=True)
class Segment:
    start:int
    end:int
    speaker:str=''
    style:str='neutral'
    target_db:float|None=None # relative planned energy, None means unknown
    real_start:int|None=None # actual post-prosody source bounds, excluding inserted padding
    real_end:int|None=None
    conditioning:str=''

@dataclass
class Frames:
    x:np.ndarray
    sr:int
    nfft:int
    hop:int
    window:np.ndarray
    padded:np.ndarray
    centers:np.ndarray
    power:np.ndarray|None
    level:np.ndarray
    freq:np.ndarray

    @classmethod
    def build(cls,x,sr=24000,*,spectral=True):
        x=audio(x)
        if sr!=24000: raise ValueError('BVI32 expects native 24 kHz mono')
        nfft=1024; hop=256; w=np.sqrt(np.hanning(nfft+1)[:-1]).astype(np.float32)
        centers=np.arange(0,len(x)+hop,hop,dtype=np.int64)
        padded=np.pad(x,(nfft//2, nfft//2+hop))
        view=np.lib.stride_tricks.sliding_window_view(padded,nfft)[::hop][:len(centers)]
        # Keep only scalar curves and PSD; bounded FFT working batches.
        power=np.empty((len(centers),nfft//2+1),np.float32) if spectral else None; level=np.empty(len(centers),np.float32)
        for i in range(0,len(centers),256):
            v=view[i:i+256]; weighted=v*w
            if spectral:
                z=np.fft.rfft(weighted,axis=1); power[i:i+len(v)]=abs(z)**2
            level[i:i+len(v)]=db(np.sum(weighted**2,axis=1)/np.sum(w*w))
        return cls(x,sr,nfft,hop,w,padded,centers,power,level,np.fft.rfftfreq(nfft,1/sr))

    def inside(self,a,b): return (self.centers-self.nfft//2>=a)&(self.centers+self.nfft//2<=b)
    def active(self):
        valid=self.inside(0,len(self.x)); levels=self.level[valid]
        if not len(levels):return np.zeros(len(self.level),bool)
        threshold=max(-55.,float(np.percentile(levels,90))-32.)
        return valid&(self.level>=threshold)

    def render(self,mask):
        if mask.shape!=self.power.shape or not np.isfinite(mask).all() or np.min(mask)<0 or np.max(mask)>1.00001:raise ValueError('invalid spectral gain')
        out=np.zeros(len(self.padded),np.float64); weights=np.zeros_like(out)
        view=np.lib.stride_tricks.sliding_window_view(self.padded,self.nfft)[::self.hop][:len(self.centers)]
        w=self.window; ww=w*w
        for i in range(0,len(self.centers),256):
            v=view[i:i+256]; z=np.fft.rfft(v*w,axis=1)
            b=np.fft.irfft(z*mask[i:i+len(v)],n=self.nfft,axis=1)*w
            for j,frame in enumerate(b,i):
                s=j*self.hop; out[s:s+self.nfft]+=frame; weights[s:s+self.nfft]+=ww
        start=self.nfft//2
        return (out[start:start+len(self.x)]/np.maximum(weights[start:start+len(self.x)],EPS)).astype(np.float32)


def validate_segments(segments,n):
    s=list(segments); last=0
    for v in s:
        a,b=bounds(v.start,v.end,n)
        if a<last:raise ValueError('overlapping/unordered segments')
        if (v.real_start is None)!=(v.real_end is None):raise ValueError('both real bounds required')
        if v.real_start is not None and not a<=v.real_start<v.real_end<=b:raise ValueError('real bounds outside segment')
        if v.target_db is not None and not np.isfinite(v.target_db):raise ValueError('invalid target_db')
        last=b
    return s


def noise_frames(f,segments,regions=()):
    """Confirmed regions must originate from real post-prosody audio, not apad/zeros.
    Automatic candidates require quiet, broadband, stationary edges on >=2 distinct segments.
    This is a conservative heuristic, not VAD or proof of noise.
    """
    selected=np.zeros(len(f.level),bool); sources=[]
    for r in regions:
        a,b=bounds(r.start,r.end,len(f.x))
        if r.source not in ('measured_no_speech','verified_raw_tail'):raise ValueError('invalid noise provenance')
        if not any(s.real_start is not None and s.real_start<=a<b<=s.real_end for s in segments):raise ValueError('noise interval must be within actual source samples')
        selected|=f.inside(a,b)&(f.level>-78)&(f.level<-25)
    if selected.sum()>=12:
        return selected,'verified_intervals'
    selected[:]=False
    # Edge detector: stable broadband quiet areas, not a low-energy vowel or a digital zero.
    for s in segments:
        if s.real_start is None:continue
        a,b=s.real_start,s.real_end; local=f.inside(a,b)
        if local.sum()<20:continue
        peak=float(np.percentile(f.level[local],85)); size=min(round(.45*f.sr),(b-a)//3)
        found=False
        for lo,hi in ((a,a+size),(b-size,b)):
            ids=np.flatnonzero(f.inside(lo,hi)&(f.level>-72)&(f.level<min(-29,peak-16)))
            for run in np.split(ids,np.where(np.diff(ids)>1)[0]+1):
                if len(run)<10:continue
                p=f.power[run,3:]; flat=np.exp(np.mean(np.log(p+EPS),axis=1))/np.maximum(p.mean(axis=1),EPS)
                if np.median(flat)<.18 or np.ptp(np.percentile(f.level[run],[10,90]))>5:continue
                selected[run]=True;found=True
        if found:sources.append(s.start)
    return (selected,'heuristic_stationary_edges') if len(sources)>=2 and selected.sum()>=20 else (np.zeros_like(selected),'insufficient_noise_evidence')


def denoise(f,selected,max_db=9.):
    if selected.sum()<12:return f.x.copy(),{'status':'skipped','reason':'insufficient_noise_evidence'}
    p=f.power; noise=np.median(p[selected],axis=0)
    # Median periodogram underestimates mean of white Gaussian noise by ln(2); conservative factor.
    noise*=1.25
    # Do not assume one profile when quiet candidates disagree strongly.
    quiet=f.level[selected]; spread=float(np.percentile(quiet,90)-np.percentile(quiet,10))
    if spread>9:return f.x.copy(),{'status':'review','reason':'nonstationary_noise_candidates','spread_db':spread}
    floor=10**(-float(np.clip(max_db,0,12))/20)
    gain=np.empty_like(p); prev=np.ones(p.shape[1],np.float32)
    for i,row in enumerate(p):
        # A priori SNR proxy, Wiener gain; preserve high SNR and limit attenuation.
        g=np.maximum(floor,1-noise/np.maximum(row,EPS));g=np.minimum(g,1)
        # three-bin smoothing; attack toward open quickly, close slowly.
        g[1:-1]=.2*g[:-2]+.6*g[1:-1]+.2*g[2:]
        a=np.where(g>prev,.20,.72);prev=(a*prev+(1-a)*g).astype(np.float32);gain[i]=prev
    y=f.render(gain); out=Frames.build(y,f.sr)
    reduction=float(np.median(f.level[selected]-out.level[selected]))
    # High-confidence speech-energy proxy: compare bins well above estimated noise.
    good=(p>noise[None,:]*40)&f.active()[:,None]
    retention=float(db(np.sum(out.power[good],dtype=np.float64)/max(np.sum(p[good],dtype=np.float64),EPS))) if good.any() else None
    ok=reduction>=1.0 and retention is not None and abs(retention)<=1.25 and np.max(abs(y))<=max(1.,np.max(abs(f.x)))
    return (y if ok else f.x.copy()),{'status':'applied' if ok else 'rejected','noise_reduction_db':reduction,'strong_bin_energy_change_db':retention,'quiet_frames':int(selected.sum()),'max_attenuation_db':float(max_db),'sample_delay':0,'note':'quiet-frame and strong-bin proxies, not perceptual SNR or identity'}


def frame_envelope(x,f,values):
    # Interpolate dB at the original sample times. No time stretch.
    g=np.interp(np.arange(len(x)),f.centers,values)
    return (x*10**(g/20)).astype(np.float32)


def compressor(x,sr=24000,*,max_reduction_db=2.,target_range_db=20.):
    f=Frames.build(x,sr,spectral=False); active=f.active(); l=f.level[active]
    if len(l)<20:return x.copy(),{'status':'skipped','reason':'insufficient_active_frames'}
    d=float(np.percentile(l,95)-np.percentile(l,10));t=float(np.percentile(l,85));r=float(np.clip(1+max(0,d-target_range_db)/12,1,2.2))
    if r<1.08:return x.copy(),{'status':'skipped','dynamic_range_db':d}
    # soft knee 4 dB. RMS detector, no makeup, capped gain reduction.
    v=f.level-t;k=4.;over=np.where(v<=-k/2,0,np.where(v>=k/2,v,(v+k/2)**2/(2*k)))
    goal=-np.minimum(max_reduction_db,over*(1-1/r));g=np.zeros_like(goal);prev=0.
    for i,a in enumerate(goal):
        tau=.015 if a<prev else .18; coef=np.exp(-f.hop/(sr*tau));prev=coef*prev+(1-coef)*a;g[i]=prev
    return frame_envelope(x,f,g),{'status':'applied','threshold_dbfs':t,'ratio':r,'dynamic_range_db':d,'max_actual_reduction_db':float(-g.min()),'attack_ms':15,'release_ms':180,'makeup_db':0}
