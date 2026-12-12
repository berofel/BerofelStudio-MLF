"""Bounded, disposable FX previews. Source files are read only for signatures."""
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from threading import Lock
from uuid import uuid4

from berofel.core.fx import VERSION
from .ffmpeg import ffmpeg_path
from .timeline_visuals import default_cache_dir

_DEFAULT_LIMIT=64*1024*1024
_LOCK=Lock()
_ENTRY=re.compile(r'[0-9a-f]{64}\.(png|gif)')


def _signature(path):
    p=Path(path)
    try:
        stat=p.stat()
        return str(p.resolve()),stat.st_size,stat.st_mtime_ns
    except OSError:
        return str(p),-1,-1


def cache_key(payload):
    value=(VERSION,_signature(ffmpeg_path()),payload)
    data=json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False).encode('utf-8')
    return sha256(data).hexdigest()


def window_key(portion,span,checkerboard):
    from .fx_gpu import requested
    clips=portion.clips
    links=getattr(portion,'_chroma_links',{})
    window=getattr(portion,'_fx_window',None)
    extra=[]
    if window:
        root,start,_,_=window
        for _,left,cut,_ in portion._fx_transitions.values():
            if cut<=0:
                extra.extend(clip for clip in root.clips
                             if clip.timeline_start<=start and clip.timeline_end>=start+cut-2/root.fps)
    if not any(clip.fx for clip in clips) and not getattr(portion,'_fx_transitions',None):
        return None
    dependencies={clip.id:clip for clip in (*clips,*extra,*links.values())}
    source_paths={path for clip in dependencies.values()
                  for path in (clip.source,clip.chroma_fill_source,*(fx.get('lut_path') for fx in clip.fx)) if path}
    data={
        'canvas':(portion.width,portion.height,portion.fps,span,checkerboard),
        'vulkan':requested(),
        'tracks':[asdict(track) for track in portion.tracks],
        'clips':[clip.as_dict() for clip in clips],
        'sources':sorted(_signature(path) for path in source_paths),
        'transitions':{owner:(preset.id,left,cut,duration)
                       for owner,(preset,left,cut,duration) in getattr(portion,'_fx_transitions',{}).items()},
        'preroll':[clip.as_dict() for clip in extra],
        'links':{owner:clip.as_dict() for owner,clip in links.items() if owner in dependencies},
        'fade':{owner:(clip.as_dict(),offset)
                for owner,(clip,offset) in getattr(portion,'_fade_windows',{}).items()},
    }
    try:
        return cache_key(data)+'.png'
    except (ValueError,TypeError):
        return None


def read_entry(name,folder=None):
    if not name or not _ENTRY.fullmatch(name):
        return None
    file=Path(folder or default_cache_dir()/'fx')/name
    try:
        with _LOCK:
            if _redirected(file.parent) or file.is_symlink():
                return None
            data=file.read_bytes()
            os.utime(file,None)
            return data
    except OSError:
        return None


def write_entry(name,data,folder=None,limit=None):
    if not name or not _ENTRY.fullmatch(name):
        return
    if limit is None:
        try:
            limit=max(0,min(512,int(os.getenv('BFS_FX_CACHE_MB','64'))))*1024**2
        except ValueError:
            limit=_DEFAULT_LIMIT
    if not data or len(data)>limit:
        return
    root=Path(folder or default_cache_dir()/'fx')
    temporary=root/f'.{uuid4().hex}.tmp'
    try:
        with _LOCK:
            root.mkdir(parents=True,exist_ok=True)
            if _redirected(root):
                return
            temporary.write_bytes(data)
            os.replace(temporary,root/name)
            entries=[]
            for file in root.iterdir():
                if _ENTRY.fullmatch(file.name) and file.is_file() and not file.is_symlink():
                    stat=file.stat()
                    entries.append((stat.st_mtime_ns,stat.st_size,file))
            total=sum(size for _,size,_ in entries)
            for _,size,file in sorted(entries):
                if total<=limit:
                    break
                file.unlink(missing_ok=True)
                total-=size
    except OSError:
        # A full or read-only cache does not abort rendering.
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _redirected(folder):
    return folder.is_symlink() or getattr(folder,'is_junction',lambda:False)()
