from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

import numpy as np
from PIL import Image

from berofel.core.fx import REGISTRY, new_effect
from berofel.core.fx_time import speed_ramp
from berofel.core.project import Clip, Project
from berofel.core.transition_placement import _remove_placement, place_transition
from berofel.services.autofx import plan, relevance
from berofel.services.export_multitrack import _graph_and_inputs, export_audio_wav, export_project, render_frame
from berofel.services.ffmpeg import ffmpeg_path, filter_complex_file_args, run
from berofel.services.fx_cache import read_entry, window_key, write_entry
from berofel.services.fx_demo import demo_gif
from berofel.services.fx_lut import parse_cube
from berofel.services.fx_render import unavailable
from berofel.services.fx_sound import synthesize, write_sound
from berofel.services.preview_pipeline import crop_project, prepare_commands


def sample_project():
    project=Project(width=160,height=96,fps=24)
    clip=Clip('video.mp4',2,6,track_id=project.tracks[0].id,source_length=12)
    project.clips=[clip]
    return project,clip


class FxStateTests(unittest.TestCase):
    def test_curve_phase_survives_multiple_slices(self):
        from berofel.core.motion import interpolate, put_keyframe, slice_keyframes
        project,clip=sample_project()
        put_keyframe(clip,'scale',0,1.,'smoother')
        put_keyframe(clip,'scale',4,2.)
        first=slice_keyframes(clip.keyframes,.5,3.5)
        second=slice_keyframes(first,.8,2.9)
        for at in (0,.4,.7,1.4,2.1):
            expected=interpolate(clip.keyframes['scale'],at+1.3,1)
            self.assertAlmostEqual(interpolate(second['scale'],at,1),expected,places=5)

    def test_stack_split_save_and_edit_leave_original_intact(self):
        project,clip=sample_project()
        clip.fx=[new_effect(clip,'berofel.animation.full_zoom_in')]
        original=deepcopy(clip.fx)
        self.assertTrue(project.split(clip.id,1.4))
        first,last=project.clips
        self.assertEqual(last.fx,original)
        first.fx[0]['params']['intensity']=55
        self.assertEqual(last.fx,original)
        with TemporaryDirectory() as folder:
            filename=str(Path(folder)/'timeline.bfs')
            project.save(filename)
            reopen=Project.load(filename)
        self.assertEqual(reopen.clips[1].fx,original)
        window,_=crop_project(reopen,2)
        self.assertAlmostEqual(window.clips[0].start,4.)

    def test_native_transition_never_restores_discarded_frames_or_moves_subtitles(self):
        project,clip=sample_project()
        right=Clip(clip.source,8,10,track_id=clip.track_id,timeline_start=4,source_length=12)
        title=Clip('',0,1,kind='text',track_id=project.tracks[1].id,timeline_start=4,text='Legenda')
        project.clips.extend((right,title))
        saved=deepcopy(project)
        place_transition(project,clip.track_id,4,.5,'berofel.transition.coverleft')
        self.assertEqual(project.duration,6)
        self.assertEqual(title,saved.clips[-1])
        self.assertEqual((clip.start,clip.end,right.start,right.end),(2,6,8,10))
        _remove_placement(project,right)
        self.assertEqual(project,saved)

    def test_linked_ramp_is_contiguous_and_conflicts_before_any_mutation(self):
        project,clip=sample_project()
        clip.group_id='av'
        audio=Clip(clip.source,clip.start,clip.end,kind='audio',group_id='av',track_id=project.tracks[1].id)
        project.clips.append(audio)
        shadow=deepcopy(project)
        nearby=Clip('other.mp4',0,2,track_id=clip.track_id,timeline_start=4)
        project.clips.append(nearby)
        conflict=deepcopy(project)
        with self.assertRaisesRegex(ValueError,'sobreposição'):
            speed_ramp(project,clip.id,.25,.5,4)
        self.assertEqual(project,conflict)
        ids=speed_ramp(shadow,clip.id,1,2,5)
        self.assertEqual(len(ids),5)
        pieces=[shadow.clip(cid) for cid in ids]
        self.assertEqual(pieces[0].start,clip.start)
        self.assertEqual(pieces[-1].end,clip.end)
        for first,last in zip(pieces,pieces[1:]):
            self.assertAlmostEqual(first.end,last.start)
            self.assertAlmostEqual(first.timeline_end,last.timeline_start)
        for piece in pieces:
            self.assertEqual(len(shadow.linked_av_members(piece.id)),2)

    def test_reverse_windows_and_split_preserve_source_in_reverse_order(self):
        project,clip=sample_project()
        clip.reverse_time=True
        portion,_=crop_project(project,1,1)
        self.assertEqual((portion.clips[0].start,portion.clips[0].end),(4,5))
        project.split(clip.id,1)
        self.assertEqual([(c.start,c.end) for c in project.clips],[(5,6),(2,5)])

    def test_autofx_considers_only_saved_words_and_is_idempotent(self):
        project,clip=sample_project()
        self.assertEqual(plan(project,[clip.id],'shorts'),[])
        path=str(Path(clip.source).resolve())
        project.transcripts=[
            {'source':path,'source_start':2.2,'source_end':2.55,'text':'Agora?'},
            {'source':path,'source_start':3.3,'source_end':3.7,'text':'Pronto!'},
        ]
        class CachedOnly:
            def get_wave(self,path,tile,request):
                assert request is False
                return None
        suggestions=plan(project,[clip.id],'shorts',waveform=CachedOnly())
        self.assertEqual(len(suggestions),1)
        self.assertNotIn('acoustic',suggestions[0].signals)
        self.assertAlmostEqual(relevance({'context':.75,'acoustic':None}),.75)
        clip.fx.append(suggestions[0].record)
        self.assertEqual(plan(project,[clip.id],'shorts'),[])

    def test_sound_generation_is_deterministic_and_never_overwrites(self):
        for name in ('impact','whoosh','riser'):
            data=synthesize(name,.2,.7,175)
            self.assertEqual(len(data),9600)
            self.assertEqual(data[-1],0)
            np.testing.assert_array_equal(data,synthesize(name,.2,.7,175))
        with TemporaryDirectory() as folder:
            path=Path(folder)/'Óriginal.wav'
            write_sound(path,'impact',.25,.9,90)
            contents=path.read_bytes()
            with self.assertRaises(FileExistsError):
                write_sound(path,'riser',.2,1,50)
            with wave.open(str(path)) as stream:
                self.assertEqual(stream.getframerate(),48000)
            self.assertEqual(path.read_bytes(),contents)

    def test_auto_fx_zoom_is_neutral_before_and_after_its_trigger(self):
        from berofel.services.fx_render import motion
        _,clip=sample_project()
        record=new_effect(clip,'berofel.animation.hit')
        record.update(anchor=3.,end=4.,trigger='autofx')
        for time in (.0,3.):
            expr=motion(clip,[(REGISTRY[record['preset']],record,{'intensity':100,'duration':.5})],
                        'scale',str(time))
            self.assertIn('pow(sin(PI*',expr)
            self.assertNotIn('1-(pow(sin(PI*',expr)

    def test_cache_eviction_and_scope(self):
        with TemporaryDirectory() as folder:
            folder=Path(folder)
            outside=folder/'pessoal.png'
            outside.write_bytes(b'never remove')
            first='a'*64+'.png'
            second='b'*64+'.png'
            write_entry(first,b'aaa',folder,4)
            os.utime(folder/first,(1,1))
            write_entry(second,b'bbb',folder,4)
            self.assertIsNone(read_entry(first,folder))
            self.assertEqual(read_entry(second,folder),b'bbb')
            self.assertTrue(outside.is_file())
            project,clip=sample_project()
            clip.fx=[new_effect(clip,'berofel.video.soft_blur')]
            one,span=crop_project(project,0,1)
            key=window_key(one,span,False)
            clip.fx[0]['params']['intensity']=51
            two,span=crop_project(project,0,1)
            self.assertNotEqual(key,window_key(two,span,False))


class FxMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            if run(['-version'],check=False).returncode:
                raise OSError()
        except (OSError,RuntimeError):
            raise unittest.SkipTest('FFmpeg ausente')
        cls.temp=TemporaryDirectory(prefix='bfs_fx_test_')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root=Path(cls.temp.name)
        for index, color in enumerate(('red','blue')):
            Image.new('RGB',(160,96),color).save(cls.root/f'frame{index}.png')
        run(['-f','lavfi','-i','testsrc2=s=160x96:r=24:d=2',
             '-f','lavfi','-i','sine=f=720:d=2','-c:v','libx264','-c:a','aac',
             str(cls.root/'tone.mp4')])
        cls.original_hash=sha256((cls.root/'tone.mp4').read_bytes()).hexdigest()

    def create(self,fps=24,size=(160,96)):
        project=Project(width=size[0],height=size[1],fps=fps)
        track=project.tracks[0].id
        project.clips=[Clip(str(self.root/f'frame{index}.png'),0,1,kind='image',
                            track_id=track,timeline_start=float(index)) for index in range(2)]
        return project

    def test_every_supported_catalog_entry_renders(self):
        project=self.create()
        track=project.tracks[0].id
        media=str(self.root/'tone.mp4')
        validated=set()
        for preset in REGISTRY.values():
            if unavailable(preset) or preset.operation=='lut':
                continue
            with self.subTest(preset=preset.id):
                project.clips=[Clip(media,0,.65,track_id=track)]
                if preset.category=='transition':
                    project.clips.append(Clip(media,.65,1.3,track_id=track,timeline_start=.65))
                    place_transition(project,track,.65,.36,preset.id)
                else:
                    clip=project.clips[0]
                    clip.fx=[new_effect(clip,preset.id)]
                inputs,graph,_=_graph_and_inputs(project,self.root)
                graph_file=self.root/'catalog.txt'
                graph_file.write_text(graph,encoding='utf-8')
                result=run(['-v','error','-filter_complex_threads','1',*inputs,
                            *filter_complex_file_args(graph_file),'-map','[vout]','-map','[aout]',
                            '-f','null','-'],check=False)
                self.assertEqual(result.returncode,0,result.stderr)
                validated.add(preset.category)
        self.assertTrue({'video','color','animation','audio'}.issubset(validated))
        self.assertEqual(sha256((self.root/'tone.mp4').read_bytes()).hexdigest(),self.original_hash)

    def test_native_transition_midpoint_and_preview_window_match_export(self):
        if unavailable(REGISTRY['berofel.transition.fade']):
            self.skipTest('xfade fade ausente')
        for fps,size in ((24,(160,96)),(25,(180,320)),(30,(320,180)),(60,(320,180))):
            with self.subTest(fps=fps):
                project=self.create(fps,size)
                place_transition(project,project.tracks[0].id,1,.48,'berofel.transition.fade')
                cut=1+round(.24*fps)/fps
                frame=self.root/f'frame-composed-{fps}.png'
                render_frame(project,cut,str(frame))
                rgb=np.asarray(Image.open(frame).convert('RGB'))[size[1]//2,size[0]//2]
                self.assertTrue(70<rgb[0]<185 and 70<rgb[2]<185,rgb)
                final=self.root/f'fx{fps}.mp4'
                export_project(project,str(final))
                outframe=self.root/f'fxexport{fps}.png'
                run(['-ss',str(cut),'-i',str(final),'-frames:v','1','-update','1',str(outframe)])
                srgb=np.asarray(Image.open(outframe).convert('RGB'))[size[1]//2,size[0]//2]
                self.assertLess(np.abs(rgb.astype(int)-srgb.astype(int)).max(),25,(rgb,srgb))
                command=prepare_commands(project,cut,self.root/f'cmd{fps}',preview_width=size[0],fps=fps,window=.6)
                proc=subprocess.run(command.video,capture_output=True,check=True,timeout=30,
                                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                buffer=np.frombuffer(proc.stdout[:command.width*command.height*4],np.uint8)
                brgb=buffer.reshape(command.height,command.width,4)[command.height//2,command.width//2,:3][::-1]
                self.assertLess(np.abs(rgb.astype(int)-brgb.astype(int)).max(),25,(rgb,brgb))

    def test_alpha_mask_reveals_underlying_track_and_stacks_with_grade(self):
        project=self.create()
        upper,lower=project.clips
        lower.track_id=project.tracks[1].id
        lower.timeline_start=0
        upper.fx=[new_effect(upper,'berofel.video.circle_mask'),new_effect(upper,'berofel.color.warm')]
        output=self.root/'alpha.png'
        render_frame(project,.42,str(output))
        image=np.asarray(Image.open(output).convert('RGB'))
        self.assertGreater(image[48,80,0],130)
        self.assertGreater(image[2,2,2],130)

    def test_cube_data_and_non_destructive_freeze_reverse(self):
        lut=self.root/'Matriz á.cube'
        lut.write_text('LUT_3D_SIZE 2\n'+'\n'.join(f'{b} {g} {r}' for b in (0,1)
                                                 for g in (0,1) for r in (0,1)))
        self.assertTrue(parse_cube(lut).startswith('LUT_3D_SIZE 2'))
        project=self.create()
        clip=project.clips[0]
        clip.fx=[{**new_effect(clip,'berofel.color.lut3d'),'lut_path':str(lut)}]
        render_frame(project,.42,str(self.root/'lut-out.png'))
        pixel=np.asarray(Image.open(self.root/'lut-out.png').convert('RGB'))[48,80]
        self.assertGreater(pixel[2],190)
        project.clips=[Clip(str(self.root/'tone.mp4'),0,2,track_id=clip.track_id,freeze_at=.5)]
        paths=[self.root/f'frozen{i}.png' for i in range(2)]
        for when,path in zip((.2,1.6),paths):
            render_frame(project,when,str(path))
        np.testing.assert_array_equal(np.asarray(Image.open(paths[0])),np.asarray(Image.open(paths[1])))
        reversed_clip=project.clips[0]
        reversed_clip.freeze_at=None
        reversed_clip.reverse_time=True
        export_project(project,str(self.root/'reversed.mp4'))
        self.assertGreater((self.root/'reversed.mp4').stat().st_size,1000)

    def test_cancelled_render_does_not_publish(self):
        output=self.root/'cancelled.png'
        class Control:
            def checkpoint(self):
                raise InterruptedError('Cancelado')
        with self.assertRaises(InterruptedError):
            render_frame(self.create(),0,str(output),control=Control())
        self.assertFalse(output.exists())

    def test_silent_library_demo_produces_an_animated_gif(self):
        if unavailable(REGISTRY['berofel.transition.pixelize']):
            self.skipTest('xfade pixelize ausente')
        from io import BytesIO
        preview=Image.open(BytesIO(demo_gif(REGISTRY['berofel.transition.pixelize'])))
        self.assertTrue(preview.is_animated)

    def test_gpu_flip_matches_cpu_on_a_rendered_timeline(self):
        from berofel.services import fx_gpu
        if not {'hflip','vflip'}.issubset(fx_gpu.capability().filters):
            self.skipTest('Vulkan não confirmou as duas inversões nesta máquina')
        project=self.create()
        clip=project.clips[0]
        clip.source=str(self.root/'tone.mp4')
        clip.kind='video'
        clip.fx=[new_effect(clip,f'berofel.video.{name}') for name in ('mirror','flip')]
        results=[]
        with patch.object(fx_gpu,'_preferred',None):
            for backend in (False,True):
                fx_gpu.prefer(backend)
                inputs,graph,_=_graph_and_inputs(project,self.root,include_audio=False)
                self.assertEqual('hwupload' in graph,backend)
                process=subprocess.run([ffmpeg_path(),'-hide_banner','-loglevel','error',
                    '-filter_complex_threads','1',*inputs,'-filter_complex',graph,
                    '-map','[vout]','-frames:v','3','-f','rawvideo','pipe:1'],
                    stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True,timeout=20,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                results.append(np.frombuffer(process.stdout,np.uint8))
        difference=np.abs(results[0].astype(np.int16)-results[1].astype(np.int16))
        self.assertLessEqual(difference.max(),3)

    def test_vfr_no_audio_on_uhd_project_uses_valid_output_frames(self):
        source=self.root/'vfr.mp4'
        run(['-f','lavfi','-i','testsrc2=s=256x144:r=30:d=1',
             '-vf',"select='not(mod(n,2))+not(mod(n,5))'",'-fps_mode','vfr','-an',
             '-c:v','libx264',str(source)])
        project=Project(width=3840,height=2160,fps=24)
        clip=Clip(str(source),0,.30,track_id=project.tracks[0].id)
        clip.fx=[new_effect(clip,'berofel.color.cold')]
        project.clips=[clip]
        output=self.root/'sample-uhd.mp4'
        export_project(project,str(output))
        frame=self.root/'frame-uhd.png'
        run(['-i',str(output),'-frames:v','1','-update','1',str(frame)])
        with Image.open(frame) as image:
            self.assertEqual(image.size,(3840,2160))

    def test_long_reverse_wav_preserves_order_across_export_windows(self):
        source=self.root/'reverse-audio.wav'
        rate=48000
        with wave.open(str(source),'wb') as stream:
            stream.setparams((1,2,rate,0,'NONE','not compressed'))
            data=np.repeat(np.array([1000,2000,3000,4000,5000,6000],dtype='<i2'),rate)
            stream.writeframes(data.tobytes())
        project=Project(width=160,height=96,fps=24)
        project.clips=[Clip(str(source),0,6,kind='audio',reverse_time=True,track_id=project.tracks[0].id)]
        destination=self.root/'reverse-segments.wav'
        export_audio_wav(project,str(destination),pcm='pcm_s16le')
        with wave.open(str(destination)) as stream:
            self.assertEqual(stream.getnframes(),6*rate)
            frames=np.frombuffer(stream.readframes(6*rate),dtype='<i2').reshape(-1,2)
        measured=[np.mean(np.abs(frames[int((index+.1)*rate):int((index+.8)*rate)])) for index in range(6)]
        self.assertEqual(measured,sorted(measured,reverse=True))


class FxUiTests(unittest.TestCase):
    def test_apply_edit_duplicate_batch_enum_and_undo_in_main_window(self):
        try:
            from PySide6.QtWidgets import QApplication
            from berofel.ui.window import MainWindow
        except ImportError:
            self.skipTest('PySide6 indisponível')
        app=QApplication.instance() or QApplication([])
        window=MainWindow()
        try:
            project,clip=sample_project()
            second=Clip(clip.source,6,8,track_id=clip.track_id,timeline_start=4)
            project.clips.append(second)
            window.project=project
            window.refresh([clip.id,second.id])
            window._frame_debounce.stop()
            window.open_fx()
            self.assertIs(window.library.stack.currentWidget(),window.library.fx)
            window.apply_fx('berofel.animation.enter_left')
            self.assertEqual([len(c.fx) for c in window.project.clips],[1,1])
            self.assertIs(window.side_tabs.currentWidget(),window.fx_stack)
            self.assertFalse(window.live.active)
            window.refresh([clip.id])
            window.edit_fx_stack('duplicate',0)
            window.edit_fx_stack('toggle',1)
            self.assertFalse(window.project.clip(clip.id).fx[1]['enabled'])
            window.undo()
            self.assertTrue(window.project.clip(clip.id).fx[1]['enabled'])
            window.redo()
            self.assertFalse(window.project.clip(clip.id).fx[1]['enabled'])
        finally:
            window._frame_debounce.stop()
            window._recovery_debounce.stop()
            with patch.object(window,'_flush_project_recovery',return_value=True):
                window.close()
            app.processEvents()
