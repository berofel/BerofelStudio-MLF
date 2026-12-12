"""Calibrated spectral correction. Uses measured comparable speech, not universal vocal EQ."""
import numpy as np
from .core import Frames,db,EPS

BANDS=((100,250),(250,500),(500,1000),(1000,2000),(2000,4000),(4000,8000),(8000,11500))

def shape(f,mask):
    if mask.sum()<30:return None
    p=f.power[mask].astype(np.float64);total=p[:,(f.freq>=100)&(f.freq<11500)].sum(axis=1)
    valid=total>EPS
    if valid.sum()<30:return None
    return np.array([np.median(db(p[valid][:,(f.freq>=a)&(f.freq<b)].sum(axis=1)/total[valid])) for a,b in BANDS])

def calibrated_reference(x,regions,*,speaker,style,encoder_key):
    """Regions MUST be comparable, user-approved matched phonetic/style samples.
    Metadata is a contract, not a classifier; caller verifies authorization and matching.
    """
    if not all((speaker,style,encoder_key)):raise ValueError('reference provenance required')
    f=Frames.build(x);mask=np.zeros(len(f.level),bool)
    for a,b in regions:
        if not 0<=a<b<=len(x):raise ValueError('invalid reference region')
        mask|=f.inside(a,b)
    mask &= f.active();v=shape(f,mask)
    if v is None:raise ValueError('insufficient reference speech')
    p=f.power[mask];hi=p[:,(f.freq>=4500)&(f.freq<10000)].sum(axis=1);lo=p[:,(f.freq>=300)&(f.freq<4000)].sum(axis=1)
    return {'speaker':speaker,'style':style,'encoder_key':encoder_key,'shape_db':v.tolist(),'sibilance_p95_db':float(np.percentile(db((hi+EPS)/(lo+EPS)),95)),'frames':int(mask.sum()),'approved_matched_reference':True}

def spectral_correct(x,segments,reference,*,encoder_key,matched=False):
    """Only use if whole narration has comparable style/speaker, and reference approved.
    No boost; attenuation <=2 dB EQ and <=3 dB total, avoids amplifying hiss.
    For mixed-emotion narration default skip to preserve expression. No resynthesis model.
    """
    if not reference or not matched or not reference.get('approved_matched_reference') or not segments or encoder_key!=reference.get('encoder_key') or any(s.speaker!=reference.get('speaker') or s.style!=reference.get('style') for s in segments):return x.copy(),{'status':'skipped','reason':'no_comparable_approved_reference'}
    f=Frames.build(x);active=f.active();current=shape(f,active)
    target=np.asarray(reference.get('shape_db'),float);th=float(reference.get('sibilance_p95_db',float('nan')))
    if current is None or target.shape!=(len(BANDS),) or not np.isfinite(target).all() or not np.isfinite(th):return x.copy(),{'status':'skipped','reason':'invalid_reference'}
    # attenuation only when measured excess > 1.5 dB, broad smooth interpolation
    gain=np.clip(.35*(target-current+1.5),-2,0);centers=np.array([np.sqrt(a*b) for a,b in BANDS]);curve=np.interp(np.log2(np.maximum(f.freq,50)),np.log2(centers),gain,left=0,right=0)
    p=f.power;hi=p[:,(f.freq>=4500)&(f.freq<10000)].sum(axis=1);lo=p[:,(f.freq>=300)&(f.freq<4000)].sum(axis=1)
    sib=db((hi+EPS)/(lo+EPS));goal=np.clip((sib-th-3)*.35,0,2)*active;sm=np.zeros_like(goal);last=0.
    for i,g in enumerate(goal):
        a=np.exp(-f.hop/(f.sr*(.015 if g>last else .080)));last=a*last+(1-a)*g;sm[i]=last
    band=np.interp(f.freq,[0,3500,4500,9500,11000,12000],[0,0,1,1,0,0]);mask=10**(np.maximum(-3,curve[None,:]-sm[:,None]*band)/20)
    if float(np.min(mask))>.99:return x.copy(),{'status':'skipped','reason':'no_spectral_excess'}
    y=f.render(mask);new=shape(Frames.build(y),active);old=float(np.linalg.norm(current-target));after=float(np.linalg.norm(new-target)) if new is not None else None
    ok=after is not None and after<=old+.15 and np.max(abs(y))<=max(1.,np.max(abs(x)))
    return (y if ok else x.copy()),{'status':'applied' if ok else 'rejected','band_gain_db':gain.tolist(),'max_deesser_db':float(sm.max()),'shape_distance_before':old,'shape_distance_after':after,'note':'spectral proxy, not identity verification'}
