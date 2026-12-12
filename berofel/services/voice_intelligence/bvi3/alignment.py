"""Unique optimal word alignment; never invent timestamps or phonemes."""
from dataclasses import dataclass
import numpy as np
from .director import tokens

@dataclass(frozen=True)
class Word:
    text:str; start:float; end:float; reliable:bool=True

def align(expected, recognized, duration, *, max_cells=2_000_000):
    """expected list of strings (normalized spoken tokens); recognized list[Word].
    Returns exact unique matches across ALL optimal edit paths, WER counts and uncertainty.
    Word endpoints are approximate ASR boundaries, not phoneme alignment.
    """
    a=[tuple(t[0] for t in tokens(w)) for w in expected]; b=[tuple(t[0] for t in tokens(w.text)) for w in recognized]; n,m=len(a),len(b)
    if (n+1)*(m+1)>max_cells:raise ValueError('alinhar por segmento/janela, não roteiro inteiro')
    d=np.zeros((n+1,m+1),np.int32);d[:,0]=np.arange(n+1);d[0,:]=np.arange(m+1)
    for i in range(1,n+1):
        for j in range(1,m+1):d[i,j]=min(d[i-1,j]+1,d[i,j-1]+1,d[i-1,j-1]+int(a[i-1]!=b[j-1] or not a[i-1]))
    rev=np.zeros_like(d);rev[:,m]=np.arange(n,-1,-1);rev[n,:]=np.arange(m,-1,-1)
    for i in range(n-1,-1,-1):
        for j in range(m-1,-1,-1):rev[i,j]=min(rev[i+1,j]+1,rev[i,j+1]+1,rev[i+1,j+1]+int(a[i]!=b[j] or not a[i]))
    optimum=int(d[n,m]); matches={}; valid_times=all(np.isfinite(w.start) and np.isfinite(w.end) and 0<=w.start<w.end<=duration and (j==0 or recognized[j-1].end<=w.start+1e-6) for j,w in enumerate(recognized))
    for i in range(n):
        candidates=[]; other=False
        for j in range(m+1):
            if d[i,j]+1+rev[i+1,j]==optimum:other=True
            if j<m:
                cost=int(a[i]!=b[j] or not a[i]);
                if d[i,j]+cost+rev[i+1,j+1]==optimum:
                    if cost:other=True
                    else:candidates.append(j)
        if len(candidates)==1 and not other and valid_times and recognized[candidates[0]].reliable:matches[i]=recognized[candidates[0]]
    # one deterministic traceback; counts may differ on other optimum paths.
    i,j=n,m;S=D=I=0
    while i or j:
        if i and j and d[i,j]==d[i-1,j-1]+int(a[i-1]!=b[j-1] or not a[i-1]):S+=int(a[i-1]!=b[j-1] or not a[i-1]);i-=1;j-=1
        elif i and d[i,j]==d[i-1,j]+1:D+=1;i-=1
        else:I+=1;j-=1
    return {'matches':matches,'wer':optimum/n if n else None,'substitutions':S,'deletions':D,'insertions':I,'coverage':len(matches)/n if n else 0.,'timestamps_valid':valid_times}
