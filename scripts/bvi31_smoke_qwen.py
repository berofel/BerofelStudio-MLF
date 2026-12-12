"""Controlled local Qwen CLI A/B. No installation, no private reference uploads, no autoplay."""
import argparse, hashlib, json, math, subprocess, time, wave, sys
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from berofel.services.voice_intelligence.bvi31.emotion_assets import inspect,BLOBS

def vector(raw):
    x=np.frombuffer(raw,dtype='<f4').astype(np.float64)
    if len(raw)!=4096 or not np.isfinite(x).all() or np.linalg.norm(x)<1e-8:raise ValueError('perfil inválido')
    return x

def shift(x,d,a):
    x=np.asarray(x,dtype=float);d=np.asarray(d,dtype=float)
    if not 0<=a<=.35 or any(v.shape!=(1024,) or not np.isfinite(v).all() or np.linalg.norm(v)<1e-8 for v in (x,d)):raise ValueError('força/vetor inválido')
    n=np.linalg.norm(x);y=x+a*n*d/np.linalg.norm(d);y*=n/np.linalg.norm(y);return y.astype('<f4'),float(np.dot(x,y)/(n*np.linalg.norm(y)))

def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def main():
    p=argparse.ArgumentParser();p.add_argument('--exe',required=True);p.add_argument('--model',required=True);p.add_argument('--neutral',required=True,help='perfil bin privado da voz autorizada');p.add_argument('--assets',required=True);p.add_argument('--out',required=True);p.add_argument('--backend',choices=['int8','mixed'],default='int8');p.add_argument('--seed',type=int,default=42);p.add_argument('--timeout',type=int,default=180);p.add_argument('--emotions',nargs='+',choices=list(BLOBS),default=['joy','sad','ang','fear','surprise','disgust']);a=p.parse_args()
    exe=Path(a.exe).resolve();model=Path(a.model).resolve();neutral=Path(a.neutral).resolve();folder=Path(a.assets).resolve();out=Path(a.out).resolve();out.mkdir(parents=True,exist_ok=False);x=vector(neutral.read_bytes());refhash=digest(neutral)
    help_=subprocess.run([str(exe),'--help'],capture_output=True,timeout=15);helptext=(help_.stdout+help_.stderr).decode(errors='replace');quant='--int8' if a.backend=='int8' else '--quant-mixed-cpu'
    for flag in ('--load-voice','--xvector-only','--text',quant,'--seed'):
        if flag not in helptext:raise RuntimeError('CLI não anuncia '+flag)
    text='Eu não acredito que isso aconteceu. Depois de tanto tempo, finalmente chegou a hora.'
    jobs=[('neutral',0.,None)]+[(e,s,folder/f'dir_{e}.bin') for e in a.emotions for s in (.25,.35)]
    report={'exe_sha256':digest(exe),'neutral_sha256':refhash,'backend':a.backend,'seed':a.seed,'text':text,'samples':[],'warning':'teste isolado CLI, não comprova HTTP nem qualidade; direção genérica não validada para este encoder'}
    for token,strength,path in jobs:
        name=f'{token}_{strength:.2f}';wav=out/(name+'.wav');profile=neutral;cos=1.
        if path is not None:
            raw=path.read_bytes();inspect(raw,token);y,cos=shift(x,vector(raw),strength);profile=out/(name+'.bin');profile.write_bytes(y.tobytes())
        cmd=[str(exe),'-d',str(model),'-l','Portuguese',quant,'--load-voice',str(profile),'--xvector-only','--seed',str(a.seed),'--text',text,'-o',str(wav)]
        item={'name':name,'strength':strength,'cosine':cos,'profile_sha256':digest(profile),'status':'failed'};start=time.perf_counter()
        try:
            r=subprocess.run(cmd,capture_output=True,timeout=a.timeout,cwd=exe.parent);item['exit_code']=r.returncode; (out/(name+'.log')).write_bytes(r.stderr+r.stdout)
            if r.returncode==0 and wav.is_file():
                with wave.open(str(wav),'rb') as w:
                    if w.getnframes()==0 or w.getnchannels()!=1 or w.getsampwidth()!=2 or w.getframerate()!=24000:raise ValueError('WAV inválido')
                    item['duration']=w.getnframes()/w.getframerate()
                item.update(status='generated_unrated',wav_sha256=digest(wav))
        except (OSError,subprocess.TimeoutExpired,ValueError,wave.Error) as e:item['error']=str(e)
        finally:
            item['wall_seconds']=time.perf_counter()-start;report['samples'].append(item);(out/'report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
            if profile!=neutral:profile.unlink(missing_ok=True)
    print(out/'report.json')
if __name__=='__main__':main()
