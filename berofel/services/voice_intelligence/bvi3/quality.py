"""Deterministic review/retry selection. Missing evidence remains unknown."""
import math

def classify(audio_valid, alignment, *, expected_count, corroborated_ending=False, corroborated_repeat=False):
    if not audio_valid:return 'RETRY'
    if not alignment or not alignment.get('timestamps_valid') or expected_count<1:return 'REVIEW'
    d=alignment['deletions'];wer=alignment['wer']
    if alignment['coverage']<.5 and not corroborated_ending:return 'REVIEW'
    if expected_count>=4 and d>=2 and d/expected_count>=.25 and (alignment['coverage']>=.5 or corroborated_ending):return 'RETRY'
    if corroborated_repeat or corroborated_ending:return 'RETRY'
    if wer is None or wer>=.15 or alignment['coverage']<.8:return 'REVIEW'
    return 'PASS'

def accept_retry(old,new,*,audio_valid,identity_same,old_invalid=False):
    if not audio_valid or not identity_same or not new or not new.get('timestamps_valid'):return False
    if new['wer'] is None or new['coverage']<.8:return False
    if old_invalid:return new['wer']<=.15
    return bool(old and old.get('wer') is not None and new['wer']<old['wer'] and new['deletions']<=old['deletions'] and new['insertions']<=old['insertions'])

def within_budget(elapsed, estimated_next, baseline, *, ratio=.10):
    return all(math.isfinite(v) and v>=0 for v in (elapsed,estimated_next,baseline,ratio)) and ratio<=1 and elapsed+estimated_next<=baseline*ratio
