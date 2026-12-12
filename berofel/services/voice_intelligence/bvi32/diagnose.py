"""Stage-specific diagnostics. No claims about cause from non-comparable signals."""
import numpy as np
from .core import Frames,noise_frames,validate_segments,db,EPS

def diagnose(x,segments=(),regions=(),sr=24000):
    f=Frames.build(x,sr);segments=validate_segments(segments,len(x));q,source=noise_frames(f,segments,regions);active=f.active()
    def med(a):return float(np.median(a)) if len(a) else None
    p=f.power; high=p[:,f.freq>=4500].sum(axis=1);total=p.sum(axis=1)
    return {'frames':len(x),'sample_rate':sr,'sample_peak_dbfs':float(db(float(np.max(abs(x)))**2)),'near_clip_samples':int((abs(x)>=.9999).sum()),'quiet_source':source,'quiet_frame_count':int(q.sum()),'quiet_level_dbfs':med(f.level[q]),'active_level_dbfs':med(f.level[active]),'active_high_band_fraction_db':med(db((high[active]+EPS)/(total[active]+EPS))),'note':'active detector and high band are proxies; not proof of noise during speech'}
