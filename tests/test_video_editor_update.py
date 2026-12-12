import tempfile
import time
import json
import unittest
from pathlib import Path

from berofel.core.project import Clip, Project
from berofel.services.chroma_key import chroma_filter, available_chroma_filters
from berofel.services.silence_policy import (EditKind, SilenceSettings,
    resolve_silence_action, apply_policy_to_finding)


class SilencePolicyTests(unittest.TestCase):
    def test_four_remove_and_timelapse_combinations(self):
        gap={'is_eligible_silence':True,'has_audible_activity':True}
        self.assertEqual(resolve_silence_action(gap,SilenceSettings()).kind,EditKind.KEEP)
        self.assertEqual(resolve_silence_action(gap,SilenceSettings(False,True)).kind,EditKind.KEEP)
        self.assertEqual(resolve_silence_action(gap,SilenceSettings(True,False)).kind,EditKind.CUT)
        result=resolve_silence_action(gap,SilenceSettings(True,True))
        self.assertEqual((result.kind,result.speed),(EditKind.SPEED_CHANGE,2.0))

    def test_non_eligible_or_protected_interval_is_kept(self):
        self.assertEqual(resolve_silence_action({'eligible':False},SilenceSettings(True,True)).kind,EditKind.KEEP)
        self.assertEqual(resolve_silence_action({'eligible':True,'protected':True},SilenceSettings(True,True)).kind,EditKind.KEEP)

    def test_time_lapse_off_converts_old_speedup_to_cut_and_off_setting_keeps(self):
        f={'type':'speedup','a':1,'b':4}
        self.assertEqual(apply_policy_to_finding(f,SilenceSettings(True,False))['type'],'silencio')
        self.assertIsNone(apply_policy_to_finding(f,SilenceSettings(False,True)))
        self.assertEqual(apply_policy_to_finding(f,SilenceSettings(True,True))['type'],'speedup')


class TimelineUpdateTests(unittest.TestCase):
    def project_with_gaps(self,count):
        project=Project();track=project.tracks[-1]
        clips=[]
        for index in range(count):
            start=float(index*3)
            clip=Clip('source.mp4',0,1,track_id=track.id,timeline_start=start,
                      source_length=2,kind='video')
            project.clips.append(clip);clips.append(clip)
        return project,clips

    def test_close_gaps_2_10_100_300_1000_and_preserve_first_duration(self):
        for count in (2,10,100,300,1000):
            with self.subTest(count=count):
                project,clips=self.project_with_gaps(count)
                before=clips[0].timeline_start
                started=time.perf_counter()
                report=project.close_gaps({c.id for c in clips})
                elapsed=time.perf_counter()-started
                self.assertEqual(report['moved'],count-1)
                self.assertEqual(clips[0].timeline_start,before)
                self.assertEqual(clips[-1].timeline_start,count-1)
                self.assertTrue(all(abs(c.duration-1)<1e-8 for c in clips))
                if count==300:self.assertLess(elapsed,.5)

    def test_multitrack_close_gaps_keeps_linked_members_aligned(self):
        p=Project();v=p.tracks[0];a=p.tracks[1];group='linked'
        clips=[]
        for start in (0.,5.):
            for track,kind in ((v,'video'),(a,'audio')):
                c=Clip('source.mp4',0,2,track_id=track.id,timeline_start=start,
                       kind=kind,group_id=group)
                p.clips.append(c);clips.append(c)
        result=p.close_gaps({clips[0].id,clips[2].id})
        self.assertEqual(result['blocked'],0)
        self.assertEqual({c.timeline_start for c in p.clips},{0.,2.})

    def test_locked_or_colliding_obstacle_blocks_gap_plan_atomically(self):
        p,clips=self.project_with_gaps(2);track=p.track(clips[0].track_id)
        obstacle=Clip('other.mp4',0,1,track_id=track.id,timeline_start=1.5,
                      source_length=1)
        p.clips.append(obstacle)
        before=[c.timeline_start for c in p.clips]
        result=p.close_gaps({c.id for c in clips})
        self.assertEqual(result['blocked'],1)
        self.assertEqual([c.timeline_start for c in p.clips],before)

    def test_layer_gaps_ignore_independent_music_and_shift_anchored_captions_once(self):
        project=Project()
        video,audio,text=project.tracks[:3]
        first=project.add_clip(Clip('a.mp4',0,2,track_id=video.id))
        second=project.add_clip(Clip('a.mp4',4,6,track_id=video.id,timeline_start=5))
        music=project.add_clip(Clip('music.wav',0,10,kind='audio',track_id=audio.id,timeline_start=1))
        caption=project.add_clip(Clip('',0,1,kind='text',track_id=text.id,timeline_start=5.4,
                                      caption_anchor_clip_id=second.id,generated_by='auto_caption'))
        text.locked=True
        self.assertTrue(project.close_gaps({first.id,second.id},primary_track_id=video.id)['blocked'])
        self.assertEqual(second.timeline_start,5)
        text.locked=False
        result=project.close_gaps({first.id,second.id},primary_track_id=video.id)
        self.assertEqual((result['seconds'],result['moved'],result['blocked']),(3.,2,0))
        self.assertEqual((first.timeline_start,second.timeline_start,caption.timeline_start,music.timeline_start),
                         (0.,2.,2.4,1.))

    def test_collective_volume_preserves_keyframes_and_skips_incompatible_clips(self):
        p=Project();lane=p.tracks[0]
        a=Clip('a.mp4',0,2,track_id=lane.id,kind='video',volume=.4,
               keyframes={'volume':[{'t':.5,'value':.7}]})
        b=Clip('b.wav',0,2,track_id=lane.id,kind='audio',volume=.8)
        text=Clip('',0,2,track_id=lane.id,kind='text')
        p.clips.extend((a,b,text))
        changed=p.set_volume_many({a.id,b.id,text.id},.8)
        self.assertEqual(set(changed),{a.id})
        self.assertEqual(a.keyframes['volume'],[{'t':.5,'value':.7}])
        self.assertEqual(b.volume,.8)

    def test_collective_speed_is_absolute_and_serializable(self):
        p=Project();lane=p.tracks[0]
        a=Clip('a.mp4',0,20,track_id=lane.id,kind='video',speed=4,
               keyframes={'opacity':[{'t':4.,'value':.5}]})
        p.clips.append(a);p.timelapse_enabled=True
        self.assertEqual(p.set_speed_many({a.id},2),[a.id])
        self.assertEqual(a.speed,2)
        self.assertEqual(a.duration,10)
        self.assertEqual(a.keyframes['opacity'][0]['t'],8)
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'project.bfs'
            p.save(path);loaded=Project.load(path)
            self.assertEqual(loaded.clips[0].speed,2)
            self.assertFalse(loaded.clips[0].chroma_enabled)
            self.assertTrue(loaded.timelapse_enabled)

    def test_speed_reflow_preserves_preexisting_gap_and_moves_downstream_coherently(self):
        p=Project();track=p.tracks[0]
        first=Clip('first.mp4',0,10,track_id=track.id,timeline_start=0,kind='video')
        second=Clip('second.mp4',0,5,track_id=track.id,timeline_start=15,kind='video')
        p.clips.extend((first,second))
        p.set_speed_many({first.id},2,reflow=True)
        self.assertEqual(first.duration,5)
        self.assertEqual(second.timeline_start,10)
        self.assertEqual(second.timeline_start-first.timeline_end,5)

    def test_speed_reflow_that_hits_locked_track_is_rejected_before_mutation(self):
        p=Project();track=p.tracks[0]
        first=Clip('first.mp4',0,10,track_id=track.id,timeline_start=0,kind='video')
        second=Clip('second.mp4',0,5,track_id=track.id,timeline_start=15,kind='video')
        p.clips.extend((first,second));track.locked=True
        before=[(c.speed,c.timeline_start) for c in p.clips]
        with self.assertRaises(ValueError):p.set_speed_many({first.id},2,reflow=True)
        self.assertEqual([(c.speed,c.timeline_start) for c in p.clips],before)

    def test_deleting_group_member_removes_stale_singleton_group(self):
        p=Project();lane=p.tracks[0]
        a=Clip('a.mp4',0,1,track_id=lane.id,group_id='g')
        b=Clip('b.mp4',0,1,track_id=lane.id,group_id='g')
        p.clips.extend((a,b));p.drop_ids({b.id})
        self.assertEqual(a.group_id,'')

    def test_old_project_without_timelapse_field_defaults_to_false(self):
        p=Project();lane=p.tracks[0]
        p.clips.append(Clip('legacy.mp4',0,1,track_id=lane.id))
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'legacy.bfs';p.save(path)
            data=json.loads(path.read_text(encoding='utf-8'));data.pop('timelapse_enabled',None)
            path.write_text(json.dumps(data),encoding='utf-8')
            self.assertFalse(Project.load(path).timelapse_enabled)


class ChromaKeyTests(unittest.TestCase):
    def test_regional_contours_keep_same_color_subject_in_preview_and_export(self):
        import subprocess
        from PIL import Image, ImageDraw
        from berofel.services.chroma_key import supports_contour
        from berofel.services.export_multitrack import export_project, render_frame
        from berofel.services.ffmpeg import ffmpeg_path, supports_filter
        from berofel.services.preview_pipeline import prepare_commands
        if not supports_contour(supports_filter):
            self.skipTest('FFmpeg sem os filtros de contorno.')
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source,lower,output=[root/name for name in ('assunto.mp4','fundo.png','resultado.mp4')]
            blue,orange=(15,45,220),(215,65,20)
            for i in range(20):
                image=Image.new('RGB',(192,112),blue)
                x=58 if i<10 else 112
                ImageDraw.Draw(image).ellipse((x-18,32,x+18,79),outline=(20,78,251),width=3)
                image.save(root/f'orig-{i:02d}.png')
            Image.new('RGB',(192,112),orange).save(lower)
            flags=getattr(subprocess,'CREATE_NO_WINDOW',0)

            def ffmpeg(*args):
                subprocess.run([ffmpeg_path(),'-v','error','-y',*args],check=True,
                               capture_output=True,timeout=20,creationflags=flags)

            ffmpeg('-framerate','25','-i',str(root/'orig-%02d.png'),'-c:v','libx264',
                   '-crf','14','-pix_fmt','yuv420p',str(source))
            project=Project(width=192,height=112,fps=25)
            host=project.add_clip(Clip(str(source),0,.8,track_id=project.tracks[0].id,
                                       chroma_enabled=True,chroma_color='#0F2DDC',
                                       chroma_region=[.13,.18,.80,.84],chroma_region_method='color'))
            project.add_clip(Clip(str(lower),0,.8,kind='image',track_id=project.tracks[1].id))
            preview=root/'preview.png'

            def matches(frame, position, color):
                pixel=frame.getpixel(position)[:3]
                self.assertTrue(all(abs(a-b)<20 for a,b in zip(pixel,color)),(position,pixel,color))

            render_frame(project,.20,str(preview))
            with Image.open(preview) as pixels:
                matches(pixels,(58,54),orange)
                matches(pixels,(14,54),blue)
            host.chroma_region_method='color_edges'
            project.save(root/'regiao.bfsproj')
            project=Project.load(root/'regiao.bfsproj')
            self.assertEqual(project.clip(host.id).chroma_region,[.13,.18,.80,.84])
            export_project(project,str(output))

            for t,subject,clear in ((.20,58,112),(.56,112,58)):
                encoded=root/'encoded.png'
                ffmpeg('-ss',str(t),'-i',str(output),'-frames:v','1',str(encoded))
                render_frame(project,t,str(preview))
                for path in (encoded,preview):
                    with Image.open(path) as frame:
                        matches(frame,(subject,54),blue)
                        matches(frame,(clear,54),orange)
                        matches(frame,(14,54),blue)
                        matches(frame,(174,54),blue)
            live=prepare_commands(project,.56,root/'live',preview_width=192,fps=25,window=.12)
            raw=subprocess.run(live.video,check=True,capture_output=True,timeout=20,
                               creationflags=flags).stdout
            with Image.frombytes('RGBA',(live.width,live.height),raw[:live.width*live.height*4],
                                 'raw','BGRA') as frame:
                matches(frame,(112,54),blue)
                matches(frame,(58,54),orange)
            project.clip(host.id).chroma_region_method='edges'
            project.clip(host.id).chroma_color='#00FF00'
            render_frame(project,.56,str(preview))
            with Image.open(preview) as frame:
                matches(frame,(112,54),blue)
                matches(frame,(58,54),orange)

    def test_green_and_blue_shadows_reveal_background_in_preview_and_export(self):
        import subprocess
        from PIL import Image, ImageDraw
        from berofel.services.export_multitrack import export_project, render_frame
        from berofel.services.ffmpeg import ffmpeg_path, supports_filter
        from berofel.services.preview_pipeline import prepare_commands
        if not supports_filter('lut2'):
            self.skipTest('FFmpeg não tem lut2 para a compensação de sombras.')
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            lower,still,movie,preview,output,encoded=[
                root/name for name in ('fundo.png','cores.png','camera.mp4','previa.png','final.mp4','quadro.png')]
            background=(230,42,129)
            Image.new('RGB',(240,64),background).save(lower)
            flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
            subject=((118,119,112),(225,182,140))
            for sample,swatches in (
                    ('#00FF00',((0,255,0),(15,190,15),(20,135,25),(8,65,10))),
                    ('#0000FF',((0,0,255),(17,17,190),(19,24,126),(8,12,75)))):
                with self.subTest(sample=sample):
                    frame=Image.new('RGB',(240,64))
                    draw=ImageDraw.Draw(frame)
                    for index,swatch in enumerate((*swatches,*subject)):
                        draw.rectangle((index*40,0,index*40+39,63),fill=swatch)
                    frame.save(still)
                    subprocess.run([ffmpeg_path(),'-v','error','-y','-loop','1','-framerate','25',
                        '-i',str(still),'-t','0.4','-vf','scale=out_color_matrix=bt709:out_range=tv',
                        '-colorspace','bt709','-c:v','libx264','-pix_fmt','yuv420p',str(movie)],
                        check=True,timeout=20,creationflags=flags)
                    project=Project(width=240,height=64,fps=25)
                    project.add_clip(Clip(str(lower),0,.4,kind='image',track_id=project.tracks[1].id))
                    host=project.add_clip(Clip(str(movie),0,.4,track_id=project.tracks[0].id,
                                               chroma_enabled=True,chroma_color=sample))
                    host.chroma_shadows=False
                    host.chroma_spill=.25
                    render_frame(project,.12,str(preview))
                    with Image.open(preview) as result:
                        old=result.getpixel((140,32))[:3]
                    self.assertLess(old[0],80)  # classic key leaves an opaque shadow
                    host.chroma_shadows=True
                    host.chroma_spill=0.
                    host.saturation=0.  # grade changes the visible foreground, never the matte
                    render_frame(project,.12,str(preview))
                    export_project(project,str(output))
                    subprocess.run([ffmpeg_path(),'-v','error','-y','-i',str(output),
                        '-frames:v','1',str(encoded)],check=True,timeout=20,creationflags=flags)
                    live=prepare_commands(project,.12,root/'live',preview_width=240,fps=25,window=.12)
                    raw=subprocess.run(live.video,check=True,capture_output=True,timeout=20,
                                       creationflags=flags).stdout
                    with Image.frombytes('RGBA',(live.width,live.height),
                                         raw[:live.width*live.height*4],'raw','BGRA') as live_frame:
                        with Image.open(preview) as static_frame, Image.open(encoded) as export_frame:
                            for result in (static_frame,live_frame,export_frame):
                                for index in range(4):
                                    pixel=result.getpixel((20+index*40,result.height//2))[:3]
                                    self.assertTrue(all(abs(a-b)<10 for a,b in zip(pixel,background)),
                                                    (sample,index,pixel))
                                for index in (4,5):
                                    pixel=result.getpixel((20+index*40,result.height//2))[:3]
                                    self.assertLess(max(pixel)-min(pixel),8,(sample,index,pixel))
                                    self.assertGreater(pixel[0],95)
                    project.tracks[1].hidden=True
                    render_frame(project,.12,str(preview),checkerboard=True)
                    with Image.open(preview) as result:
                        cell_a=result.getpixel((12,35))[:3]
                        cell_b=result.getpixel((37,35))[:3]
                    self.assertGreater(abs(cell_a[0]-cell_b[0]),40,(sample,cell_a,cell_b))

    def test_timeline_fill_uses_the_trimmed_block_and_moves_with_the_keyed_clip(self):
        import subprocess
        from PIL import Image
        from berofel.services.export_multitrack import export_project, render_frame
        from berofel.services.ffmpeg import ffmpeg_path
        from berofel.services.preview_pipeline import prepare_commands
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source,lower,output=[root/name for name in ('mesma fonte.mp4','fundo.png','exportado.mp4')]
            Image.new('RGB',(160,90),(0,0,235)).save(lower)
            flags=getattr(subprocess,'CREATE_NO_WINDOW',0)

            def run(*args):
                return subprocess.run([ffmpeg_path(),'-v','error',*args],check=True,timeout=20,
                                      capture_output=True,creationflags=flags).stdout

            run('-f','lavfi','-i','color=magenta:s=160x90:r=25:d=2.4,'
                'drawbox=x=40:y=10:w=90:h=70:color=0x00BE00:t=fill,'
                'drawbox=x=76:y=10:w=54:h=70:color=0x105F15:t=fill',
                '-f','lavfi','-i','color=red:s=160x90:r=25:d=0.6',
                '-f','lavfi','-i','color=yellow:s=160x90:r=25:d=0.8',
                '-filter_complex','[0:v][1:v][2:v]concat=n=3:v=1:a=0',
                '-c:v','libx264','-pix_fmt','yuv420p',str(source))
            project=Project(width=160,height=90,fps=25)
            host=project.add_clip(Clip(str(source),0,2.4,track_id=project.tracks[1].id,
                                       chroma_enabled=True,chroma_color='#00BE00'))
            fill=project.add_clip(Clip(str(source),2.52,3.56,timeline_start=.64,
                                       track_id=project.tracks[0].id,scale=.5,pos_x=26))
            project.add_clip(Clip(str(lower),0,4,kind='image',track_id=project.tracks[2].id))
            self.assertEqual(project.chroma_timeline_pair([fill.id,host.id]),(host,fill))
            host.chroma_fill_clip_id=fill.id
            host.chroma_fill_anchor=.64
            project.save(root/'projeto.bfsproj')
            project=Project.load(root/'projeto.bfsproj')
            self.assertTrue(project.move_clip(host.id,host.track_id,1.))
            self.assertTrue(project.split(host.id,1.16))
            export_project(project,str(output))
            for i,(t,expected) in enumerate((
                    (.8,(0,0,235)),(1.8,(253,0,0)),(2.32,(253,253,0)),(2.8,(0,0,235)))):
                preview,encoded=[root/f'{name}-{i}.png' for name in ('preview','encoded')]
                render_frame(project,t,str(preview))
                run('-ss',str(t),'-i',str(output),'-frames:v','1',str(encoded))
                for path in (preview,encoded):
                    with Image.open(path) as image:
                        pixel=image.getpixel((100,45))[:3]
                        outside_fill=image.getpixel((45,45))[:3]
                    self.assertTrue(all(abs(a-b)<15 for a,b in zip(pixel,expected)),(t,path,pixel))
                    self.assertGreater(outside_fill[2],210,(t,path,outside_fill))
                    self.assertLess(outside_fill[0],25,(t,path,outside_fill))
            live=prepare_commands(project,2.32,root/'live',preview_width=160,fps=25,window=.12)
            raw=subprocess.run(live.video,check=True,capture_output=True,timeout=20,
                               creationflags=flags).stdout
            frame=Image.frombytes('RGBA',(live.width,live.height),raw[:live.width*live.height*4],
                                  'raw','BGRA')
            self.assertGreater(frame.getpixel((100,45))[1],230)
            self.assertGreater(frame.getpixel((15,45))[2],230) # original magenta
            project.drop_ids({fill.id})
            self.assertFalse(any(c.chroma_fill_clip_id for c in project.clips))

    def test_image_fill_uses_the_key_matte_and_keeps_existing_transparency(self):
        from PIL import Image, ImageDraw
        from berofel.services.export_multitrack import export_project, render_frame
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            background,foreground,fill,output=[root/f'{name}.png' for name in ('bg','fg','fill','out')]
            Image.new('RGB',(160,90),(20,40,230)).save(background)
            host=Image.new('RGBA',(160,90),(0,190,0,255))
            draw=ImageDraw.Draw(host)
            draw.rectangle((0,0,39,89),fill=(220,30,120,255))
            draw.rectangle((120,0,159,89),fill=(0,190,0,0))
            host.save(foreground)
            insert=Image.new('RGBA',(90,90),(240,160,10,255))
            ImageDraw.Draw(insert).rectangle((45,0,89,89),fill=(0,0,0,0))
            insert.save(fill)

            project=Project(width=160,height=90,fps=25)
            project.add_clip(Clip(str(background),0,1,kind='image',track_id=project.tracks[1].id))
            project.add_clip(Clip(str(foreground),0,1,kind='image',track_id=project.tracks[0].id,
                                  chroma_enabled=True,chroma_color='#00BE00',
                                  chroma_fill_kind='image',chroma_fill_source=str(fill)))
            render_frame(project,0,str(output))
            with Image.open(output) as image:
                subject,insert,empty,transparent=(
                    image.getpixel((x,45))[:3] for x in (20,60,100,140))
            self.assertGreater(subject[2],100)
            self.assertGreater(insert[0],220)
            self.assertGreater(insert[1],135)
            self.assertEqual(empty,transparent)
            self.assertGreater(transparent[2],210)
            original=fill.read_bytes()
            with self.assertRaisesRegex(ValueError,'arquivo original'):
                export_project(project,str(fill))
            self.assertEqual(fill.read_bytes(),original)

    def test_video_fill_loops_and_keeps_phase_in_export_seek_and_split(self):
        import subprocess
        from unittest.mock import patch
        from PIL import Image
        from berofel.services.export_multitrack import export_project, render_frame
        from berofel.services.ffmpeg import ffmpeg_path
        from berofel.services.preview_pipeline import prepare_commands
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            still,host,fill,output=[root/name for name in ('bg.png','host.mp4','fill.mp4','output.mp4')]
            Image.new('RGB',(160,90),(0,190,0)).save(still)
            ffmpeg=ffmpeg_path()
            def run(*args):
                subprocess.run([ffmpeg,'-v','error',*args],check=True,timeout=20,
                               creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))

            run('-f','lavfi','-i','color=red:s=160x90:r=25:d=0.48',
                '-f','lavfi','-i','color=blue:s=160x90:r=25:d=0.52',
                '-filter_complex','[0:v][1:v]concat=n=2:v=1:a=0','-c:v','libx264',
                '-pix_fmt','yuv420p',str(fill))
            run('-f','lavfi','-i','color=magenta:s=160x90:r=25:d=2.6',
                '-f','lavfi','-i','color=0x00BE00:s=104x60:r=25:d=2.6',
                '-filter_complex','[0:v][1:v]overlay=x=24+24*t:y=14',
                '-c:v','libx264','-pix_fmt','yuv420p',str(host))
            project=Project(width=160,height=90,fps=25)
            clip=project.add_clip(Clip(str(host),.2,2.52,timeline_start=.4,track_id=project.tracks[0].id,
                                       chroma_enabled=True,chroma_color='#00BE00',
                                       chroma_fill_kind='video',chroma_fill_source=str(fill),
                                       chroma_fill_anchor=.2))
            project.add_clip(Clip(str(still),0,3,kind='image',track_id=project.tracks[1].id))
            self.assertTrue(project.split(clip.id,1.24))
            self.assertEqual([c.chroma_fill_anchor for c in project.clips if c.chroma_fill_source],
                             [.2,.2])
            with patch('berofel.services.preview_pipeline.find_proxy',return_value=str(still)):
                live=prepare_commands(project,2.2,root/'live',preview_width=160,fps=25,window=.16)
            frames=subprocess.run(live.video,check=True,capture_output=True,timeout=20,
                                  creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)).stdout
            frame=Image.frombytes('RGBA',(live.width,live.height),frames[:live.width*live.height*4],
                                  'raw','BGRA')
            self.assertGreater(frame.getpixel((110,45))[2],220)
            self.assertGreater(frame.getpixel((42,45))[0],220)
            export_project(project,str(output))

            for index,(second,channel) in enumerate(((.2,1),(.6,0),(1.12,2),(1.8,0),
                                                      (2.2,2),(2.6,0),(2.84,1))):
                with self.subTest(second=second):
                    preview,exported=[root/f'{name}-{index}.png' for name in ('preview','exported')]
                    render_frame(project,second,str(preview))
                    run('-ss',str(second),'-i',str(output),'-frames:v','1',str(exported))
                    for path in (preview,exported):
                        with Image.open(path) as image:
                            pixel=image.getpixel((110,45))[:3]
                            edge=image.getpixel((42,45))[:3]
                        self.assertEqual(pixel.index(max(pixel)),channel,(path,pixel))
                        if second==.6:
                            self.assertLess(edge[2],35,(path,edge))
                        if second==2.2:
                            self.assertGreater(edge[0],220,(path,edge))
                            self.assertGreater(edge[2],220,(path,edge))

    def test_filter_selection_and_parameters_are_validated(self):
        self.assertIn('chromakey=',chroma_filter('#00FF00',.1,.05))
        self.assertIn('colorkey=',chroma_filter('#FFFFFF',.1,.05))
        self.assertEqual(available_chroma_filters(lambda n:n=='chromakey'),
                         {'chromakey':True,'colorkey':False,'despill':False})
        with self.assertRaises(ValueError):chroma_filter('green',.1,.05)
        with self.assertRaises(ValueError):chroma_filter('#00FF00',1.1,.05)

    def test_chroma_preserves_original_transparency_and_partial_alpha(self):
        from PIL import Image, ImageDraw
        from berofel.services.export_multitrack import render_frame
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            background,foreground,output=[root/(name+'.png') for name in ('bg','fg','output')]
            Image.new('RGB',(160,90),(240,80,24)).save(background)
            image=Image.new('RGBA',(160,90),(12,160,12,255))
            draw=ImageDraw.Draw(image)
            draw.rectangle((40,0,79,89),fill=(0,0,240,0))
            draw.rectangle((80,0,119,89),fill=(0,0,240,128))
            draw.rectangle((120,0,159,89),fill=(20,20,230,255))
            image.save(foreground)
            project=Project(width=160,height=90,fps=25)
            project.add_clip(Clip(str(background),0,1,kind='image',track_id=project.tracks[1].id))
            project.add_clip(Clip(str(foreground),0,1,kind='image',track_id=project.tracks[0].id,
                                  chroma_enabled=True,chroma_color='#0CA00C'))
            render_frame(project,0,str(output))
            with Image.open(output) as rendered:
                keyed,transparent,partial,opaque=[rendered.getpixel((x,45))[:3] for x in (20,60,100,140)]
            self.assertEqual(keyed,transparent)
            self.assertGreater(transparent[0],225)
            self.assertGreater(opaque[2],210)
            self.assertTrue(all(90<partial[i]<160 for i in (0,2)),partial)

    def test_tracks_a_colored_moving_screen_and_renders_insert_at_both_sizes(self):
        from copy import deepcopy
        import subprocess
        from PIL import Image, ImageDraw
        from berofel.services.chroma_tracking import track_screen
        from berofel.services.export_multitrack import export_project, render_frame
        from berofel.services.ffmpeg import ffmpeg_path
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            movie,insert,output=[root/name for name in ('source.mp4','insert.png','output.mp4')]
            for index in range(24):
                image=Image.new('RGB',(192,108),(155,10,130))
                x,y=18+index*3,22+index//2
                ImageDraw.Draw(image).rectangle((x,y,x+45+index,y+26+index//2),fill=(0,190,0))
                image.save(root/f'frame{index:02d}.png')
            flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
            subprocess.run([ffmpeg_path(),'-v','error','-framerate','12','-i',str(root/'frame%02d.png'),
                            '-c:v','libx264','-pix_fmt','yuv420p',str(movie)],
                           check=True,timeout=20,creationflags=flags)
            Image.new('RGB',(160,90),(236,185,18)).save(insert)
            project=Project(width=192,height=108,fps=24)
            base=project.add_clip(Clip(str(movie),0,2,track_id=project.tracks[0].id,
                                       chroma_enabled=True,chroma_color='#00BE00'))
            overlay=project.add_clip(Clip(str(insert),0,2,kind='image',track_id=project.tracks[1].id))
            working=deepcopy(project)
            keys=track_screen(working,working.clip(base.id),working.clip(overlay.id),(.04,.13,.88,.9),0.,2.)
            self.assertGreater(keys['pos_x'][-1]['value']-keys['pos_x'][0]['value'],70)
            self.assertGreater(keys['scale'][-1]['value']-keys['scale'][0]['value'],.08)
            overlay.keyframes=keys
            export_project(project,str(output))
            for time,center in ((0.,(40,33)),(1.75,(115,48))):
                preview=root/f'preview-{time}.png'
                exported=root/f'export-{time}.png'
                render_frame(project,time,str(preview))
                subprocess.run([ffmpeg_path(),'-v','error','-ss',str(time),'-i',str(output),
                                '-frames:v','1',str(exported)],check=True,timeout=20,creationflags=flags)
                for image_path in (preview,exported):
                    with Image.open(image_path) as image:
                        red,green,blue=image.getpixel(center)[:3]
                        outer=image.getpixel((8,8))[:3]
                    self.assertGreater(red,205,(image_path,red,green,blue))
                    self.assertGreater(green,135)
                    self.assertLess(blue,65)
                    self.assertGreater(outer[2],95)

    def test_real_ffmpeg_preview_composites_keyed_green_over_lower_track(self):
        from PIL import Image
        import subprocess
        from berofel.services.ffmpeg import supports_filter,ffmpeg_path
        from berofel.services.export_multitrack import render_frame,export_project
        if not supports_filter('chromakey'):
            self.skipTest('FFmpeg ativo não tem chromakey.')
        with tempfile.TemporaryDirectory(prefix='bfs_chroma_preview_') as folder:
            folder=Path(folder);bottom=folder/'bottom.png';top=folder/'top.png';output=folder/'frame.png'
            movie=folder/'chroma.mp4';export_frame=folder/'export_frame.png'
            Image.new('RGB',(64,64),(230,20,20)).save(bottom)
            img=Image.new('RGB',(64,64),(0,255,0))
            for x in range(32,64):
                for y in range(64):img.putpixel((x,y),(20,20,230))
            img.save(top)
            p=Project(width=64,height=64,fps=10)
            front,back=p.tracks[0],p.tracks[1]
            p.clips.extend([
                Clip(str(bottom),0,1,track_id=back.id,timeline_start=0,kind='image'),
                Clip(str(top),0,1,track_id=front.id,timeline_start=0,kind='image',
                     chroma_enabled=True,chroma_color='#00FF00',
                     chroma_similarity=.18,chroma_softness=.02)])
            render_frame(p,0,str(output))
            result=Image.open(output).convert('RGB')
            red=result.getpixel((16,32));blue=result.getpixel((48,32))
            self.assertGreater(red[0],red[1]*2)
            self.assertGreater(blue[2],blue[0]*2)
            top_clip=p.clips[1]
            for key_color,foreground in (('#0000FF',(230,220,20)),
                                         ('#FFFFFF',(20,220,230)),
                                         ('#000000',(230,20,220))):
                img=Image.new('RGB',(64,64),key_color)
                for x in range(32,64):
                    for y in range(64):img.putpixel((x,y),foreground)
                img.save(top);top_clip.chroma_color=key_color
                render_frame(p,0,str(output))
                result=Image.open(output).convert('RGB')
                keyed=result.getpixel((16,32));foreground_pixel=result.getpixel((48,32))
                self.assertGreater(keyed[0],keyed[1]*2)
                self.assertLess(sum(abs(a-b) for a,b in zip(foreground_pixel,foreground)),100)
            img=Image.new('RGB',(64,64),(0,255,0))
            for x in range(32,64):
                for y in range(64):img.putpixel((x,y),(20,20,230))
            img.save(top);top_clip.chroma_color='#00FF00'
            export_project(p,str(movie))
            subprocess.run([ffmpeg_path(),'-hide_banner','-loglevel','error','-y',
                '-i',str(movie),'-frames:v','1',str(export_frame)],check=True,
                timeout=45,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            exported=Image.open(export_frame).convert('RGB')
            red=exported.getpixel((16,32));blue=exported.getpixel((48,32))
            self.assertGreater(red[0],red[1]*2)
            self.assertGreater(blue[2],blue[0]*2)


if __name__=='__main__':unittest.main()
