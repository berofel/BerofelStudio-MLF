"""FFmpeg meter only: apply linear gain in Python, never dynamic loudnorm silently."""
import json,re,subprocess,math
import numpy as np
from .core import audio

def measure(x,sr,ffmpeg,timeout=90):
    x=audio(x)
    p = subprocess.run(
        [str(ffmpeg), '-hide_banner', '-nostdin', '-f', 'f32le', '-ar', str(sr), '-ac', '1',
         '-i', 'pipe:0', '-af', 'loudnorm=I=-16:TP=-1:LRA=11:print_format=json', '-f', 'null', '-'],
        input=x.astype('<f4').tobytes(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        timeout=timeout, check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    for block in reversed(re.findall(r'\{[^{}]*\}',p.stderr.decode(errors='replace'))):
        d=json.loads(block)
        if 'input_i' in d:
            v={k:float(d[k]) for k in ('input_i','input_tp','input_lra')}
            if not all(math.isfinite(a) for a in v.values()):raise ValueError('nonfinite loudness')
            return v
    raise ValueError('loudness meter missing JSON')

def master(x,sr,ffmpeg,*,target=-16.,ceiling=-1.,max_gain=6.):
    if not ffmpeg:return x.copy(),{'status':'skipped','reason':'meter_unavailable'}
    try:
        before=measure(x,sr,ffmpeg);g=min(target-before['input_i'],ceiling-.15-before['input_tp'],max_gain)
        y=(x*10**(g/20)).astype(np.float32)
        if np.max(abs(y))>=1:raise ValueError('sample peak overflow')
        # Measure quantized output exactly as exported.
        q=np.rint(y*32768).clip(-32768,32767).astype('<i2').astype(np.float32)/32768
        after=measure(q,sr,ffmpeg)
        if after['input_tp']>ceiling+.02:raise ValueError('true peak validation failed')
        return y,{'status':'applied','gain_db':g,'before':before,'after_pcm16':after,'target_lufs':target,'ceiling_dbtp':ceiling,'target_reached':abs(after['input_i']-target)<=.5,'mode':'linear_headroom_limited'}
    except (OSError,subprocess.SubprocessError,ValueError,KeyError) as e:return x.copy(),{'status':'skipped','reason':str(e)[:300]}
