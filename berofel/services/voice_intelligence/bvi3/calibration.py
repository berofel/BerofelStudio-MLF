"""Opt-in calibration from approved same-voice samples. No bundled recordings."""
import numpy as np
from .acoustic import summary

def contour_template(curves_list, *, knots=21, minimum_samples=3):
    """Input: comparable, already trimmed single prosodic units, same act/style/voice/backend.
    Robust contour in semitones relative to each unit's median. Do not fill long unvoiced gaps.
    Output list with None at unsupported knots. This is an empirical prior, not a universal ToBI curve.
    """
    if knots<3 or minimum_samples<3:raise ValueError('calibração insuficiente')
    grid=np.linspace(0,1,knots);rows=[]
    for c in curves_list:
        mask=c.voiced & np.isfinite(c.f0)
        if mask.sum()<10 or not len(c.time) or c.time[-1]<=0:continue
        v=np.flatnonzero(mask);start=c.time[v[0]];end=c.time[v[-1]]
        if end-start<.25:continue
        t=(c.time[v]-start)/(end-start);p=12*np.log2(c.f0[v]/np.median(c.f0[v]));row=np.full(knots,np.nan)
        for i,g in enumerate(grid):
            # Match nearest voiced observation within 100 ms; no interpolation over long gaps.
            k=int(np.argmin(np.abs(t-g)))
            if abs(t[k]-g)*(end-start)<=.10:row[i]=p[k]
        rows.append(row)
    if len(rows)<minimum_samples:return None
    a=np.array(rows);out=[]
    for col in a.T:
        valid=col[np.isfinite(col)];out.append(float(np.median(valid)) if len(valid)>=minimum_samples else None)
    return {'knots':grid.tolist(),'median_st':out,'samples':len(rows),'kind':'approved_empirical_relative_contour'}

def contour_residual(curves,template,*,strength=.3,limit=.5):
    """Only use a template with verified matching act, style, focus class, speaker and dialect.
    Nearest empirical knot, interpolated only across supported adjacent knots; preserve microprosody.
    """
    delta=np.zeros(len(curves.time));v=np.flatnonzero(curves.voiced)
    if template is None or len(v)<10 or not 0<=strength<=1 or not 0<=limit<=1:return delta
    start,end=curves.time[v[0]],curves.time[v[-1]]
    if end-start<.25:return delta
    knots=np.asarray(template['knots'],float);values=np.array([np.nan if x is None else x for x in template['median_st']],float)
    if len(knots)<3 or len(knots)!=len(values) or not np.isfinite(knots).all() or np.any(np.diff(knots)<=0):return delta
    t=(curves.time[v]-start)/(end-start);p=12*np.log2(curves.f0[v]/np.median(curves.f0[v]));target=np.interp(t,knots,values)
    # Smooth measured pitch locally, but only within contiguous voiced runs.
    for ix in np.split(np.arange(len(v)),np.flatnonzero(np.diff(v)>1)+1):
        if not len(ix):continue
        width=min(9,len(ix)); kernel=np.ones(width);smooth=np.convolve(p[ix],kernel,'same')/np.convolve(np.ones(len(ix)),kernel,'same');valid=np.isfinite(target[ix]);delta[v[ix[valid]]]=np.clip((target[ix[valid]]-smooth[valid])*strength,-limit,limit)
    return delta
