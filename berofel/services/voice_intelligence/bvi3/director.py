"""Deterministic PT-BR narrative planning. Scores are heuristics, not probabilities."""
from dataclasses import dataclass, asdict, replace
import re, unicodedata, math

VERSION = '3.0.0-alpha.1'
# V,A,D; emotional direction token (upstream uses sad, not sadness).
STATES = {'neutral':(0,.4,.5), 'joy':(.8,.65,.6), 'sadness':(-.75,.2,.25),
          'fear':(-.8,.85,.15), 'anger':(-.8,.9,.9), 'surprise':(.1,.9,.4),
          'disgust':(-.75,.5,.6)}
# style: base emotion, relative WPM, median F0 delta st, range ratio, energy dB, gap ms
STYLES = {
 'neutral':('neutral',1,0,1,0,250), 'joy':('joy',1.04,.5,1.15,1,220),
 'euphoria':('joy',1.08,.8,1.3,2,160), 'sadness':('sadness',.92,-.5,.85,-1.5,450),
 'melancholy':('sadness',.94,-.4,.85,-1,420), 'fear':('fear',1.04,.5,1.15,.5,250),
 'panic':('fear',1.08,.8,1.3,1.5,180), 'anger':('anger',1.04,.3,1.15,2,180),
 'indignation':('anger',.98,.3,1.1,1,300), 'surprise':('surprise',1,.5,1.25,1,320),
 'disgust':('disgust',.96,-.2,1.1,0,320), 'suspense':('fear',.92,-.3,.9,-1,480),
 'terror':('fear',.96,.2,1.1,-.5,480), 'humor':('neutral',1,0,1.15,.5,280),
 'sarcasm':('neutral',.98,0,1.05,0,350), 'irony':('neutral',.98,0,1.05,0,350),
 'relief':('neutral',.96,-.2,.9,-.5,350), 'curiosity':('neutral',.98,.2,1.1,0,280),
 'confidence':('neutral',.97,0,1,1,300), 'authority':('neutral',.97,-.2,1,1,300),
 'calm':('neutral',.92,0,.9,-1,450), 'affection':('neutral',.96,0,1,-.5,330),
 'anxiety':('fear',1.04,.3,1.1,0,250), 'advertising':('joy',1.04,.4,1.15,1,250),
 'documentary':('neutral',.98,0,1,0,300), 'educational':('neutral',.96,0,1,0,300),
 'cinematic':('neutral',.96,0,1,0,350), 'conversational':('neutral',1,0,1,0,250),
 'enthusiasm':('joy',1.06,.5,1.2,1,200), 'romance':('neutral',.95,0,1,-.5,350),
 'whisper':('neutral',1,0,1,0,250), # unsupported neural; never fake whisper with volume
}
CUES = {
 'joy':{'feliz':1.2,'alegria':1.3,'comemorar':1.4,'conseguimos':1.1,'finalmente conseguimos':1.6,'vitoria':1.3,'deu certo':1.4,'maravilhoso':1.2,'adorei':1.2,'fantastico':1.3},
 'sadness':{'triste':1.4,'tristeza':1.4,'adeus':1.1,'saudade':1.1,'chorei':1.3,'perdi':.8,'luto':1.4,'decepcao':1.2},
 'fear':{'medo':1.4,'terror':1.4,'apavorado':1.5,'panico':1.5,'assustado':1.3,'susto':1.2,'desesperado':1.3,'meu coracao disparou':1.5,'passos no escuro':1.2},
 'anger':{'raiva':1.4,'furioso':1.5,'absurdo':1.2,'inaceitavel':1.4,'indignado':1.4,'que odio':1.5,'isso nao pode continuar':1.2},
 'surprise':{'de repente':1.2,'inesperado':1.4,'nao acredito':1.1,'como assim':1.4,'surpresa':1.3,'quem diria':1.2},
 'disgust':{'nojo':1.5,'nojento':1.5,'repugnante':1.5,'asco':1.5,'que horror':.6},
}
NEG={'nao','nunca','jamais','nem','sem'}
INT={'muito','extremamente','completamente','totalmente','tao','demais'}
CONTRAST={'mas','porem','contudo','entretanto','so que','na verdade','de repente','ate que','era apenas','finalmente'}
STOP=set('a o os as um uma de do da dos das e ou que se em no na nos nas por para com ao aos eu ele ela eles elas voce isso isto foi era ser estar ter me te lhe meu minha seu sua'.split())
WORD=re.compile(r"[^\W_]+(?:[-’'][^\W_]+)*",re.UNICODE)

def norm(s):
    return ''.join(c for c in unicodedata.normalize('NFKD',s.casefold()) if not unicodedata.combining(c))

def tokens(s): return [(norm(m.group()),m.start(),m.end()) for m in WORD.finditer(s)]
def has(s,p): return bool(re.search(r'(?<!\w)'+re.escape(p)+r'(?!\w)',s))
def clamp(x,a=0.,b=1.): return min(b,max(a,x))

@dataclass(frozen=True)
class Sentence:
    index:int; start:int; end:int; text:str; scene:int; speaker:str
    emotion:str; style:str; speech_act:str; attitude:str; intensity:float
    confidence:float; valence:float; arousal:float; dominance:float
    evidence:dict; focus:tuple; pause_ms:int; manual:bool=False
    def to_dict(self): return asdict(self)

def default_spans(text):
    # Fallback only. Prefer existing sentence_spans to preserve abbreviation handling.
    for m in re.finditer(r'[^.!?\n]+(?:[.!?]+|(?=\n|$))|[^\s]',text):
        a,b=m.span(); s=text[a:b]; left=len(s)-len(s.lstrip()); right=len(s.rstrip());
        if right>left: yield a+left,a+right

def evidence(text):
    ts=tokens(text); words=[t[0] for t in ts]; s=norm(text); result={e:0. for e in STATES}
    third=bool(re.match(r'^\s*(ele|ela|eles|elas)\b',s))
    attribution=.45 if third and not re.search(r'[“"—]',text) else 1.
    for e, cues in CUES.items():
        used=set()
        for phrase, weight in sorted(cues.items(),key=lambda p:-len(p[0])):
            p=phrase.split(); n=len(p)
            for i in range(len(words)-n+1):
                if words[i:i+n]!=p or used.intersection(range(i,i+n)): continue
                used.update(range(i,i+n))
                prev=words[max(0,i-3):i]
                # Do not let negation leak across a punctuation/contrast boundary.
                prev_text=s[ts[max(0,i-3)][1]:ts[i][1]] if i else ''
                if re.search(r'[,;.!?]|\b(mas|porem|contudo)\b',prev_text):
                    prev= re.split(r'[,;.!?]|\b(?:mas|porem|contudo)\b',prev_text)[-1].split()
                result[e]+=weight*(.25 if NEG.intersection(prev) else 1.)*(1.35 if INT.intersection(prev) else 1.)*attribution
    if any(result[e]>=.8 for e in STATES if e!='neutral') and '!' in text:
        for e in ('joy','anger','fear','surprise'):
            if result[e]>=.8: result[e]+=min(.3,.1*text.count('!'))
    result['neutral']=.75
    return result

def classify_act(text):
    s=norm(text).strip(); w=[x[0] for x in tokens(s)]
    if not w:return 'statement'
    if '?' in text:
        if re.match(r'^(voce |voces )?(pode|poderia|poderiam)\b',s):return 'request'
        if w[0] in {'quem','qual','quais','quando','onde','como','quanto'} or s.startswith('por que'):return 'wh_question'
        return 'yes_no_question'
    if w[0] in {'cuidado','atencao','pare','corra'}:return 'warning'
    if any(has(s,p) for p in ('era apenas','na verdade','descobri que','mas havia')):return 'revelation'
    if any(has(s,p) for p in ('primeiro','segundo','por fim')):return 'enumeration'
    if any(has(s,p) for p in ('finalmente conseguimos','deu certo','parabens')):return 'celebration'
    if any(has(s,p) for p in ('tudo vai ficar bem','vai passar')):return 'comfort'
    if any(has(s,p) for p in ('voce precisa','experimente','aproveite')):return 'persuasion'
    return 'exclamation' if '!' in text else 'statement'

def style_for(text,emotion,prior):
    s=norm(text); p=norm(prior); act=classify_act(text)
    if any(has(s,x) for x in ('ironicamente','sarcasmo','so que nao')) or (any(has(s,x) for x in ('que maravilha','que otimo','parabens')) and any(has(s,x) for x in ('erro','perdi','falhou','deu errado'))):return 'sarcasm'
    if any(has(s,x) for x in ('era apenas','era so')) and any(has(p,x) for x in ('medo','susto','barulho','porta','escuro','coracao disparou')):return 'relief'
    if any(has(s,x) for x in ('piada','engracado','para minha surpresa era so')):return 'humor'
    if emotion=='joy' and any(has(s,x) for x in ('finalmente','nao acredito','incrivel','conseguimos','melhor dia')) and evidence(text)['joy']>=1.4:return 'euphoria'
    if any(has(s,x) for x in ('lentamente','silencio','do outro lado','passos','na escuridao','sem fazer barulho')) and (emotion=='fear' or any(has(p,x) for x in ('barulho','medo','susto','de repente'))):return 'suspense'
    if emotion=='fear' and has(s,'panico'):return 'panic'
    if act=='comfort':return 'calm'
    if act in ('yes_no_question','wh_question') and emotion=='neutral':return 'curiosity'
    return emotion

def focus_words(text,offset,previous):
    ts=tokens(text); prior={x[0] for x in tokens(previous)}; ranked=[]
    for i,(w,a,b) in enumerate(ts):
        if w in STOP or len(w)<2:continue
        before=ts[i-1][0] if i else ''
        contrast=1. if before in {'mas','apenas','somente','nao','porem'} or w=='nao' else 0.
        score=.45*contrast+.25*(w not in prior)+.20*(i==len(ts)-1)+.10*(len(w)>=6)
        if text[a:b].isupper() and len(w)>2:score+=.5
        if score>=.55:ranked.append((score,a,b,w))
    return tuple({'text':text[a:b],'start':offset+a,'end':offset+b,'score':round(sc,3)} for sc,a,b,w in sorted(sorted(ranked,reverse=True)[:1],key=lambda z:z[1]))

def plan(text, *, spans=None, scene_ids=None, speaker_ids=None, overrides=None, style='neutral', mode='auto', intensity=1., rho=.5, transition=.30):
    """spans: exact original character offsets; optional manual metadata keyed by zero-based index."""
    if mode not in {'auto','manual','off'} or style not in STYLES:raise ValueError('modo/estilo inválido')
    if not math.isfinite(intensity) or not 0<=intensity<=1 or not 0<=rho<=1 or transition<0 or not math.isfinite(transition):raise ValueError('parâmetros inválidos')
    spans=list(default_spans(text) if spans is None else spans); n=len(spans); overrides=overrides or {}; scenes=[]; speakers=[]; raw=[]; prev_end=0; scene=0
    for i,(a,b) in enumerate(spans):
        if not 0<=prev_end<=a<b<=len(text):raise ValueError('offsets inválidos')
        if re.search(r'\n\s*\n',text[prev_end:a]):scene+=1
        scenes.append(scene if scene_ids is None else scene_ids[i]); speakers.append('narrator' if speaker_ids is None else speaker_ids[i]); raw.append(evidence(text[a:b]));prev_end=b
    if not n:return []
    states=list(STATES); local=[]; locked={}
    for i,(a,b) in enumerate(spans):
        ov=overrides.get(i,{})
        if mode=='off': locked[i]='neutral'
        elif mode=='manual' or 'style' in ov or 'emotion' in ov:
            st=ov.get('style',style); e=ov.get('emotion',STYLES[st][0]);
            if e not in STATES:raise ValueError('emoção inválida')
            locked[i]=e
        vals={e:raw[i][e] for e in states}; den=1.
        for j in range(max(0,i-2),min(n,i+3)):
            if j==i or scenes[j]!=scenes[i] or speakers[j]!=speakers[i]:continue
            # Explicit contrast/reveal blocks propagation across that boundary.
            if any(any(has(norm(text[spans[k][0]:spans[k][1]]),c) for c in CONTRAST) for k in range(min(i,j)+1,max(i,j)+1)):continue
            w=rho**abs(j-i); den+=w
            for e in states: vals[e]+=w*raw[j][e]
        local.append({e:.75*raw[i][e]+.25*vals[e]/den for e in states})
    paths=[]; scores=[]
    for i in range(n):
        d={}; back={}; reset=i==0 or scenes[i]!=scenes[i-1] or speakers[i]!=speakers[i-1]
        a,b=spans[i]; reveal=any(has(norm(text[a:b]),c) for c in CONTRAST)
        for e in states:
            emit=local[i][e] if i not in locked or locked[i]==e else -1e9
            if reset: d[e]=emit;back[e]=None
            else:
                def cost(j):return transition*math.dist(STATES[j],STATES[e])*(.15 if reveal else 1.)
                j=max(states,key=lambda j:scores[-1][j]-cost(j)); d[e]=emit+scores[-1][j]-cost(j);back[e]=j
        scores.append(d);paths.append(back)
    chosen=['neutral']*n; e=max(states,key=scores[-1].get)
    for i in range(n-1,-1,-1):
        chosen[i]=e; prev=paths[i][e];e=prev if prev is not None else (max(states,key=scores[i-1].get) if i else 'neutral')
    out=[]
    for i,(a,b) in enumerate(spans):
        s=text[a:b]; prev=text[spans[i-1][0]:spans[i-1][1]] if i and scenes[i]==scenes[i-1] and speakers[i]==speakers[i-1] else '';ov=overrides.get(i,{})
        e=chosen[i]; ranked=sorted(local[i].values(),reverse=True); margin=local[i][e]-max((local[i][x] for x in states if x!=e),default=0); conf=clamp(margin/(abs(local[i][e])+.75))
        manual=i in locked; conf=1. if manual else conf
        if not manual and conf<.12:e='neutral'
        st='neutral' if mode=='off' else ov.get('style',style if mode=='manual' else (e if 'emotion' in ov else style_for(s,e,prev)));
        if not manual and st in {'suspense','relief','sarcasm','humor','euphoria'}:conf=max(conf,.35) # distinct style evidence, still heuristic
        if st not in STYLES:raise ValueError('estilo inválido')
        it=float(ov.get('intensity',intensity if manual else intensity*(.35+.65*conf)))
        if not math.isfinite(it) or not 0<=it<=1:raise ValueError('intensidade inválida')
        if mode=='off':it=0.
        v,ar,d=STATES[e]; act=classify_act(s); attitude=st if st in {'sarcasm','irony','confidence','authority','affection','curiosity'} else 'none'
        out.append(Sentence(i,a,b,s,scenes[i],speakers[i],e,st,act,attitude,it,conf,v,ar,d,dict(local[i]),focus_words(s,a,prev) if mode!='off' else (),int(STYLES[st][5]),manual))
    return out
