import unittest

from berofel.core.project import Clip, Project
from berofel.services.automatic_cleanup import CutCandidate, EditOptions, EditPlan
from berofel.services.bce.discourse import DiscourseGraph
from berofel.services.bce.engine import Analysis, Decision, Segment
from berofel.services.bce.visual_events import Span
from berofel.services.sequence_duration import (
    _overlapping_opportunities, apply_sequence_cuts, apply_sequence_edits, plan_sequence_duration,
)
from berofel.services.silence_policy import SilenceSettings


def silence(clip,a,b):
    return CutCandidate(clip.id,a,b,'Pausa',(),95,'silence','silence')


class SequenceDurationTests(unittest.TestCase):
    def test_opportunities_match_each_overlapping_cut_in_review_order(self):
        cuts = (Span(100, 200), Span(300, 400), Span(500, 600))
        wide = (Span(150, 550), "linked", "first")
        narrow = (Span(330, 380), "video", "second")
        touching = (Span(200, 300), "video", "touching")
        after = (Span(600, 700), "video", "after")
        actual = list(_overlapping_opportunities(
            cuts, (wide, narrow, touching, after), lambda: None,
        ))
        self.assertEqual(actual, [
            (cuts[0], [wide]),
            (cuts[1], [wide, narrow]),
            (cuts[2], [wide]),
        ])

    def test_mixed_plan_counts_time_lapse_and_filler_in_one_av_transaction(self):
        project=Project(fps=25)
        video=project.add_clip(Clip('same.mp4',0,18,track_id=project.tracks[0].id,group_id='pair'))
        project.add_clip(Clip('same.mp4',0,18,track_id=project.tracks[1].id,kind='audio',group_id='pair'))
        caption=project.add_clip(Clip('',0,1,kind='text',timeline_start=17,
                                      track_id=project.tracks[2].id,text='Fim'))
        marker=project.add_marker(15.,'Depois')
        candidates=[silence(video,2.,4.),
                    CutCandidate(video.id,6.,10.,'Atividade sem fala',(),95,'speedup','activity',speed=2.),
                    CutCandidate(video.id,12.4,12.8,'Vício claro',(),80,'filler','filler')]
        plan=plan_sequence_duration(project,[video],EditPlan(EditOptions(),candidates),13.6,
                                    silence_settings=SilenceSettings(True,True))
        stats=plan.stats['duration_preview']
        self.assertEqual((stats['estimated_ms'],stats['timelapse_savings_ms'],
                          stats['filler_savings_ms']),(13600,2000,400))
        choices=[item.as_finding('Duração') for item in plan.candidates]
        self.assertEqual([item['type'] for item in choices],['silencio','speedup','filler'])
        self.assertFalse(any(item['requires_individual_review'] for item in choices))
        self.assertEqual([(item['source_module'],item['saved_ms']) for item in stats['actions']],
                         [('silence',2000),('speedup',2000),('filler',400)])
        ids,result=apply_sequence_edits(project,choices)
        self.assertTrue(ids)
        self.assertEqual(len(result['applied']),1)
        self.assertAlmostEqual(project.duration,13.6)
        self.assertAlmostEqual(caption.timeline_start,12.6)
        self.assertAlmostEqual(marker['time'],10.6)
        def av(kind):
            return [(c.start,c.end,c.timeline_start,c.speed) for c in project.clips if c.kind==kind]
        self.assertEqual(av('video'),av('audio'))
        self.assertIn((6.,10.,4.,2.),av('video'))

    def test_silence_settings_are_resolved_before_estimating(self):
        project=Project(fps=25)
        video=project.add_clip(Clip('same.mp4',0,12,track_id=project.tracks[0].id))
        activity=CutCandidate(video.id,4.,8.,'Atividade sem fala',(),95,'speedup','activity',speed=2.)
        for settings,expected,kind in ((SilenceSettings(False,True),12000,()),
                                      (SilenceSettings(True,False),8000,('silencio',)),
                                      (SilenceSettings(True,True),10000,('speedup',))):
            with self.subTest(settings=settings):
                plan=plan_sequence_duration(project,[video],EditPlan(EditOptions(),[activity]),8.,
                                            silence_settings=settings)
                self.assertEqual(plan.stats['duration_preview']['estimated_ms'],expected)
                self.assertEqual(tuple(c.as_finding('Duração')['type'] for c in plan.candidates),kind)
        untouched=plan_sequence_duration(project,[video],EditPlan(EditOptions(),[activity]),12.,
                                         silence_settings=SilenceSettings(True,True))
        self.assertFalse(untouched.candidates)

    def test_plan_maps_speed_and_offsets_then_keeps_linked_channels_and_later_title_aligned(self):
        project=Project(fps=25)
        video=project.add_clip(Clip('same.mp4',10,26,kind='video',speed=2,
                                    track_id=project.tracks[0].id,group_id='pair'))
        project.add_clip(Clip('same.mp4',10,26,kind='audio',speed=2,
                              track_id=project.tracks[1].id,group_id='pair'))
        caption=project.add_clip(Clip('',0,2,kind='text',timeline_start=8,
                                      track_id=project.tracks[2].id,text='Fim'))
        plan=EditPlan(EditOptions(),[silence(video,4,10)])
        plan_sequence_duration(project,[video],plan,7)
        self.assertEqual(plan.stats['duration_preview']['estimated_ms'],7000)
        found,=plan.candidates
        self.assertEqual((found.start,found.end),(4.,10.))
        apply_sequence_cuts(project,[found.as_finding('Pausa')])
        self.assertAlmostEqual(project.duration,7.)
        self.assertAlmostEqual(caption.timeline_start,5.)
        tracks=[[(c.start,c.end,c.timeline_start) for c in project.clips if c.kind==kind]
                for kind in ('audio','video')]
        self.assertEqual(*tracks)

    def test_unselected_overlay_partitions_opportunity(self):
        project=Project(fps=25)
        video=project.add_clip(Clip('a.mp4',0,10,track_id=project.tracks[0].id))
        overlay=project.add_clip(Clip('',0,1,kind='text',timeline_start=4,
                                       track_id=project.tracks[1].id,text='Manter'))
        plan=EditPlan(EditOptions(),[silence(video,2,8)])
        plan_sequence_duration(project,[video],plan,5)
        self.assertEqual([(c.start,c.end) for c in plan.candidates],[(2.,4.),(5.,8.)])
        apply_sequence_cuts(project,[item.as_finding('Pausa') for item in plan.candidates])
        self.assertAlmostEqual(project.duration,5.)
        self.assertAlmostEqual(overlay.timeline_start,2.)

    def test_ripple_preserves_caption_anchor_on_a_later_split_clip(self):
        project = Project(fps=25)
        track = project.tracks[0].id
        first = project.add_clip(Clip('a.mp4', 0, 10, track_id=track))
        second = project.add_clip(Clip('b.mp4', 30, 40, timeline_start=10, track_id=track))
        project.add_clip(Clip('', 0, 1, kind='text', text='Continuação', timeline_start=14.5,
                              track_id=project.tracks[2].id, generated_by='auto_caption',
                              caption_anchor_clip_id=second.id, caption_source_start=34.5,
                              caption_source_end=35.5, caption_generated_text='Continuação'))
        apply_sequence_cuts(project, [
            dict(clip_id=first.id, a=2., b=4.),
            dict(clip_id=second.id, a=2., b=3.),
        ])
        caption, = [clip for clip in project.clips if clip.kind == 'text']
        anchor = project.clip(caption.caption_anchor_clip_id)
        self.assertEqual((anchor.source, anchor.start), ('b.mp4', 33.))
        self.assertAlmostEqual(caption.timeline_start, 11.5)
        self.assertAlmostEqual(caption.duration, 1.)
        self.assertEqual(caption.text, 'Continuação')

    def test_lock_after_cut_prevents_naming_an_illusory_saving(self):
        project=Project(fps=25)
        video=project.add_clip(Clip('a.mp4',0,10,track_id=project.tracks[0].id))
        locked=project.tracks[1]
        project.add_clip(Clip('',0,2,kind='text',timeline_start=10,track_id=locked.id,text='Fim'))
        locked.locked=True
        plan=EditPlan(EditOptions(),[silence(video,2,8)])
        plan_sequence_duration(project,[video],plan,6)
        self.assertFalse(plan.candidates)
        self.assertEqual(plan.stats['duration_preview']['estimated_ms'],12000)

    def test_review_is_specific_to_one_speech_unit(self):
        project=Project(fps=25)
        video=project.add_clip(Clip('a.mp4',0,10,track_id=project.tracks[0].id))
        decisions=tuple(Decision(Segment(a,b,text),0,30,'revisar',(),())
                        for a,b,text in ((2000,4000,'primeiro trecho'),(6000,8000,'segundo trecho')))
        analysis=Analysis(decisions,DiscourseGraph(((),()),()),review_units=(0,1))
        first,second=[CutCandidate(video.id,a,b,'Revisar',(),60,'context',
                                    f'bce:{video.id}:{a*1000}:{b*1000}',(),True)
                      for a,b in ((2,4),(6,8))]
        for approvals,expected in (((),[]),((first.id,),[(2.,4.)])):
            plan=EditPlan(EditOptions(),[first,second],
                stats={'bce_review':{video.id:{'units':[(2000,4000,True),(6000,8000,True)]}}},
                context_analyses={video.id:analysis})
            plan_sequence_duration(project,[video],plan,6,approved_ids=approvals)
            self.assertEqual([(c.start,c.end) for c in plan.candidates],expected)
            if expected:
                self.assertEqual(plan.stats['duration_approved_units'],{plan.candidates[0].id:0})
                self.assertTrue(plan.candidates[0].requires_individual_review)
