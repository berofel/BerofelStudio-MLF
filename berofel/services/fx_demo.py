"""Real, silent preview of the selected preset on synthetic blocks."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw

from berofel.core.fx import new_effect
from berofel.core.project import Clip, Project
from berofel.core.transition_placement import place_transition
from .export_multitrack import _graph_and_inputs
from .ffmpeg import ffmpeg_path, filter_complex_file_args
from .fx_cache import cache_key, read_entry, write_entry


def demo_gif(preset,control=None):
    name=cache_key(('demo',preset.id,preset.version,2))+'.gif'
    cached=read_entry(name)
    if cached and cached.startswith(b'GIF'):
        return cached
    with TemporaryDirectory(prefix='bfs_fx_demo_') as folder:
        root=Path(folder)
        project=Project(width=240,height=136,fps=15)
        track=project.tracks[0].id
        for index,colors in enumerate((('#123952','#ef873e','#c9fcf3'),('#49274f','#8ccf61','#ffcaaf'))):
            if index and preset.category!='transition':
                break
            bitmap=Image.new('RGB',(project.width,project.height),colors[0])
            draw=ImageDraw.Draw(bitmap)
            for x in range(0,project.width,16):
                draw.line((x,0,x,project.height),fill=colors[2],width=1)
            draw.ellipse((20+100*index,18,105+100*index,112),fill=colors[1])
            draw.rectangle((114-92*index,50,211-92*index,94),fill=colors[2])
            path=root/f'{index}.png'
            bitmap.save(path)
            clip=Clip(str(path),0,1.,kind='image',track_id=track,timeline_start=float(index))
            project.clips.append(clip)
            if preset.category!='transition':
                clip.fx=[new_effect(clip,preset.id)]
        if preset.category=='transition':
            place_transition(project,track,1.,.60,preset.id)
        inputs,graph,_=_graph_and_inputs(project,root,include_audio=False)
        script=root/'graph.txt'
        script.write_text(graph,encoding='utf-8')
        command=[ffmpeg_path(),'-hide_banner','-nostdin','-v','error','-filter_complex_threads','1',
                 *inputs,*filter_complex_file_args(script),'-map','[vout]','-an','-loop','0','-f','gif','pipe:1']
        runner=control.run if control else subprocess.run
        result=runner(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=25,
                      creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode or not result.stdout.startswith(b'GIF'):
            raise RuntimeError(result.stderr.decode(errors='replace')[-1750:] or 'Prévia FX inválida.')
        if control:
            control.checkpoint()
        write_entry(name,result.stdout)
        return result.stdout
