"""Optional Vulkan flip kernels with a bit-exact capability probe."""
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
import os
import subprocess

from .ffmpeg import ffmpeg_path, supports_filter

INIT_ARGS=('-init_hw_device','vulkan=bfsfx','-filter_hw_device','bfsfx')
FLIPS={'hflip':'hflip_vulkan','vflip':'vflip_vulkan'}
_preferred=None
_cpu_only=ContextVar('fx_cpu_only',default=False)


@dataclass(frozen=True)
class Capability:
    filters: frozenset[str]
    reason: str


def prefer(enabled):
    global _preferred
    _preferred=bool(enabled)


def requested():
    if _cpu_only.get():
        return False
    return _preferred if _preferred is not None else os.getenv('BFS_FX_BACKEND','').lower()=='vulkan'


def recoverable(error):
    return requested() and any(name in str(error).casefold()
                               for name in ('vulkan','vk_error','hwupload','hwdownload'))


@contextmanager
def cpu_fallback():
    token=_cpu_only.set(True)
    try:
        yield
    finally:
        _cpu_only.reset(token)


def capability():
    binary=ffmpeg_path()
    stat=Path(binary).stat()
    return _probe(binary,stat.st_size,stat.st_mtime_ns)


def active_filters():
    return capability().filters if requested() else frozenset()


@lru_cache(maxsize=4)
def _probe(binary,size,mtime):
    expected={key for key,value in FLIPS.items() if supports_filter(value,binary)}
    if not expected or not all(supports_filter(name,binary) for name in ('hwupload','hwdownload')):
        return Capability(frozenset(),'Filtros Vulkan ausentes no FFmpeg.')
    valid=set()
    for flip in sorted(expected):
        try:
            cpu=_frames(binary,flip)
            gpu=_frames(binary,'format=rgba,hwupload,'+FLIPS[flip]+',hwdownload,format=rgba',gpu=True)
            if cpu and cpu==gpu:
                valid.add(flip)
        except (OSError,subprocess.TimeoutExpired):
            continue
    return Capability(frozenset(valid),
                      'Vulkan confirmou quadros RGBA idênticos à CPU.' if valid else
                      'A GPU não passou a sonda de equivalência. Os efeitos usam CPU.')


def _frames(binary,filters,*,gpu=False):
    args=[binary,'-hide_banner','-nostdin','-v','error',
          *(INIT_ARGS if gpu else ()),
          '-f','lavfi','-i','testsrc=s=64x48:r=12:d=0.25,format=rgba',
          '-filter_threads','1','-vf',filters,
          '-frames:v','3','-f','rawvideo','-pix_fmt','rgba','-threads:v','1','pipe:1']
    proc=subprocess.run(args,capture_output=True,timeout=8,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    return proc.stdout if proc.returncode==0 and len(proc.stdout)==64*48*4*3 else b''
