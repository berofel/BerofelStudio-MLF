"""Scene and timeline junction anchors using the editor renderer."""
import subprocess
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from PIL import Image

from berofel.core.project import Clip, Project
from berofel.core.transition_placement import transition_junctions
from berofel.services.automatic_cleanup import EditOptions, analyze_automatic_cleanup
from berofel.services.bce.visual_events import Span
from berofel.services.bce.voice_director import Action, Anchor, Occurrence, Preset, approve, propose_manual
from berofel.services.context_review import project_edit_fingerprint
from berofel.services.director_timeline import (
    TIMELINE_ANCHOR, apply_occurrences, attach_junction_choices, manual_scene_proposal, occurrence_timeline_span,
    protection_for_clips, saved_occurrences, validate_director_protections, voice_proposals,
)
from berofel.services.export_multitrack import export_audio_wav, export_project, render_frame
from berofel.services.ffmpeg import ffmpeg_path, media_info
from berofel.services.preview_pipeline import crop_project


def media(path,color,duration,filter_args=()):
    subprocess.run([ffmpeg_path(),'-v','error','-f','lavfi','-i',
        f'color=c={color}:s=160x90:r=25:d={duration}',
        '-f','lavfi','-i',f'sine=frequency=440:duration={duration}',*filter_args,
        '-shortest','-c:v','libx264','-c:a','aac',str(path)],check=True,timeout=30)


class DirectorAnchorTests(unittest.TestCase):
    def test_director_four_times_survives_silence_cleanup_and_keeps_dialogue_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / 'source.mp4'
            media(source, 'blue', 10, ('-af', "volume=enable='lt(t,6)':volume=0"))
            project = Project(fps=25, width=160, height=90)
            track = project.tracks[0].id
            clip = project.add_clip(Clip(str(source), 0, 10, track_id=track, source_length=10))
            preset = Preset('time-lapse', 1, ('avançar',), (
                Action('rate', 'velocidade', track, speed=4),
            ), anchor='apos_comando', end_on_dialogue=True)
            words = [dict(text='Avançar.', source_start=1., source_end=2.),
                     dict(text='Voltei.', source_start=6., source_end=7.)]
            proposal, = voice_proposals(clip, (preset,), words, project_edit_fingerprint(project))
            edited = apply_occurrences(project, (approve(Occurrence(proposal), ('rate',)),))
            accelerated = next(item for item in edited.clips if item.speed == 4)
            self.assertEqual((accelerated.start, accelerated.end, accelerated.timeline_end), (2., 6., 3.))
            candidate = dict(clip_id=accelerated.id, a=.6, b=3.4, type='silencio')
            pins = protection_for_clips(edited, edited.clips)

            def cached_vad(clips, **kwargs):
                self.assertEqual(kwargs['mode'], 'silence')
                return dict(reports=[], suggestions=[candidate])

            plan = analyze_automatic_cleanup(edited.clips, EditOptions(remove_silences=True),
                                             analyze=cached_vad, director_pins=pins)
            self.assertFalse(plan.candidates)
            with self.assertRaisesRegex(ValueError, 'trecho protegido pelo Diretor'):
                validate_director_protections(edited, [candidate])

            doc = folder / 'time-lapse.berofel.json'
            edited.save(doc)
            reopened = Project.load(doc)
            self.assertEqual(protection_for_clips(reopened, reopened.clips), pins)
            output = folder / 'result.mp4'
            export_project(reopened, str(output))
            self.assertEqual(media_info(str(output)), (7., True, True))
            samples = subprocess.run([
                ffmpeg_path(), '-v', 'error', '-i', str(output), '-map', '0:a',
                '-ac', '1', '-ar', '8000', '-f', 's16le', 'pipe:1',
            ], capture_output=True, check=True, timeout=15).stdout

            def peak(start, end):
                data = samples[round(start * 8000) * 2:round(end * 8000) * 2]
                return max(abs(value) for value, in struct.iter_unpack('<h', data))

            self.assertLess(peak(2.6, 2.9), 30)
            self.assertGreater(peak(3.15, 3.55), 500)
            preview, _ = crop_project(reopened, 2.4, 1.2)
            preview_wav = folder / 'preview.wav'
            export_audio_wav(preview, str(preview_wav), pcm='pcm_s16le')
            with wave.open(str(preview_wav), 'rb') as audio:
                preview_rate = audio.getframerate()
                audio.setpos(round(.2 * preview_rate))
                before = audio.readframes(round(.3 * preview_rate))
                audio.setpos(round(.75 * preview_rate))
                after = audio.readframes(round(.4 * preview_rate))
            self.assertLess(max(abs(value) for value, in struct.iter_unpack('<h', before)), 30)
            self.assertGreater(max(abs(value) for value, in struct.iter_unpack('<h', after)), 500)

    def test_diamante_voice_and_manual_use_the_same_animated_overlay_and_sound(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, image, sound = (folder / name for name in ('source.mp4', 'overlay.png', 'sound.wav'))
            media(source, 'red', 4)
            Image.new('RGB', (160, 90), (0, 0, 255)).save(image)
            subprocess.run([
                ffmpeg_path(), '-v', 'error', '-f', 'lavfi', '-i',
                'sine=frequency=900:duration=1', str(sound),
            ], check=True, timeout=15)
            project = Project(fps=25, width=160, height=90)
            clip = project.add_clip(Clip(str(source), 0, 4, track_id=project.tracks[0].id,
                                         volume=0, source_length=4))
            sound_track = project.tracks[1].id
            overlay_track = project.add_track('Sobreposição').id
            template = dict(start=0, end=.8, speed=1, source_length=1)
            preset = Preset('diamante', 1, ('diamante',), (
                Action('overlay', 'imagem', overlay_track, str(image),
                       clip_template=dict(template, offset=0, kind='image', fade_in=.24)),
                Action('sound', 'som', sound_track, str(sound),
                       clip_template=dict(template, offset=.16, kind='audio', audio_fade_out=.18)),
            ), anchor='no_comando')
            revision = project_edit_fingerprint(project)
            words = [dict(text='Diamante!', source_start=1.2, source_end=2.4)]
            voice, = voice_proposals(clip, (preset,), words, revision)
            self.assertEqual(voice.interval, Span(1200, 2400))
            manual = propose_manual(preset, Anchor(clip.id, clip.track_id, Span(0, 4000)),
                                    voice.interval, revision, 'manual-diamante')

            def apply(proposal):
                return apply_occurrences(project, (approve(Occurrence(proposal), ('overlay', 'sound')),))

            def effects(sequence):
                return [(item.kind, item.track_id, item.source, item.timeline_start, item.duration,
                         item.fade_in, item.audio_fade_out)
                        for item in sequence.clips if item.director_occurrence_id]

            actual = apply(voice)
            self.assertEqual(effects(actual), effects(apply(manual)))
            self.assertEqual(len(effects(actual)), 2)
            self.assertEqual(len(project.clips), 1)
            doc = folder / 'diamante.berofel.json'
            actual.save(doc)
            reopened = Project.load(doc)
            self.assertEqual(effects(actual), effects(reopened))

            frame = folder / 'preview.png'
            render_frame(reopened, 1.64, str(frame))
            output = folder / 'result.mp4'
            export_project(reopened, str(output))
            encoded = folder / 'encoded.png'
            subprocess.run([
                ffmpeg_path(), '-v', 'error', '-ss', '1.64', '-i', str(output),
                '-frames:v', '1', str(encoded),
            ], check=True, timeout=15)
            for path in (frame, encoded):
                with Image.open(path) as rendered:
                    red, _, blue = rendered.convert('RGB').getpixel((80, 45))
                self.assertGreater(blue, 210)
                self.assertLess(red, 30)
            audio = subprocess.run([
                ffmpeg_path(), '-v', 'error', '-i', str(output), '-map', '0:a',
                '-ac', '1', '-ar', '8000', '-f', 's16le', 'pipe:1',
            ], capture_output=True, check=True, timeout=15).stdout
            self.assertLess(max(abs(value) for value, in struct.iter_unpack('<h', audio[:8000])), 10)
            self.assertGreater(max(abs(value) for value, in struct.iter_unpack('<h', audio[24000:28000])), 500)

    def test_current_scene_uses_real_cut_detection_for_voice_and_manual_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            source=folder/'scenes.mp4'
            media(source,'black',12,('-vf',
                "drawbox=x=0:y=0:w=160:h=90:color=white:t=fill:enable='between(t,3,6.99)'"))
            project=Project(fps=25,width=160,height=90)
            track=project.tracks[0].id
            clip=project.add_clip(Clip(str(source),0,12,track_id=track))
            preset=Preset('scene',1,('cena atual',),
                (Action('caption','legenda',project.tracks[1].id,'Cena'),),
                anchor='cena_atual',lookback_ms=4000,max_duration_ms=5000)
            words=[dict(text='Cena',source_start=5.,source_end=5.25),
                   dict(text='atual.',source_start=5.25,source_end=5.65)]
            revision=project_edit_fingerprint(project)
            proposal,=voice_proposals(clip,(preset,),words,revision)
            cue=propose_manual(preset,Anchor(clip.id,track,Span(0,12000)),Span(0,12000),
                               revision,'manual-scene')
            manual=manual_scene_proposal(clip,preset,cue,5.3)
            for result in (proposal,manual):
                self.assertAlmostEqual(result.interval.start_ms,3000,delta=250)
                self.assertAlmostEqual(result.interval.end_ms,7000,delta=250)
                self.assertIn('Entre duas mudanças visuais',result.note)
            applied=apply_occurrences(project,(approve(Occurrence(proposal),('caption',)),))
            caption=next(c for c in applied.clips if c.kind=='text')
            self.assertAlmostEqual(caption.timeline_start,3.,delta=.25)
            self.assertAlmostEqual(caption.timeline_end,7.,delta=.25)

    def test_explicit_junction_uses_handles_and_preserves_total_duration_in_export(self):
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            red,blue=folder/'red.mp4',folder/'blue.mp4'
            media(red,'red',5)
            media(blue,'blue',4)
            project=Project(fps=25,width=160,height=90)
            track=project.tracks[0].id
            left=project.add_clip(Clip(str(red),0,4,track_id=track,source_length=5))
            right=project.add_clip(Clip(str(blue),0,4,track_id=track,source_length=4,timeline_start=4))
            preset=Preset('junction',1,('dissolver',),
                (Action('transition','transicao',track,'dissolve'),
                 Action('mark','marcador',track,'Junção')),anchor='juncao',
                 junction_duration_ms=500)
            words=[dict(text='Dissolver.',source_start=3.6,source_end=3.95)]
            proposal,=voice_proposals(left,(preset,),words,project_edit_fingerprint(project))
            proposal=attach_junction_choices(project,proposal)
            chosen,=proposal.junctions
            self.assertEqual((chosen.left_id,chosen.right_id,chosen.frame),(left.id,right.id,100))
            with self.assertRaisesRegex(ValueError,'Escolha uma junção'):
                approve(Occurrence(proposal),('transition',))
            decided=approve(Occurrence(proposal),('transition','mark'),junction=chosen)
            applied=apply_occurrences(project,(decided,))
            self.assertAlmostEqual(applied.duration,8.)
            self.assertEqual(applied.markers[0]['time'],4.)
            occurrence,=saved_occurrences(applied)
            self.assertEqual(occurrence_timeline_span(applied,occurrence),(4.,4.5))
            self.assertEqual(applied.clip(right.id).placed_transition['duration'],.5)
            self.assertEqual(len(applied.clips),2)
            document=folder/'junction.berofel.json'
            applied.save(document)
            reopened=Project.load(document)
            self.assertEqual(saved_occurrences(reopened)[0].proposal.selected_junction,chosen)
            frame=folder/'blend.png'
            render_frame(reopened,4.24,str(frame))
            with Image.open(frame) as rendered:
                r,g,b=rendered.convert('RGB').getpixel((100,45))
            self.assertGreater(r,30)
            self.assertGreater(b,30)
            self.assertLess(g,30)
            output=folder/'result.mp4'
            export_project(reopened,str(output))
            self.assertEqual(media_info(str(output)),(8.,True,True))
            exported=folder/'exported-frame.png'
            subprocess.run([ffmpeg_path(),'-v','error','-ss','4.24','-i',str(output),
                '-frames:v','1',str(exported)],check=True,timeout=15)
            with Image.open(exported) as rendered:
                for expected,measured in zip((r,g,b),rendered.convert('RGB').getpixel((100,45))):
                    self.assertAlmostEqual(expected,measured,delta=12)

    def test_short_handles_or_locked_linked_audio_remove_junction_from_choices(self):
        project=Project(fps=25)
        track,audio=project.tracks[:2]
        left=project.add_clip(Clip('left.mp4',0,4,track_id=track.id,source_length=4))
        right=project.add_clip(Clip('right.mp4',0,4,track_id=track.id,source_length=4,timeline_start=4,
                                    group_id='right'))
        stem=project.add_clip(Clip('right.mp4',0,4,kind='audio',track_id=audio.id,timeline_start=4,
                                   group_id='right'))
        self.assertFalse(transition_junctions(project,track.id))
        left.source_length=5
        self.assertEqual(len(transition_junctions(project,track.id)),1)
        audio.locked=True
        self.assertFalse(transition_junctions(project,track.id))
        self.assertEqual(stem.timeline_start,right.timeline_start)

    def test_incoming_handle_preserves_the_right_end_and_does_not_require_left_handle(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        left=project.add_clip(Clip('left.mp4',0,4,track_id=track,source_length=4))
        right=project.add_clip(Clip('right.mp4',.5,4.5,track_id=track,source_length=4.5,timeline_start=4,
                                    keyframes={'volume':[{'t':1.,'value':.75}]}))
        preset=Preset('join',1,(),(Action('trans','transicao',track,'dissolve'),),
                      anchor='juncao',junction_duration_ms=500)
        anchor=Anchor(TIMELINE_ANCHOR,track,Span(0,8000))
        proposal=propose_manual(preset,anchor,Span(4000,4500),project_edit_fingerprint(project),'right')
        proposal=attach_junction_choices(project,proposal,position=4)
        chosen,=proposal.junctions
        result=apply_occurrences(project,(approve(Occurrence(proposal),('trans',),junction=chosen),))
        self.assertEqual(result.clip(left.id).end,4.)
        self.assertEqual(result.clip(right.id).start,0.)
        self.assertEqual(result.clip(right.id).timeline_start,3.5)
        self.assertEqual(result.clip(right.id).timeline_end,8.)
        self.assertEqual(result.clip(right.id).timeline_start+
                         result.clip(right.id).keyframes['volume'][0]['t'],5.)

    def test_audio_preview_cut_keeps_fade_phase(self):
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            audio=folder/'source.wav'
            subprocess.run([ffmpeg_path(),'-v','error','-f','lavfi','-i',
                'sine=frequency=440:sample_rate=48000:duration=2',str(audio)],check=True,timeout=15)
            project=Project(fps=25)
            project.add_clip(Clip(str(audio),0,2,track_id=project.tracks[1].id,kind='audio',
                                  audio_fade_in=.5))
            preview,_=crop_project(project,.24,.2)
            full,window=folder/'full.wav',folder/'window.wav'
            for path,item in ((full,project),(window,preview)):
                export_audio_wav(item,str(path),pcm='pcm_s16le')
            def rms(path,second):
                with wave.open(str(path),'rb') as wav:
                    rate=wav.getframerate()
                    wav.setpos(round(second*rate))
                    raw=wav.readframes(rate//10)
                values=[sample for sample, in struct.iter_unpack('<h',raw)]
                return math.sqrt(sum(sample**2 for sample in values)/len(values))
            self.assertAlmostEqual(rms(window,.02)/rms(full,.26),1.,delta=.03)
