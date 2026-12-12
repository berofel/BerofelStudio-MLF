"""Verifica a comparação de cortes sem inferir removidos a partir da duração."""
from copy import deepcopy
from unittest import TestCase

from berofel.core.project import Clip, Project
from berofel.services.bce.visual_events import Span
from scripts.medir_bce_projeto import compare_cut_coverage, reference_cuts


class ReferenceBenchmarkTests(TestCase):
    def test_reference_uses_original_clock_and_preserves_playback_speed(self):
        project=Project(fps=25)
        lane=project.tracks[0].id
        clip=project.add_clip(Clip('source.mp4',10,30,track_id=lane,speed=2,timeline_start=5))
        reference=deepcopy(project)
        reference.cut_intervals(clip.id,[(2.,4.)])
        cuts,matched,ignored=reference_cuts(project,reference)
        self.assertEqual(cuts,(Span(7000,9000),))
        self.assertEqual((matched,ignored),(2,0))
        self.assertEqual(project.duration,15.)

    def test_reference_does_not_guess_which_reused_instance_was_retained(self):
        project=Project()
        reference=Project()
        lane=project.tracks[0].id
        project.add_clip(Clip('source.mp4',0,8,track_id=lane))
        project.add_clip(Clip('source.mp4',0,8,track_id=lane,timeline_start=8.))
        reference.add_clip(Clip('source.mp4',0,8,track_id=reference.tracks[0].id))
        with self.assertRaisesRegex(ValueError,'instância original'):
            reference_cuts(project,reference)

    def test_comparison_counts_union_and_does_not_call_speedup_a_removal(self):
        expected=(Span(1000,2000),)
        operations=[
            dict(start_ms=1500,end_ms=2300,source_module='context'),
            dict(start_ms=1500,end_ms=2300,source_module='silence'),
            dict(start_ms=1100,end_ms=1400,source_module='speedup'),
        ]
        self.assertEqual(compare_cut_coverage(expected,operations),
                         dict(overlap_ms=500,extra_proposed_ms=300,reference_only_ms=500,
                              precision_by_time=.625,recall_by_time=.5))
