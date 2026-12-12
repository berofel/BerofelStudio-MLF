"""BVI 3.1: additive performance controls. NumPy only; reuse BVI 3 director and YIN.
Targets are engineering hypotheses, not universal PT-BR prosody or validated emotion scores.
"""
from dataclasses import dataclass, asdict
import math, re
import numpy as np

TOKENS={'joy':'joy','sadness':'sad','anger':'ang','fear':'fear','surprise':'surprise','disgust':'disgust'}
# relative median shift (st), range expansion, energy dB, rate, gap ms
STYLES={
 'neutral':(0,1,0,1,210),'curiosity':(.3,1.2,.3,1,230),'joy':(.7,1.30,1.2,1.04,190),
 'euphoria':(1.2,1.55,2.0,1.10,160),'sadness':(-.8,.8,-1.5,.91,370),'melancholy':(-.7,.82,-1.2,.91,390),
 'anger':(.5,1.3,2,1.05,190),'indignation':(.25,1.25,1.4,.98,260),
 'fear':(.8,1.35,.5,1.04,260),'panic':(1.2,1.5,1,1.09,160),'terror':(.25,1.2,-.4,.94,380),
 'suspense':(-.35,1.15,-.8,.92,450),'surprise':(.7,1.5,1.1,1,270),'disgust':(-.3,1.2,.1,.95,300),
 'humor':(.15,1.2,.4,.99,300),'sarcasm':(-.15,1.12,0,.97,320),'irony':(-.15,1.12,0,.97,320),
 'relief':(-.25,.9,-.4,.95,300),'confidence':(0,1.15,1,.98,240),'authority':(-.2,1.12,1.2,.97,260),
 'calm':(-.15,.9,-.7,.94,350),'affection':(.05,1.03,-.5,.95,300),'anxiety':(.5,1.3,.3,1.06,220),
 'advertising':(.5,1.4,1.4,1.05,200),'documentary':(0,1.1,0,.98,270),'educational':(0,1.15,.3,.97,270),
 'cinematic':(0,1.2,0,.96,330),'conversational':(0,1.12,0,1,210),'enthusiasm':(.7,1.35,1.4,1.06,190),
 'romance':(0,1.04,-.5,.94,330),'whisper':(0,1,0,1,250)}
NEURAL={'joy':'joy','euphoria':'joy','enthusiasm':'joy','advertising':'joy','sadness':'sadness','melancholy':'sadness','anger':'anger','indignation':'anger','fear':'fear','panic':'fear','terror':'fear','suspense':'fear','anxiety':'fear','surprise':'surprise','disgust':'disgust'}
# Times are relative to reliable voiced interval, not character positions. Broad phrase guidance only.
ACTS={
 'statement':((0,.15),(.25,.45),(.65,.05),(.86,-.5),(1,-1.05)),
 'yes_no_question':((0,-.2),(.45,-.35),(.72,.25),(.88,1.6),(1,.45)),
 'wh_question':((0,1.25),(.22,.75),(.55,.1),(.83,-.35),(1,-.85)),
 'request':((0,.25),(.3,.5),(.7,.15),(.9,-.35),(1,-.65)),
 'exclamation':((0,.1),(.32,1.2),(.62,.6),(.82,.9),(1,-.45)),
 'warning':((0,1.15),(.28,.8),(.65,.25),(1,-.55)),
 'revelation':((0,-.25),(.45,-.15),(.72,1.1),(1,-.4)),
 'enumeration':((0,.15),(.5,.5),(.83,.9),(1,.4)),
 'celebration':((0,.25),(.35,1.2),(.65,.5),(.85,.95),(1,-.25)),
 'comfort':((0,.2),(.4,.45),(.75,-.1),(1,-.65)),
 'persuasion':((0,.1),(.45,.7),(.75,.2),(1,-.5)),
 'continuation':((0,0),(.5,.3),(.82,.65),(1,.3)),
 'rhetorical':((0,.4),(.45,.1),(.8,.9),(1,-.4)),
 'neutral':((0,0),(1,0))}

@dataclass(frozen=True)
class Directive:
    start:int; end:int; style:str; intensity:float=1.; act:str|None=None
    pitch_st:float=0.; gain_db:float=0.; rate:float|None=None; pause_ms:int|None=None
    # manual custom contour is semitones relative to phrase median
    contour:tuple|None=None
    focus_offsets:tuple=()  # source character spans; host must map to normalized words
    intensity_curve:tuple|None=None  # normalized within the unit; DSP only, not neural morphing

def valid_directive(d,text):
    if not 0<=d.start<d.end<=len(text) or not text[d.start:d.end].strip():raise ValueError('intervalo inválido')
    if d.style not in STYLES or d.act is not None and d.act not in ACTS:raise ValueError('estilo/ato inválido')
    if not all(math.isfinite(v) for v in (d.intensity,d.pitch_st,d.gain_db)) or not 0<=d.intensity<=1 or abs(d.pitch_st)>3 or abs(d.gain_db)>4:raise ValueError('intensidade/pitch/ganho inválido')
    if d.rate is not None and (not math.isfinite(d.rate) or not .8<=d.rate<=1.2):raise ValueError('velocidade inválida')
    if d.pause_ms is not None and not 0<=d.pause_ms<=1500:raise ValueError('pausa inválida')
    if d.contour is not None:check_anchors(d.contour)
    if d.intensity_curve is not None:
        a=check_anchors(d.intensity_curve)
        if np.any(a[:,1]<0) or np.any(a[:,1]>1):raise ValueError("envelope de intensidade inválido")
    for a,b in d.focus_offsets:
        if not d.start<=a<b<=d.end:raise ValueError("ênfase fora da seleção")
    for p in (d.start,d.end):
        if 0<p<len(text) and text[p-1].isalnum() and text[p].isalnum():raise ValueError('não cortar dentro de palavra')

def check_anchors(anchors):
    a=np.asarray(anchors,dtype=float)
    if a.ndim!=2 or a.shape[1]!=2 or len(a)<2 or not np.isfinite(a).all() or a[0,0]!=0 or a[-1,0]!=1 or np.any(np.diff(a[:,0])<=0) or np.max(np.abs(a[:,1]))>4:raise ValueError('contorno inválido')
    return a

def split_spans(text, spans, directives=(), *, split_contrast=True):
    """Use host sentence spans, preserve every non-whitespace character. Split only at
    explicit contrasts after punctuation or user-selected word boundaries. No syllable splitting."""
    spans=list(spans); ds=sorted(directives,key=lambda d:d.start); last=0
    for d in ds:
        valid_directive(d,text)
        if d.start<last:raise ValueError('diretivas sobrepostas')
        last=d.end
    last=0;out=[]
    for a,b in spans:
        if not 0<=last<=a<b<=len(text) or text[last:a].strip():raise ValueError('spans perdem texto ou se sobrepõem')
        last=b; cuts={a,b}
        if split_contrast:
            for m in re.finditer(r'[,;:]\s+(?=(?:mas|porém|contudo|entretanto|só que|no entanto)\b)',text[a:b],re.I):
                p=a+m.end()
                if len(text[a:p].split())>=3 and len(text[p:b].split())>=3:cuts.add(p)
        for d in ds:
            for p in (d.start,d.end):
                if a<p<b:cuts.add(p)
        s=sorted(cuts)
        for l,r in zip(s,s[1:]):
            while l<r and text[l].isspace():l+=1
            while r>l and text[r-1].isspace():r-=1
            if l<r:out.append((l,r))
    if text[last:].strip():raise ValueError('spans perdem fim do texto')
    return out

def plan_units(text, director, spans, directives=(), *, automatic=True, intensity=1., split_contrast=True):
    """director = existing bvi3.director.plan. Returns host sentences and overrides.
    Automatic classification may be wrong; explicit ranges override it. Off must bypass at host."""
    ds=list(directives); units=split_spans(text,spans,ds,split_contrast=split_contrast); overrides={}; controls={}
    for i,(a,b) in enumerate(units):
        d=next((d for d in ds if d.start<=a and b<=d.end),None)
        if d:overrides[i]={'style':d.style,'intensity':d.intensity};controls[i]=d
        elif not automatic:overrides[i]={'style':'neutral','intensity':intensity}
    planned=director(text,spans=units,overrides=overrides,intensity=intensity)
    return [(s,controls.get(i)) for i,s in enumerate(planned)]

def resolve_act(sentence, directive=None):
    """Keep continuation at internal comma/semicolon/colon instead of forced declarative closure."""
    if directive and directive.act:return directive.act
    if sentence.text.rstrip().endswith((',', ';', ':')) and sentence.speech_act=='statement':return 'continuation'
    return sentence.speech_act if sentence.speech_act in ACTS else 'statement'

def utf16_to_offset(text,index):
    """Qt QTextCursor positions count UTF-16 code units. Reject split surrogate pairs."""
    if not isinstance(index,int) or index<0:raise ValueError('offset inválido')
    n=0
    for i,c in enumerate(text):
        if n==index:return i
        n+=2 if ord(c)>0xffff else 1
        if n>index:raise ValueError('offset divide par UTF-16')
    if n==index:return len(text)
    raise ValueError('offset fora do texto')

def neural_request(style,intensity,confidence,*,manual=False,emotion=None,calibrated=None):
    """Confidence chooses whether automatic inference is safe; it does NOT attenuate acting twice.
    Calibration strength keys are effective approved values, not percentages of emotion."""
    if style not in STYLES or not all(math.isfinite(x) and 0<=x<=1 for x in (intensity,confidence)):raise ValueError('pedido inválido')
    e=NEURAL.get(style,emotion if style=='neutral' else 'neutral') or 'neutral'
    if e not in TOKENS or intensity==0 or (not manual and confidence<.20):return {'emotion':'neutral','token':None,'strength':0.,'requested_intensity':intensity,'reason':'neutral_or_uncertain'}
    a=float(calibrated) if calibrated is not None else (.15 if intensity<.34 else .25 if intensity<.75 else .35)
    if not math.isfinite(a) or not 0<=a<=.35:raise ValueError('força inválida')
    return {'emotion':e,'token':TOKENS[e],'strength':a,'requested_intensity':intensity,'reason':'calibrated' if calibrated is not None else 'trial_not_validated'}

def group_jobs(jobs, *, independent=True):
    """jobs=(index,effective_profile_key); never drop requested profiles to meet a guessed budget.
    Group only when host certifies no cross-request context; otherwise maintain order."""
    jobs=list(jobs)
    if len({i for i,k in jobs})!=len(jobs):raise ValueError('IDs duplicados')
    groups=[];seen={}
    for i,k in jobs:
        if independent:
            if k not in seen:seen[k]=len(groups);groups.append((k,[]))
            groups[seen[k]][1].append(i)
        elif groups and groups[-1][0]==k:groups[-1][1].append(i)
        else:groups.append((k,[i]))
    return groups

def smooth(u):
    u=np.clip(u,0,1);return u*u*(3-2*u)

def curve(t,anchors):
    a=check_anchors(anchors);u=np.clip(np.asarray(t,dtype=float),0,1);i=np.clip(np.searchsorted(a[:,0],u,side='right')-1,0,len(a)-2);f=(u-a[i,0])/(a[i+1,0]-a[i,0]);return a[i,1]+(a[i+1,1]-a[i,1])*smooth(f)

def make_curve(curves, *, style, act, intensity=1., manual=None, focus_regions=(), baseline=None, off=False, max_pitch=2.5, max_gain=3., strength=.70):
    """curves from BVI 3 YIN. Relative phrasing is usable without cross-utterance baseline;
    global emotion correction without baseline is only a modest experimental manual choice.
    Focus regions MUST be verified raw-time word intervals from BVI 3 align, never guessed.
    Return requested targets, pitch offsets in st, gain dB, rate request, pause target.
    """
    if style not in STYLES or act not in ACTS or not all(math.isfinite(x) for x in (intensity,max_pitch,max_gain,strength)) or not 0<=intensity<=1 or not 0<=strength<=1 or not 0<=max_pitch<=3 or not 0<=max_gain<=4:raise ValueError('plano inválido')
    t=np.asarray(curves.time,float);f=np.asarray(curves.f0,float);q=np.asarray(curves.confidence,float);v=np.asarray(curves.voiced,bool)&np.isfinite(f)&(f>0)&np.isfinite(q)&(q>=.8); z=np.zeros_like(t)
    if not (t.ndim==1 and t.shape==f.shape==q.shape==v.shape and np.isfinite(t).all() and np.all(np.diff(t)>0)):raise ValueError('curvas inválidas')
    if off or intensity==0:return dict(time=t,pitch_st=z,gain_db=z.copy(),rate=1.,pause_ms=None,status='off',voiced=v)
    shift,spread,energy,rate,pause=STYLES[style]; custom=manual.contour if manual and manual.contour is not None else None
    if manual and manual.act:act=manual.act
    rate=1+(rate-1)*intensity if manual is None or manual.rate is None else manual.rate
    pause=round(210+(pause-210)*intensity) if manual is None or manual.pause_ms is None else manual.pause_ms
    gain=z.copy();pitch=z.copy(); target=z.copy(); base=baseline or {};status='insufficient_voicing'; local=np.ones_like(t)*intensity
    if v.sum()>=12 and t[v][-1]-t[v][0]>=.25:
        l,r=t[v][[0,-1]];u=np.clip((t-l)/(r-l),0,1);med=float(np.median(f[v]));p=z.copy();p[v]=12*np.log2(f[v]/med)
        if manual and manual.intensity_curve is not None:
            local=intensity*curve(u,manual.intensity_curve)
        # Relative shape correction: preserve microprosody instead of replacing full curve.
        # Smooth local baseline using voiced-only Gaussian-like box averaging (~120 ms).
        step=float(np.median(np.diff(t))) if len(t)>1 else .01;n=max(1,round(.12/step));n=min(n,max(1,(len(t)-1)//2));k=np.hanning(2*n+3)[1:-1];k/=k.sum()
        num=np.convolve(p*v,k,'same');den=np.convolve(v.astype(float),k,'same');sm=num/np.maximum(den,1e-8)
        target=curve(u,custom or ACTS[act]); rel=target*(.6+.4*intensity)*spread
        # Do not pull adequate original contours toward a universal absolute frequency.
        # Pitch range expansion uses existing smoothed contour; caps are experimental.
        if custom is not None:
            residual=(rel-sm)*strength
        else:
            # Only add missing directional contrast; do not flatten an already stronger natural accent.
            missing=np.where(rel>.12,np.maximum(rel-sm,0),np.where(rel<-.12,np.minimum(rel-sm,0),0.))
            residual=missing*strength + .18*(spread-1)*sm
        ref=base.get('f0_median')
        if ref is not None and math.isfinite(float(ref)) and ref>0:residual+=np.clip(12*np.log2(ref/med)+shift*intensity,-1.5,1.5)*.55
        elif manual is not None:residual+=.45*shift*intensity
        if manual is not None:residual+=manual.pitch_st
        # Raised/lowered accents, no mandatory rise on every question.
        for a,b in focus_regions:
            if not (math.isfinite(a) and math.isfinite(b) and 0<=a<b<=t[-1]+step and b-a>=.12):continue
            w=smooth((t-a)/min(.07,(b-a)/2))*smooth((b-t)/min(.07,(b-a)/2))
            pitch+=.7*w*local;gain+=1.1*w*local
        pitch+=residual*local
        # Broad dynamic accents independent of ASR; no guessed word boundaries.
        gain+=np.clip(target,-1.2,1.2)*.65*local
        # Smooth command trajectory across short unvoiced gaps; only estimate targets in voiced frames.
        # Fill short gaps by interpolation for pitch processor stability; long gaps ramp to zero.
        ids=np.flatnonzero(v);p2=np.interp(t,t[v],pitch[v]);near=np.minimum(np.abs(t-t[v][np.clip(np.searchsorted(t[v],t),0,len(ids)-1)]),np.abs(t-t[v][np.clip(np.searchsorted(t[v],t)-1,0,len(ids)-1)]))
        pitch=np.clip(p2*smooth(1-near/.08),-max_pitch,max_pitch);status='relative_contour'
    # Gain: shape accent and preserve transients; silence stays silence.
    gain+=energy*local*(.6 if manual is None else 1.)
    if manual:gain+=manual.gain_db
    gain=np.clip(gain,-max_gain,max_gain)
    return dict(time=t,pitch_st=pitch,gain_db=gain,rate=rate,pause_ms=pause,status=status,voiced=v,target_st=target)

def apply_gain(x,sr,plan):
    x=np.asarray(x,np.float32)
    if x.ndim!=1 or not np.isfinite(x).all() or sr<=0:raise ValueError('PCM inválido')
    if not len(x) or not len(plan['time']) or np.max(np.abs(plan['gain_db']),initial=0)<1e-7:return x.copy(),0.
    g=np.interp(np.arange(len(x))/sr,plan['time'],plan['gain_db']);y=x*10**(g/20);peak=float(np.max(np.abs(y)))
    reduction=min(0.,20*math.log10(.98/max(peak,1e-12)))
    if reduction<0:y*=10**(reduction/20)
    return y.astype(np.float32),reduction
