"""BVI 3.2 post-processing, independent from Qwen/ASR/GUI. No synthesis, no playback."""
from dataclasses import dataclass,asdict
import hashlib,json,os,tempfile,time,wave
from pathlib import Path
import numpy as np
from .core import audio,Frames,Region,Segment,noise_frames,denoise,compressor,validate_segments,db
from .continuity import level_and_join
from .master import master
from .spectral import spectral_correct

VERSION='3.2-alpha.1'
@dataclass(frozen=True)
class Config:
    denoise_db:float=9.
    continuity:bool=True
    compress:bool=True
    mastering:bool=True
    target_lufs:float=-16.
    max_seconds:float=600.

@dataclass
class Result:
    audio:np.ndarray
    report:dict

def _validate(cfg):
    if not 0<=cfg.denoise_db<=12 or not -30<=cfg.target_lufs<=-12 or not 0<cfg.max_seconds<=600:raise ValueError('invalid config')

def _contrast(f,segments):
    active=f.active();out=[]
    for s in segments:
        mask=f.inside(s.start,s.end)&active
        out.append(float(np.median(f.level[mask])) if mask.sum()>=25 else None)
    return out

def process(x,segments=(),noise_regions=(),*,sr=24000,ffmpeg=None,config=Config(),cancel=None,reference=None,encoder_key=None,matched_reference=False):
    _validate(config);x=audio(x);segments=validate_segments(segments,len(x));t=time.perf_counter()
    report={'version':VERSION,'operations':[],'frames':len(x),'sample_rate':sr,'time_mapping':'identity_samples','identity_verified':False,'emotion_verified':False,'config':asdict(config)}
    if sr!=24000:raise ValueError('expected native 24 kHz')
    if len(x)>sr*config.max_seconds:
        report.update(status='review',reason='duration_limit_preserve_original',elapsed_seconds=time.perf_counter()-t);return Result(x.copy(),report)
    def check():
        if cancel is not None and cancel():raise InterruptedError('cancelled')
    check(); f=Frames.build(x,sr);original_levels=_contrast(f,segments)
    quiet,source=noise_frames(f,segments,noise_regions);report['noise_profile']=source
    if config.denoise_db>0:
        y,r=denoise(f,quiet,min(config.denoise_db,6.) if source=='heuristic_stationary_edges' else config.denoise_db);report['operations'].append({'type':'denoise',**r})
    else:y=x.copy();report['operations'].append({'type':'denoise','status':'disabled'})
    del f;check()
    if config.continuity:
        y,r=level_and_join(y,segments,sr);report['operations'].extend(r)
    check()
    if reference is not None:
        y,r=spectral_correct(y,segments,reference,encoder_key=encoder_key,matched=matched_reference);report['operations'].append({'type':'calibrated_eq_deesser',**r})
    check()
    if config.compress:
        # Protect expressive narration more than documentary: never use makeup gain.
        expressive=any(s.style not in ('neutral','documental','educational','educativo') for s in segments)
        y,r=compressor(y,sr,max_reduction_db=1.5 if expressive else 2.,target_range_db=25. if expressive else 20.);report['operations'].append({'type':'compressor',**r})
    check(); final_levels=_contrast(Frames.build(y,sr,spectral=False),segments)
    # Guard relative emotional loudness (NOT proof of perceptual emotion).
    differences=[b-a for a,b in zip(original_levels,final_levels) if a is not None and b is not None]
    spread=float(np.ptp(differences)) if len(differences)>=2 else None
    report['relative_segment_gain_spread_db']=spread
    if spread is not None and spread>3.:
        y=x.copy();report['rollback']='relative_emotional_energy_guard';report['operations_rolled_back']=True
        for op in report['operations']:
            if op.get('status')=='applied' or op.get('type') in ('level_residual','quiet_boundary_declick'):op['rolled_back']=True
    if config.mastering:
        check();y,r=master(y,sr,ffmpeg,target=config.target_lufs);report['operations'].append({'type':'mastering',**r})
    check()
    if len(y)!=len(x) or not np.isfinite(y).all() or np.max(abs(y))>max(1.,np.max(abs(x))):
        report.update(status='rejected',reason='invalid_output',operations_rolled_back=True);y=x.copy()
    else:report['status']='processed' if not np.array_equal(x,y) else 'unchanged'
    report['elapsed_seconds']=time.perf_counter()-t;report['output_frames']=len(y)
    return Result(y,report)

def read_wav(path):
    with wave.open(str(path),'rb') as f:
        if (f.getnchannels(),f.getsampwidth(),f.getframerate(),f.getcomptype())!=(1,2,24000,'NONE'):raise ValueError('expected mono PCM16 24k WAV')
        n=f.getnframes();data=f.readframes(n)
    if len(data)!=n*2:raise ValueError('truncated WAV')
    return np.frombuffer(data,dtype='<i2').astype(np.float32)/32768

def _sha(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
    return h.hexdigest()

def _new_file(path,writer):
    # Exclusive creation; rollback only files this invocation created.
    with open(path,'xb') as f:
        try:writer(f)
        except BaseException:
            f.close();Path(path).unlink(missing_ok=True);raise

def process_wav(source,destination,segments=(),noise_regions=(),**kwargs):
    src=Path(source);dst=Path(destination);side=dst.with_suffix(dst.suffix+'.bvi32.json')
    if src.resolve()==dst.resolve() or dst.exists() or side.exists():raise FileExistsError('output must be a new path')
    before=_sha(src);r=process(read_wav(src),segments,noise_regions,**kwargs)
    if _sha(src)!=before:raise RuntimeError('source changed during processing')
    def write(f):
        with wave.open(f,'wb') as w:
            w.setnchannels(1);w.setsampwidth(2);w.setframerate(24000);w.writeframes(np.rint(r.audio*32768).clip(-32768,32767).astype('<i2').tobytes())
    _new_file(dst,write)
    try:
        r.report.update(input_sha256=before,output_sha256=_sha(dst));payload=json.dumps(r.report,ensure_ascii=False,indent=2,allow_nan=False).encode('utf8');_new_file(side,lambda f:f.write(payload))
    except BaseException:dst.unlink(missing_ok=True);raise
    return r.report
