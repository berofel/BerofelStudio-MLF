"""Prepare timed PNG subtitles for the shared FFmpeg composition."""
from pathlib import Path
import re
import unicodedata


def _letter_boundaries(text):
    """Keep accents, variation selectors, modifiers, flags and ZWJ sequences attached."""
    end_points=[]
    regional_count=0
    for index,char in enumerate(text):
        code=ord(char)
        flag=0x1F1E6<=code<=0x1F1FF
        mark=(unicodedata.category(char).startswith('M') or
              0x1F3FB<=code<=0x1F3FF or 0xE0020<=code<=0xE007F)
        joined=(index and (mark or char=='\u200d' or text[index-1]=='\u200d'
                           or flag and regional_count%2))
        if joined and end_points:
            end_points[-1]=index+1
        else:
            end_points.append(index+1)
        regional_count=regional_count+1 if flag else 0
    return end_points


def caption_images(clip, directory, fps, render, *, source_speed=1.):
    """Use one image per visible state, with the complete layout held fixed."""
    folder=Path(directory)
    folder.mkdir(parents=True,exist_ok=True)
    text=(clip.text or clip.title or 'Título').strip()
    words=list(re.finditer(r'\S+',text))
    mode=clip.caption_reveal
    bounds=([match.end() for match in words] if mode=='word' else _letter_boundaries(text))
    frames=max(1,round(clip.duration*fps))
    if not bounds:
        bounds=[len(text)]
    duration=max(1/fps,clip.caption_reveal_seconds)
    states=[(duration*index/max(1,len(bounds)-1),end) for index,end in enumerate(bounds)]
    if mode=='word' and clip.caption_source_start is not None and len(clip.caption_words)==len(words):
        recognized=[str(word.get('text','')).strip() for word in clip.caption_words]
        if [match.group().casefold() for match in words]==[word.casefold() for word in recognized]:
            states=[(max(0.,(float(word['source_start'])-clip.caption_source_start)/source_speed),end)
                    for word,end in zip(clip.caption_words,bounds)]
    # State changes that land in the same frame collapse to the latest prefix.
    steps={0:0}
    for seconds,end in states:
        frame=round((seconds-clip.start)*fps)
        if frame<frames:
            steps[max(0,frame)]=end
    states=sorted(steps.items())
    listing=[]
    for index,(frame,end) in enumerate(states):
        name=f'title_{index}.png'
        following=states[index+1][0] if index+1<len(states) else frames
        render(str(folder/name),end)
        listing.extend((f"file '{name}'",f'option framerate {fps}',
                        f'duration {(following-frame)/fps:.9f}'))
    listing.extend((f"file 'title_{len(states)-1}.png'",f'option framerate {fps}'))
    manifest=folder/'reveal.ffconcat'
    manifest.write_text('ffconcat version 1.0\n'+'\n'.join(listing)+'\n',encoding='ascii')
    return manifest
