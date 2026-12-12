from copy import deepcopy
from unittest import TestCase

from berofel.core.project import Clip, Project
from berofel.services.action_scope import ScopeSpec, resolve_scope
from berofel.services.automatic_cleanup import CutCandidate, EditOptions, EditPlan
from berofel.services.automatic_cleanup_apply import apply_automatic_cleanup_plan
from berofel.services.process_control import ProcessCancelled, ProcessControl
from berofel.services.silence_policy import SilenceSettings


def candidate(clip, a, b, module, *, review=False, identifier=None):
    return CutCandidate(clip.id, a, b, module, (), 90, module,
                        identifier or f'{module}:{a}:{b}', (), review)


class AutomaticCleanupApplyTests(TestCase):
    def test_union_of_cuts_and_only_surviving_speedups_with_linked_av(self):
        project = Project(fps=25)
        clip = project.add_clip(Clip('source.mp4', 0, 12, track_id=project.tracks[0].id, group_id='pair'))
        project.add_clip(Clip('source.mp4', 0, 12, track_id=project.tracks[1].id,
                              kind='audio', group_id='pair'))
        selected, targets = resolve_scope(project, ScopeSpec(mode='project'))
        self.assertEqual(len(selected), 1)
        plan = EditPlan(EditOptions(), [
            candidate(clip, 2, 4, 'filler'),
            candidate(clip, 3, 5, 'context', review=True),
            candidate(clip, 1, 7, 'speedup'),
        ])
        working = deepcopy(project)
        _, _, result = apply_automatic_cleanup_plan(
            project, working, targets, plan, SilenceSettings(True, True))
        self.assertEqual((result['cuts'], result['speedups'], result['speedups_skipped']), (1, 2, {}))
        self.assertAlmostEqual(result['cut_playback_sum_seconds'], 3.)
        self.assertAlmostEqual(result['speedup_saved_seconds'], 1.5)
        self.assertAlmostEqual(working.duration, 7.5)
        def parts(kind):
            return sorted((item.start, item.end, item.speed, item.timeline_start)
                          for item in working.clips if item.kind == kind)
        self.assertEqual(parts('audio'), parts('video'))
        self.assertEqual([(a,b) for a,b,s,_ in parts('video') if s==2], [(1.,2.), (5.,7.)])
        self.assertEqual(project.duration, 12.)

    def test_direct_review_authorization_honors_mandatory_and_scope(self):
        project = Project(fps=25)
        clip = project.add_clip(Clip('source.wav', 10, 20, kind='audio', track_id=project.tracks[0].id))
        _, targets = resolve_scope(project, ScopeSpec(mode='interval', in_time=2, out_time=8))
        guard = {'units': [(13000,14000,True),(16000,17000,True)],
                 'protected': [1], 'review': [0], 'edges': [], 'timing': []}
        plan = EditPlan(EditOptions(), [
            candidate(clip, 1, 2, 'context', review=True, identifier=f'bce:{clip.id}:13000:14000'),
            candidate(clip, 4, 5, 'context', review=True, identifier=f'bce:{clip.id}:16000:17000'),
            candidate(clip, 5.5, 12, 'silence'),
        ], stats={'bce_review': {clip.id: guard}})
        working = deepcopy(project)
        _, _, result = apply_automatic_cleanup_plan(
            project, working, targets, plan, SilenceSettings(True))
        self.assertEqual(result['cuts'], 2)
        self.assertEqual([(part.start, part.end) for part in working.clips],
                         [(10.,13.), (14.,17.5), (18.,20.)])
        self.assertEqual(sum(result['rejected'].values()), 1)

    def test_cancelled_plan_does_not_publish_changes(self):
        project = Project()
        clip = project.add_clip(Clip('source.wav', 0, 12, kind='audio', track_id=project.tracks[0].id))
        _, targets = resolve_scope(project, ScopeSpec(mode='project'))
        plan = EditPlan(EditOptions(), [candidate(clip, 2, 4, 'silence')])
        control = ProcessControl()
        control.cancel()
        working = deepcopy(project)
        with self.assertRaises(ProcessCancelled):
            apply_automatic_cleanup_plan(project, working, targets, plan, SilenceSettings(True), control)
        self.assertEqual(project, working)
