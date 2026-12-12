"""Reproduções BCE 2.1 no adaptador de edição e no exportador Windows."""
import copy
from hashlib import sha256
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from berofel.core.project import Clip, Project
from berofel.services.automatic_cleanup import EditOptions, analyze_automatic_cleanup
from berofel.services.bce.visual_events import Span, scan_video
from berofel.services.context_review import (
    frame_checked_context_choices, project_edit_fingerprint, validate_bce_choices,
)
from berofel.services.export_multitrack import export_project
from berofel.services.ffmpeg import ffmpeg_path, media_info
from berofel.services.process_control import ProcessCancelled, ProcessControl
from berofel.services.sequence_duration import (apply_sequence_cuts, duration_review_units,
                                                 plan_sequence_duration)
from berofel.services.silence_policy import SilenceSettings


def words(text,start,end,speaker=None):
    parts=text.split()
    step=(end-start)/len(parts)
    return [dict(text=word,source_start=round(start+i*step,5),
                 source_end=round(start+(i+1)*step,5),speaker=speaker)
            for i,word in enumerate(parts)]


def draft(clip,transcript,pauses=(),*,control=None):
    def cached_silero(clips,**kwargs):
        if kwargs['mode']!='silence':
            raise AssertionError('O editor pediu ASR apesar da cobertura em cache.')
        return dict(reports=[],suggestions=[dict(clip_id=clip.id,a=a,b=b,type='silencio')
                                            for a,b in pauses])
    return analyze_automatic_cleanup([clip],EditOptions(remove_silences=True,analyze_context=True),
        known_words={clip.id:transcript},analyze=cached_silero,sequence_duration=True,control=control)


def checked_choices(project,clip,plan,transcript):
    findings=[]
    approved=plan.stats['duration_approved_units']
    for item in plan.candidates:
        finding=item.as_finding('Duração')
        if item.id in approved:
            finding['bce_unit']=approved[item.id]
        findings.append(finding)
    checked=frame_checked_context_choices(project,findings,lambda source:transcript)
    validate_bce_choices(project,checked,
        [{'clip_id':clip.id,'_bce_review':plan.stats['bce_review'][clip.id]}])
    return checked


class AuditTimelineTests(unittest.TestCase):
    def test_cancelling_visual_scan_reaps_ffmpeg_and_does_not_cache_partial_results(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'cancel-source.mp4'
            subprocess.run([
                ffmpeg_path(), '-v', 'error', '-f', 'lavfi', '-i', 'color=s=96x54:r=25:d=12',
                '-c:v', 'libx264', str(source),
            ], check=True, timeout=30)
            project = Project(fps=25)
            clip = project.add_clip(Clip(str(source), 0, 12, track_id=project.tracks[0].id))
            document = project_edit_fingerprint(project)
            content = sha256(source.read_bytes()).digest()
            transcript = words('Começo.', 0, 1) + words('Fim.', 11, 12)
            control = ProcessControl()
            launched = []
            popen = subprocess.Popen

            def cancel_after_launch(*args, **kwargs):
                self.assertEqual(kwargs['creationflags'], getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                child = popen(*args, **kwargs)
                launched.append((child, Path(kwargs['cwd'])))
                control.cancel()
                return child

            with patch('berofel.services.bce.visual_events.subprocess.Popen', side_effect=cancel_after_launch):
                with self.assertRaises(ProcessCancelled):
                    draft(clip, transcript, pauses=((1., 11.),), control=control)
            (child, scratch), = launched
            self.assertIsNotNone(child.poll())
            self.assertFalse(scratch.exists())
            self.assertEqual(project_edit_fingerprint(project), document)
            self.assertEqual(sha256(source.read_bytes()).digest(), content)

            with patch('berofel.services.automatic_cleanup.scan_video', wraps=scan_video) as scanner:
                resumed = draft(clip, transcript, pauses=((1., 11.),), control=ProcessControl())
                draft(clip, transcript, pauses=((1., 11.),))
            scanner.assert_called_once()
            self.assertTrue(resumed.context_visual[clip.id].coverage)
            self.assertFalse(resumed.context_visual[clip.id].warnings)

    def test_filler_plan_preserves_lexical_words_and_checks_adjacent_frames(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('speech.wav',0,10,kind='audio',track_id=project.tracks[1].id))
        transcript=(words('Introdução.',0,.8)+words('Ela',2.7,2.96)+
                    words('Ahn',3.01,3.51)+words('pega',3.515,3.73)+
                    words('a chave.',3.8,4.4)+words('Fim.',8.,9.))
        def cached_silero(*args,**kwargs):
            self.assertEqual(kwargs['mode'],'silence')
            return dict(reports=[],suggestions=[])
        staged=analyze_automatic_cleanup([clip],EditOptions(analyze_context=True,remove_fillers=True),
            known_words={clip.id:transcript},analyze=cached_silero,sequence_duration=True)
        fillers=[candidate for candidate in staged.candidates if candidate.source_module=='filler']
        self.assertEqual(len(fillers),1)
        self.assertEqual(fillers[0].evidence,('Ahn',))
        self.assertTrue(any(candidate.source_module=='context' for candidate in staged.candidates))
        staged.candidates=fillers
        plan=plan_sequence_duration(project,[clip],staged,9.5,silence_settings=SilenceSettings())
        self.assertEqual(plan.stats['duration_preview']['filler_savings_ms'],0)
        self.assertFalse(plan.candidates)

    def test_reviewed_duplicate_needs_explicit_unit_and_whole_frames(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('speech.wav',0,4,kind='audio',track_id=project.tracks[1].id))
        phrase='A espada leve bloqueia impactos.'
        transcript=(words('Introdução.',0,.9)+words(phrase,1.,1.9)+
                    words(phrase,2.015,2.98)+words('Conclusão.',3.1,4.))
        proposals=draft(clip,transcript)
        selected=next(key for key,(_,index) in duration_review_units(proposals).items() if index==2)
        proposals.candidates=[candidate for candidate in proposals.candidates if candidate.id==selected]
        plan=plan_sequence_duration(project,[clip],copy.deepcopy(proposals),3.)
        self.assertFalse(plan.candidates)
        plan=plan_sequence_duration(project,[clip],proposals,3.,approved_ids=(selected,))
        found,=checked_choices(project,clip,plan,transcript)
        self.assertEqual((found['a'],found['b'],found['bce_unit']),(2.,3.,2))
        apply_sequence_cuts(project,[found])
        self.assertAlmostEqual(project.duration,3.)

    def test_optional_example_is_removed_with_antecedent_still_on_timeline(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('speech.wav',0,4,kind='audio',track_id=project.tracks[1].id))
        transcript=sum((words(text,i,i+1) for i,text in enumerate(('Introdução.',
            'O escudo bloqueia impactos.','Por exemplo, com a armadura.','Fim.'))),[])
        plan=plan_sequence_duration(project,[clip],draft(clip,transcript),3.)
        found,=checked_choices(project,clip,plan,transcript)
        self.assertEqual((found['a'],found['b']),(2.,3.))
        apply_sequence_cuts(project,[found])
        self.assertEqual(sorted((row.start,row.end) for row in project.clips),[(0,2.),(3.,4)])

    def test_locative_aside_does_not_replace_actual_answer_in_cut_preview(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('speech.wav',0,5.2,kind='audio',track_id=project.tracks[1].id))
        transcript=(words('Início.',0,1)+words('Onde fica a espada?',1.2,2.,'A')+
            words('No jogo novo tem viagem rápida.',2.2,3.3,'B')+
            words('Fica na gaveta.',3.5,4.2,'A')+words('Fim.',4.4,5.1))
        staged=draft(clip,transcript)
        edges=staged.context_analyses[clip.id].graph.edges
        self.assertEqual([(edge.antecedent,edge.dependent) for edge in edges if edge.relation=='resposta'],
                         [(1,3)])
        plan=plan_sequence_duration(project,[clip],staged,4.)
        found,=checked_choices(project,clip,plan,transcript)
        self.assertAlmostEqual(found['a'],2.2)
        self.assertAlmostEqual(found['b'],3.32)
        apply_sequence_cuts(project,[found])
        self.assertTrue(any(c.start<=1.2 and c.end>=2. for c in project.clips))
        self.assertTrue(any(c.start<=3.5 and c.end>=4.2 for c in project.clips))

    def test_long_pause_preserves_real_scene_detection_and_exports_shorter_sequence(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            source=root/'source.mp4'
            subprocess.run([ffmpeg_path(),'-v','error','-f','lavfi','-i',
                'color=s=160x90:r=25:d=32:c=black','-f','lavfi','-i','sine=frequency=440:duration=32',
                '-vf',"drawbox=x=0:y=0:w=160:h=90:color=white:t=fill:enable='gte(t,2.88)'",
                '-c:v','libx264','-c:a','aac','-shortest',str(source)],check=True,timeout=30)
            fingerprint=sha256(source.read_bytes()).digest()
            project=Project(fps=25,width=160,height=90)
            clip=project.add_clip(Clip(str(source),0,32,track_id=project.tracks[0].id))
            transcript=words('Vou mostrar o resultado.',0,1)+words('Terminamos.',31,32)
            staged=draft(clip,transcript,pauses=((1.,31.),))
            self.assertTrue(any(event.kind=='mudanca_brusca' and event.span.start_ms<3000
                                for event in staged.context_visual[clip.id].events))
            self.assertTrue(any(c.end<2.5 for c in staged.candidates))
            plan=plan_sequence_duration(project,[clip],staged,8)
            self.assertLessEqual(plan.stats['duration_preview']['estimated_ms'],8000)
            cuts=checked_choices(project,clip,plan,transcript)
            self.assertTrue(any(cut['a']>=4.05 and cut['b']>=30. for cut in cuts))
            self.assertTrue(all(cut['b']<=2.4 or cut['a']>=4.05 for cut in cuts))
            apply_sequence_cuts(project,cuts)
            self.assertTrue(any(c.start<=2.75 and c.end>=3.25 for c in project.clips))
            out=root/'edited.mp4'
            export_project(project,str(out))
            duration,video,audio=media_info(str(out))
            self.assertAlmostEqual(duration,project.duration,delta=.05)
            self.assertTrue(video and audio)
            self.assertEqual(sha256(source.read_bytes()).digest(),fingerprint)

    def test_missing_video_coverage_does_not_turn_silence_into_a_cut(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('offline.mp4',0,10,kind='video',track_id=project.tracks[0].id))
        staged=draft(clip,(),pauses=((1.,9.),))
        self.assertEqual(staged.context_visual[clip.id].coverage,())
        plan=plan_sequence_duration(project,[clip],staged,3.)
        self.assertFalse(plan.candidates)
        self.assertEqual(plan.stats['duration_preview']['estimated_ms'],10000)

    def test_visual_scan_seeks_near_end_of_fifty_minute_source_and_reuses_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'long-source.mp4'
            subprocess.run([
                ffmpeg_path(), '-v', 'error', '-f', 'lavfi', '-i',
                'color=s=96x54:r=4:d=3000:c=black',
                '-vf', "drawbox=x=0:y=0:w=96:h=54:color=white:t=fill:enable='gte(t,2992)'",
                '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2', '-g', '40', str(source),
            ], check=True, timeout=40)
            project = Project(fps=25)
            clip = project.add_clip(Clip(str(source), 2985, 3000, track_id=project.tracks[0].id))
            transcript = words('Introdução.', 2985, 2986) + words('Fim.', 2998, 2999)
            with patch('berofel.services.automatic_cleanup.scan_video', wraps=scan_video) as scanner:
                cold = draft(clip, transcript, pauses=((1., 13.),))
                warm = draft(clip, transcript, pauses=((1., 13.),))
            scanner.assert_called_once()
            windows = scanner.call_args.args[1]
            self.assertEqual(windows, (Span(2_986_000, 2_998_000),))
            scan = cold.context_visual[clip.id]
            self.assertEqual(scan, warm.context_visual[clip.id])
            self.assertFalse(scan.warnings)
            self.assertTrue(any(event.kind == 'mudanca_brusca'
                                and event.span.start_ms <= 2_992_000 < event.span.end_ms
                                for event in scan.events))
            self.assertTrue(any(item.end <= 7. for item in cold.candidates))
            self.assertTrue(any(item.start >= 7. for item in cold.candidates))
            self.assertTrue(all(not item.start < 7. < item.end for item in cold.candidates))
