"""Benchmark FX using only generated media. Reports wall, CPU and RSS."""
from copy import deepcopy
import argparse
import json
import os
from pathlib import Path
import platform
import statistics
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from berofel.core.fx import new_effect
from berofel.core.project import Clip, Project
from berofel.services.export_multitrack import export_project, render_frame
from berofel.services.ffmpeg import run
from berofel.services.fx_cache import window_key, read_entry
from berofel.services.preview_pipeline import crop_project, prepare_commands, start_ffmpeg


def measured(call):
    import psutil
    process=psutil.Process()
    finished=Event()
    measurements=[]
    cpu_counters={}

    def sample():
        rss=0
        for child in [process,*process.children(recursive=True)]:
            try:
                rss+=child.memory_info().rss
                cpu=child.cpu_times()
                cpu_counters[child.pid]=max(cpu.user+cpu.system,cpu_counters.get(child.pid,0))
            except psutil.Error:
                pass
        measurements.append(rss/1024**2)

    def observe():
        while not finished.wait(.018):
            sample()

    cpu=process.cpu_times()
    baseline=cpu.user+cpu.system
    sample()
    start=perf_counter()
    thread=Thread(target=observe)
    thread.start()
    try:
        result=call()
    finally:
        wall=perf_counter()-start
        finished.set()
        thread.join()
        sample()
    cpu=max(0.,sum(cpu_counters.values())-baseline)
    numbers={'wall_s':round(wall,4),'peak_rss_mib':round(max(measurements),1),
             'mean_rss_mib':round(statistics.mean(measurements),1),
             'sampled_cpu_core_seconds':round(cpu,4),
             'sampled_mean_cpu_cores':round(cpu/max(.0001,wall),3)}
    return result,numbers


def preview(project,root,position,length):
    command=prepare_commands(project,position,root,preview_width=640,fps=24,window=length)
    capacity=command.width*command.height*4
    start=perf_counter()
    with start_ffmpeg(command.video) as worker:
        try:
            first=worker.stdout.read(capacity)
            while 0<len(first)<capacity:
                tail=worker.stdout.read(capacity-len(first))
                if not tail:
                    break
                first+=tail
            latency=perf_counter()-start
            size=len(first)
            while chunk:=worker.stdout.read(65536):
                size+=len(chunk)
            diagnostics=worker.stderr.read()
            if worker.wait() or size%capacity or not size:
                raise RuntimeError(diagnostics.decode(errors='replace'))
        finally:
            if worker.poll() is None:
                worker.kill()
    return {'window_s':command.duration,'frames':size//capacity,'decode_to_first_frame_s':round(latency,4)}


def with_effects(project):
    project=deepcopy(project)
    for clip in project.clips:
        clip.fx=[new_effect(clip,item) for item in (
            'berofel.video.soft_blur','berofel.color.warm','berofel.animation.full_zoom_in')]
    return project


def make_timeline(source,n,extent=None):
    project=Project(width=1280,height=720,fps=30)
    track=project.tracks[0].id
    width=(extent/n) if extent else .35
    for i in range(n):
        project.clips.append(Clip(str(source),0.,width,track_id=track,
                                  timeline_start=i*width,source_length=4800))
    return project


def compare(root,seconds):
    source=root/'sample.mp4'
    # No capture or personal data.
    run(['-v','error','-f','lavfi','-i',f'testsrc2=s=1280x720:r=30:d={seconds}',
         '-f','lavfi','-i',f'sine=f=660:d={seconds}','-c:v','libx264',
         '-preset','ultrafast','-threads','2','-c:a','aac',str(source)])
    report={}
    single=make_timeline(source,1,seconds)
    base=with_effects(single)
    for name,project in (('baseline',single),('three_effects',base)):
        start=perf_counter()
        built=prepare_commands(project,0.,root/f'build_{name}',window=seconds)
        build_time=perf_counter()-start
        data,metrics=measured(lambda:preview(project,root/f'preview_{name}',0.,seconds))
        metrics.update(data,frames_per_wall_second=round(data['frames']/metrics['wall_s'],2))
        _,export=measured(lambda:export_project(project,str(root/f'{name}.mp4')))
        report[name]={'graph_build_s':round(build_time,4),'preview':metrics,
                      'export':export,'graph_window_s':built.duration}
    scoped,span=crop_project(base,.77,.1)
    key=window_key(scoped,span,False)
    _,first=measured(lambda:render_frame(base,.77,str(root/'seek1.png')))
    _,second=measured(lambda:render_frame(base,.77,str(root/'seek2.png')))
    report['seek_cache']={'first':first,'next':second,'entry_present':bool(read_entry(key)),
                          'same_bytes':(root/'seek1.png').read_bytes()==(root/'seek2.png').read_bytes()}
    cuts={}
    for n in (100,300,500):
        order=with_effects(make_timeline(source,n))
        data,metrics=measured(lambda:preview(order,root/f'cuts_{n}',order.duration*.47,2))
        cuts[str(n)]={**metrics,**data}
    report['cuts']=cuts
    # Exercise long timelines and far source offsets using a compact 80-minute
    # low-frame-rate fixture, then render only a 0.4 s representative preview window.
    long_source=root/'long-source.mp4'
    run(['-v','error','-f','lavfi','-i','color=c=blue:s=64x36:r=3:d=4800',
         '-c:v','libx264','-preset','ultrafast','-threads','1',str(long_source)])
    long_windows={}
    for span in (1200.,3600.):
        project=with_effects(make_timeline(long_source,500,span))
        near_end=project.clips[-1]
        near_end.start=4790.
        near_end.end=4790.+span/500
        data,metrics=measured(lambda:preview(project,root/f'long{span:g}',span-.5,.4))
        long_windows[str(span)]={**metrics,**data,'source_offset_s':near_end.start}
    report['long_windows']=long_windows
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds',type=int,default=6,choices=range(2,31))
    parser.add_argument('--output',type=Path,required=True)
    options=parser.parse_args()
    import psutil
    from berofel.services.fx_gpu import capability
    with TemporaryDirectory(prefix='bfs_bench_fx_') as folder:
        results=compare(Path(folder),options.seconds)
    report={'system':platform.system(),'release':platform.release(),'machine':platform.machine(),
            'processor':platform.processor(),'logical_cpus':os.cpu_count(),
            'ram_mib':round(psutil.virtual_memory().total/1024**2),
            'ffmpeg':run(['-version']).stdout.splitlines()[0],
            'vulkan_filters':sorted(capability().filters),'sample_duration_s':options.seconds,
            'results':results}
    with options.output.open('x',encoding='utf-8') as stream:
        json.dump(report,stream,ensure_ascii=False,indent=2)
        stream.write('\n')
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
