"""Verified, non-destructive FFmpeg renderer. A successful command log is not proof of effect."""
import math, subprocess, tempfile, pathlib
import numpy as np

def _run(x,sr,ffmpeg,filter_,commands=None,timeout=60):
    exe=str(pathlib.Path(ffmpeg).resolve())
    with tempfile.TemporaryDirectory(prefix='bvi31-') as d:
        if commands is not None:
            pathlib.Path(d,'pitch.txt').write_text('\n'.join(f'{t:.6f} rubberband@bvi pitch {r:.9f};' for t,r in commands),encoding='ascii')
        args=[exe,'-hide_banner','-loglevel','error','-nostdin','-f','f32le','-ar',str(sr),'-ac','1','-i','pipe:0','-af',filter_,'-f','f32le','-ar',str(sr),'-ac','1','pipe:1']
        try:
            p = subprocess.run(args, input=np.asarray(x, dtype='<f4').tobytes(),
                               capture_output=True, cwd=d, timeout=timeout,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError,subprocess.TimeoutExpired) as e:return None,str(e)
    if p.returncode or len(p.stdout)%4:return None,p.stderr.decode(errors='replace')[-1000:]
    y=np.frombuffer(p.stdout,dtype='<f4').copy()
    if not len(y) or not np.isfinite(y).all():return None,'saída inválida'
    return y,None

def _dynamic(x,sr,ffmpeg,commands):
    return _run(x,sr,ffmpeg,'asendcmd=f=pitch.txt,rubberband@bvi=tempo=1:pitch=1:formant=preserved:pitchq=consistency',commands)

def frequency(x,sr):
    x=np.asarray(x,float);s=np.abs(np.fft.rfft(x*np.hanning(len(x))));f=np.fft.rfftfreq(len(x),1/sr);k=np.flatnonzero((f>=80)&(f<=400));return float(f[k[np.argmax(s[k])]])

def probe(ffmpeg,sr=24000):
    """Actual waveform probe: +3st, -3st plateaus, not log-message counting."""
    t=np.arange(sr*5)/sr;x=(.16*np.sin(2*np.pi*150*t)).astype(np.float32)
    y,err=_dynamic(x,sr,ffmpeg,[(0,1),(1,2**(3/12)),(3,2**(-3/12))])
    if y is None:return {'supported':False,'reason':err}
    hz=[frequency(y[int(a*sr):int(b*sr)],sr) for a,b in ((.35,.85),(1.7,2.6),(3.7,4.6)) if len(y)>=int(b*sr)]
    expected=[150,150*2**(.25),150*2**(-.25)];ok=len(hz)==3 and len(y)==len(x) and all(abs(a-b)<=5 for a,b in zip(hz,expected))
    return {'supported':bool(ok),'measured_hz':hz,'expected_hz':expected,'input_frames':len(x),'output_frames':len(y),'reason':'measured' if ok else 'frequency_or_length_mismatch'}

def render_pitch(x,sr,plan,ffmpeg,*,capability,step=.06):
    x=np.asarray(x,dtype=np.float32);t=np.asarray(plan['time']);p=np.asarray(plan['pitch_st']);report={'applied':False}
    if x.ndim!=1 or not np.isfinite(x).all() or not np.isfinite(p).all() or np.max(np.abs(p),initial=0)>3.001:raise ValueError('sinal/plano inválido')
    if not len(p) or np.max(np.abs(p))<.05:return x.copy(),dict(report,reason='no_change')
    if not capability.get('supported'):return x.copy(),dict(report,reason='dynamic_not_verified')
    times=np.arange(0,min(len(x)/sr,t[-1]+1e-8),step);vals=np.interp(times,t,p);commands=[];last=None
    for time,st in zip(times,vals):
        if last is None or abs(st-last)>=.06:commands.append((float(time),float(2**(st/12))));last=st
    y,err=_dynamic(x,sr,ffmpeg,commands)
    if y is None or len(y)!=len(x) or np.max(np.abs(y),initial=0)>1:return x.copy(),dict(report,reason=err or 'unsafe_duration_or_peak')
    return y,dict(report,applied=True,commands=len(commands),reason='rendered_after_signal_probe',requires_listening=True,requires_timestamp_review=True)

def static_rate(x,sr,rate,ffmpeg):
    """Explicit requested tempo; caller re-aligns final audio; no assumed word times."""
    x=np.asarray(x,np.float32)
    if not math.isfinite(rate) or not .8<=rate<=1.2:raise ValueError('rate inválido')
    if abs(rate-1)<.015:return x.copy(),{'applied':False,'reason':'no_change'}
    y,err=_run(x,sr,ffmpeg,f'atempo={rate:.7f}')
    if y is None or abs(len(y)-len(x)/rate)>max(sr*.10,len(x)*.04) or np.max(np.abs(y),initial=0)>1:return x.copy(),{'applied':False,'reason':err or 'unexpected_duration_or_peak'}
    return y,{'applied':True,'requested_rate':rate,'input_frames':len(x),'output_frames':len(y),'requires_realignment':True}

def static_pitch(x,sr,st,ffmpeg):
    """Per-phrase fallback, never advertised as an intra-phrase contour."""
    x=np.asarray(x,np.float32)
    if not math.isfinite(st) or abs(st)>3:raise ValueError('pitch inválido')
    if abs(st)<.05:return x.copy(),{'applied':False,'reason':'no_change'}
    y,err=_run(x,sr,ffmpeg,f'rubberband=tempo=1:pitch={2**(st/12):.9f}:formant=preserved:pitchq=quality')
    if y is None or len(y)!=len(x) or np.max(np.abs(y),initial=0)>1:return x.copy(),{'applied':False,'reason':err or 'unsafe_duration_or_peak'}
    return y,{'applied':True,'mode':'static_phrase','requested_st':st,'requires_timestamp_review':True}

def probe_static(ffmpeg,sr=24000):
    t=np.arange(sr*3)/sr;x=(.16*np.sin(2*np.pi*150*t)).astype(np.float32);y,r=static_pitch(x,sr,2,ffmpeg)
    hz=frequency(y[sr:2*sr],sr);target=150*2**(2/12)
    return {'supported':bool(r['applied'] and abs(hz-target)<=5),'measured_hz':hz,'expected_hz':target,'input_frames':len(x),'output_frames':len(y)}

def measure_effect(before,after,plan):
    """Pass BVI3 YIN curves before and after pitch. Equal sample count is not phonetic alignment.
    Conservative proxy; not proof of naturalness or emotion. Reject when no reliable movement.
    """
    t=np.asarray(before.time,float);v=np.asarray(before.voiced,bool)&np.asarray(after.voiced,bool)
    if not np.array_equal(t,np.asarray(after.time,float)):return {'verified':False,'reason':'grid_mismatch'}
    f=np.asarray(before.f0,float);g=np.asarray(after.f0,float);q=np.asarray(before.confidence,float);r=np.asarray(after.confidence,float)
    desired=np.interp(t,plan['time'],plan['pitch_st']);v&=np.isfinite(f)&np.isfinite(g)&(f>0)&(g>0)&(q>=.8)&(r>=.8)&(abs(desired)>=.35)
    if v.sum()<10:return {'verified':False,'reason':'insufficient_voiced_evidence','frames':int(v.sum())}
    observed=12*np.log2(g[v]/f[v]);expected=desired[v];agreement=float(np.mean(observed*expected>0));error0=float(np.median(abs(expected)));error1=float(np.median(abs(expected-observed)))
    return {'verified':bool(agreement>=.55 and error0-error1>=.05),'frames':int(v.sum()),'direction_agreement':agreement,'median_error_before_st':error0,'median_error_after_st':error1,'reason':'acoustic_proxy_only'}
