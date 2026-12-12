"""Cached read-only neighbours for a coherent BCE source and timeline clock."""
from dataclasses import replace
from collections import defaultdict


def continuous_context(selected, all_clips, words_for_clip):
    by_source=defaultdict(list)
    for item in all_clips:
        if item.kind in ('audio','video') and item.speed>0:
            by_source[(item.source,item.track_id)].append(item)
    chain_by_id={}
    for rows in by_source.values():
        chain=[]
        for item in sorted(rows,key=lambda clip:(clip.timeline_start,clip.id)):
            previous=chain[-1] if chain else None
            if previous and (abs(previous.end-item.start)>.003 or
                             abs(previous.timeline_end-item.timeline_start)>.003 or
                             abs(previous.speed-item.speed)>.0001):
                for member in chain:chain_by_id[member.id]=chain
                chain=[]
            chain.append(item)
        for member in chain:chain_by_id[member.id]=chain
    cached={}
    result={}
    for current in selected:
        context=[]
        for neighbour in chain_by_id.get(current.id,()):
            if neighbour.id!=current.id:
                siblings=(neighbour,)
            else:
                siblings=tuple(item for item in (
                    replace(neighbour,end=current.start) if current.start>neighbour.start+.003 else None,
                    replace(neighbour,start=current.end,timeline_start=current.timeline_end)
                    if current.end<neighbour.end-.003 else None) if item is not None)
            for sibling in siblings:
                key=(sibling.id,sibling.start,sibling.end)
                if key not in cached:
                    cached[key]=words_for_clip(sibling)
                if cached[key]:
                    context.append((sibling,cached[key]))
        result[current.id]=tuple(context)
    return result
