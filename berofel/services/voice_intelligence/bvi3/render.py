"""Optional local FFmpeg adapter; no shell, no fake capability. PCM in/out."""
import subprocess, tempfile, pathlib, math
import numpy as np
from .acoustic import signal

def pitch_dynamic(x,sr,commands,ffmpeg,*,timeout=60):
    x=signal(x); commands=list(commands)
    if not commands:return x.copy(),{'applied':False,'reason':'no_change'}
    if not all(math.isfinite(t) and math.isfinite(v) and t>=0 and 2**(-1/12)-1e-8<=v<=2**(1/12)+1e-8 for t,v in commands):raise ValueError('comando fora dos limites')
    exe=str(pathlib.Path(ffmpeg).resolve())
    with tempfile.TemporaryDirectory(prefix='bvi3-') as d:
        p=pathlib.Path(d);(p/'pitch.txt').write_text('\n'.join(f'{t:.6f} rubberband@bvi pitch {v:.9f};' for t,v in commands),encoding='ascii')
        args=[exe,'-hide_banner','-loglevel','debug','-nostdin','-f','f32le','-ar',str(sr),'-ac','1','-i','pipe:0','-af','asendcmd=f=pitch.txt,rubberband@bvi=tempo=1:pitch=1:formant=preserved:pitchq=consistency','-f','f32le','-ac','1','-ar',str(sr),'pipe:1']
        try:
            r = subprocess.run(args, input=x.astype('<f4').tobytes(), capture_output=True,
                               cwd=d, timeout=timeout, check=False,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError,subprocess.TimeoutExpired):return x.copy(),{'applied':False,'reason':'runtime_unavailable_or_timeout'}
    # Do not assume commands succeeded: require explicit success in FFmpeg debug logs.
    log=r.stderr.decode('utf8','replace'); replies=log.count('Command reply for command #0: ret:Success')
    if r.returncode or replies<len(commands) or len(r.stdout)%4:return x.copy(),{'applied':False,'reason':'commands_not_confirmed'}
    y=np.frombuffer(r.stdout,dtype='<f4').copy()
    # Exact duration required for timestamp preservation. Do not truncate speech or invent mapping.
    if len(y)!=len(x) or not np.isfinite(y).all() or (len(y) and np.max(np.abs(y))>max(1.,np.max(np.abs(x)))):return x.copy(),{'applied':False,'reason':'length_or_signal_changed_unsafely','output_samples':len(y)}
    return y,{'applied':True,'commands':len(commands),'requires_listening':True}
