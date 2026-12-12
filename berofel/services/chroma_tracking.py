"""Track the bounds of a keyed screen and fit a separate clip behind it."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess

import numpy as np

from .chroma_key import chroma_backend
from .ffmpeg import ffprobe_path
from .preview_pipeline import prepare_commands


def screen_bounds(frame, area, color, tolerance):
    """Return bounds in frame pixels for a distinct, substantially filled region."""
    height,width=frame.shape[:2]
    left,top,right,bottom=(int(round(value*size)) for value,size in
                          zip(area,(width,height,width,height)))
    left,top=max(0,left),max(0,top)
    roi=frame[top:min(height,bottom),left:min(width,right),:3]
    if not roi.size:
        return None
    red,green,blue=bytes.fromhex(color[1:])
    delta=roi.astype(np.float32)-np.array([blue,green,red],dtype=np.float32)
    b,g,r=np.moveaxis(delta,-1,0)
    if chroma_backend(color)=='chromakey':
        u=.439*b-.291*g-.148*r
        v=.439*r-.368*g-.071*b
        distance=(u*u+v*v)/(2*255**2)
    else:
        distance=(r*r+g*g+b*b)/(3*255**2)
    mask=distance <= max(.018,tolerance)**2
    rows=mask.sum(axis=1)
    cols=mask.sum(axis=0)
    ys=np.flatnonzero(rows>=max(3,rows.max()*.3))
    xs=np.flatnonzero(cols>=max(3,cols.max()*.3))
    if xs.size<5 or ys.size<5:
        return None
    x0,x1=int(xs[0]),int(xs[-1])+1
    y0,y1=int(ys[0]),int(ys[-1])+1
    if mask[y0:y1,x0:x1].mean()<.56:
        return None
    return left+x0,top+y0,left+x1,top+y1


def _display_size(path):
    probe=ffprobe_path()
    if not probe:
        raise ValueError('O FFprobe é necessário para medir o tamanho do vídeo sobreposto.')
    result=subprocess.run([probe,'-v','error','-select_streams','v:0','-show_entries',
                           'stream=width,height:stream_side_data=rotation','-of','json',path],
                          capture_output=True,check=True,timeout=15,
                          creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    streams=json.loads(result.stdout).get('streams',[])
    if not streams or not streams[0].get('width') or not streams[0].get('height'):
        raise ValueError('O clipe sobreposto não tem dimensões de vídeo reconhecíveis.')
    stream=streams[0]
    width,height=stream['width'],stream['height']
    if any(abs(int(item.get('rotation',0)))%180==90 for item in stream.get('side_data_list',[])):
        width,height=height,width
    return width,height


def track_screen(project, base, overlay, area, start, stop, *, control=None, progress=None):
    """Analyze only the base video, in short windows, at twelve samples per second."""
    if stop-start<.4:
        raise ValueError('É necessário pelo menos 0,4 s com os dois vídeos na timeline.')
    source_w,source_h=_display_size(overlay.source)
    left,right,top,bottom=(max(0.,min(.45,value)) for value in
                           (overlay.crop_left,overlay.crop_right,overlay.crop_top,overlay.crop_bottom))
    w=source_w*(1-left-right)
    h=source_h*(1-top-bottom)
    fit=min(project.width/w,project.height/h)
    fitted_w,fitted_h=w*fit,h*fit
    project.clips=[replace(base,chroma_enabled=False,placed_transition={},fade_in=0.,fade_out=0.,
                           brightness=0.,contrast=1.,saturation=1.,
                           opacity=1.,keyframes={key:value for key,value in base.keyframes.items()
                                                if key!='opacity'})]
    keys={name:[] for name in ('pos_x','pos_y','scale')}
    at=start
    previous=None
    missing=0
    total=max(1,round((stop-start)*1000))
    with TemporaryDirectory(prefix='bfs-screen-') as folder:
        while at<stop-1e-5:
            if control:
                control.checkpoint()
            commands=prepare_commands(project,at,Path(folder),preview_width=320,
                                      fps=12,window=min(4.,stop-at))
            kwargs=dict(stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=45,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            result=control.run(commands.video,**kwargs) if control else subprocess.run(commands.video,**kwargs)
            size=commands.width*commands.height*4
            if result.returncode or not result.stdout or len(result.stdout)%size:
                raise ValueError('O FFmpeg não conseguiu analisar os quadros do Chroma Key.')
            frames=np.frombuffer(result.stdout,dtype=np.uint8).reshape(-1,commands.height,commands.width,4)
            for index,frame in enumerate(frames):
                t=at+index/commands.fps
                if t>=stop-1e-5:
                    break
                if control:
                    control.checkpoint()
                bounds=screen_bounds(frame,area,base.chroma_color,min(.22,base.chroma_similarity))
                if bounds and previous:
                    old_x,old_y,old_right,old_bottom=previous
                    x,y,right,bottom=bounds
                    if (abs(x+right-old_x-old_right)>2*(old_right-old_x) or
                            abs(y+bottom-old_y-old_bottom)>2*(old_bottom-old_y) or
                            not .5 <= (right-x)/(old_right-old_x) <= 2. or
                            not .5 <= (bottom-y)/(old_bottom-old_y) <= 2.):
                        bounds=None
                if bounds is None:
                    missing+=1
                    if previous is None or missing>=4:
                        raise ValueError('A área de Chroma Key ficou indefinida. Ajuste a cor ou a região e tente novamente.')
                    continue
                previous=bounds
                missing=0
                x,y,right,bottom=bounds
                scale_x=project.width/commands.width
                scale_y=project.height/commands.height
                values=((x+right-commands.width)*scale_x/2,(y+bottom-commands.height)*scale_y/2,
                        min(3.,max(.05,max((right-x)*scale_x/fitted_w,(bottom-y)*scale_y/fitted_h))))
                for field,value in zip(keys,values):
                    keys[field].append(dict(t=round(max(0.,t-overlay.timeline_start),6),
                                            value=round(value,6),easing='linear'))
            at+=commands.duration
            if progress:
                progress(min(total,round((at-start)*1000)),total)
    if len(keys['scale'])<2:
        raise ValueError('Quadros insuficientes para acompanhar o movimento da tela.')
    return keys
