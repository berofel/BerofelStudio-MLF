"""Resolve gatilhos do Diretor a partir das palavras temporizadas do ASR."""
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
import re

from .bce.visual_events import Span
from .bce.voice_director import Cue, _normalized


@dataclass(frozen=True)
class _Pattern:
    tokens: tuple[str, ...]
    prefix: int


_REPORTED = frozenset(('disse','disser','dizia','falou','falei','citou','mencionou','escreveu'))
_NEGATORS = frozenset(('nao','nem','nunca','jamais','sem'))


def _patterns(presets):
    patterns={}
    for preset in presets:
        prefix=_normalized(preset.prefix)
        for phrase in (*preset.phrases,*preset.end_phrases):
            tokens=_normalized(phrase)
            if not tokens:
                continue
            key=prefix+tokens
            patterns[key]=max(len(prefix),patterns.get(key,0))
    return tuple(_Pattern(tokens,prefix) for tokens,prefix in patterns.items())


def _near_match(actual,pattern):
    expected=pattern.tokens
    lead=pattern.prefix
    if actual[:lead]!=expected[:lead]:
        return False
    observed,target=actual[lead:],expected[lead:]
    if tuple(word for word in observed if word in _NEGATORS)!=tuple(
            word for word in target if word in _NEGATORS):
        return False
    if len(observed)==len(target):
        differences=[(a,b) for a,b in zip(observed,target) if a!=b]
        if len(differences)!=1 or (not lead and len(target)<2):
            return False
        left,right=differences[0]
        return min(len(left),len(right))>=4 and SequenceMatcher(None,left,right,autojunk=False).ratio()>=.72
    if len(target)<3 or abs(len(observed)-len(target))!=1:
        return False
    short,long=sorted((observed,target),key=len)
    point=next((index for index,(a,b) in enumerate(zip(short,long)) if a!=b),len(short))
    return short==long[:point]+long[point+1:]


def _close_before(sentence, index):
    if index==0:
        return True
    previous,current=sentence[index-1:index+1]
    return (current.start-previous.end>=.22 or
            bool(re.search(r'[:;.!?—–]\s*$',previous.text)))


def _close_after(sentence, index):
    if index==len(sentence):
        return True
    previous,current=sentence[index-1:index+1]
    return (current.start-previous.end>=.22 or
            bool(re.search(r'[,;:.!?—–]\s*$',previous.text)))


def _word_span(words):
    left=round(1000*words[0].start)
    right=round(1000*max(word.end for word in words))
    return Span(left,right) if right>left else None


def _dialogue(sentence, commands):
    cursor=0
    for left,right in (*commands,(len(sentence),len(sentence))):
        if left>cursor:
            segment=sentence[cursor:left]
            span=_word_span(segment)
            if span and all(word.probability>=.4 for word in segment):
                yield span
        cursor=right


def detect_spoken_commands(sentences, presets, check=lambda:None):
    """Return command cues, literal transcripts and non-command dialogue spans.

    Every span comes from ASR word boundaries. A word-level match inside
    dialogue requires the explicit prefix and marked boundaries. Corrections
    for likely ASR substitutions are always presented as uncertain.
    """
    patterns=_patterns(presets)
    by_first=defaultdict(list)
    by_size=defaultdict(list)
    for pattern in patterns:
        by_first[pattern.tokens[0]].append(pattern)
        by_size[len(pattern.tokens)].append(pattern)
    cues=[]
    spoken={}
    dialogue=[]
    for sentence in sentences:
        check()
        tokens=[]
        owners=[]
        starts={}
        for word_index,word in enumerate(sentence):
            pieces=_normalized(word.text)
            if pieces:
                starts[word_index]=len(tokens)
                tokens.extend(pieces)
                owners.extend([word_index]*len(pieces))
        actual=tuple(tokens)
        matches=[]
        for left,start in starts.items():
            if not _close_before(sentence,left):
                continue
            if left and _REPORTED.intersection(actual[:start]):
                continue
            for pattern in by_first[actual[start]]:
                end=start+len(pattern.tokens)
                if actual[start:end]!=pattern.tokens:
                    continue
                right=owners[end-1]+1
                if end<len(owners) and owners[end]==owners[end-1]:
                    continue
                whole=left==0 and right==len(sentence)
                if whole or pattern.prefix and _close_after(sentence,right):
                    matches.append((left,right,pattern,whole))
        nonoverlapping=[]
        for left,right,pattern,whole in sorted(matches,key=lambda row:(-len(row[2].tokens),row[0])):
            if not any(left<b and right>a for a,b,_,_ in nonoverlapping):
                nonoverlapping.append((left,right,pattern,whole))
        selected=[]
        for left,right,pattern,whole in sorted(nonoverlapping,key=lambda row:row[0]):
            selected.append((left,right,pattern,whole,False))
        if not selected and actual and not _REPORTED.intersection(actual):
            for size in range(max(1,len(actual)-1),len(actual)+2):
                for pattern in by_size[size]:
                    if _near_match(actual,pattern):
                        selected.append((0,len(sentence),pattern,True,True))
        if not selected:
            dialogue.extend(_dialogue(sentence,()))
            continue
        emitted=[]
        for left,right,pattern,whole,approximate in selected:
            phrase=sentence[left:right]
            span=_word_span(phrase)
            if span is None:
                continue
            uncertainty=(approximate or not whole or any(word.probability<.4 for word in phrase) or
                         any(a.end>b.start+.03 for a,b in zip(phrase,phrase[1:])))
            canonical=' '.join(pattern.tokens)
            cue_id=f'{span.start_ms}:{span.end_ms}'
            if approximate or cue_id in spoken:
                cue_id+=f':{canonical}'
            if cue_id in spoken:
                continue
            cue=Cue(cue_id,span,canonical,uncertainty,standalone=whole)
            cues.append(cue)
            spoken[cue_id]=' '.join(word.text for word in phrase)
            emitted.append((left,right))
        dialogue.extend(_dialogue(sentence,sorted(set(emitted))))
    return tuple(cues),spoken,tuple(dialogue)
