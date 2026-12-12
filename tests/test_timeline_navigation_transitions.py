import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from berofel.core.project import Clip, Project
from berofel.core.transition_placement import place_transition
from berofel.ui.timeline import TimelineView, allocate_lanes, ruler_label, ruler_step_ms


class TimelineNavigationTests(unittest.TestCase):
    def test_ruler_has_readable_intervals_for_minutes_seconds_and_milliseconds(self):
        steps = [ruler_step_ms(zoom, 80) for zoom in (.5, 20, 100, 5000)]
        self.assertEqual(steps,[300000,5000,1000,20])
        self.assertEqual(ruler_label(6420,20),'00:06.420')
        self.assertEqual(ruler_label(3600000,60000),'01:00:00')

    def test_empty_space_and_ruler_both_seek_after_vertical_scroll(self):
        app=QApplication.instance() or QApplication([])
        project=Project()
        for _ in range(8):
            project.add_track()
        view=TimelineView()
        view.resize(450,220)
        view.set_project(project)
        view.show()
        app.processEvents()
        try:
            view.verticalScrollBar().setValue(200)
            self.assertGreater(view.mapToScene(QPoint(0,0)).y(),36)
            received=[]
            view.seek_requested.connect(received.append)
            QTest.mouseClick(view.viewport(),Qt.MouseButton.LeftButton,pos=QPoint(105,12))
            QTest.mouseClick(view.viewport(),Qt.MouseButton.LeftButton,pos=QPoint(210,80))
            self.assertEqual(received,[5.,10.])
        finally:
            view.close()

    def test_dropped_transition_can_be_moved_and_roundtrips_without_changing_duration(self):
        project=Project()
        track=project.tracks[0].id
        project.add_clip(Clip('test.mp4',0,12,track_id=track))
        first=place_transition(project,track,4.,.5,'slide-up')
        self.assertEqual(project.duration,12.)
        self.assertEqual(project.clip(first).timeline_start,4.)
        self.assertEqual(allocate_lanes(project.clips)[1],1)
        target=place_transition(project,track,8.,.7,'slide-up',owner_id=first)
        self.assertEqual(project.duration,12.)
        self.assertAlmostEqual(project.clip(target).timeline_start,8.)
        self.assertEqual(sum(bool(c.placed_transition) for c in project.clips),1)
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'test.berofel.json'
            project.save(path)
            restored=Project.load(path)
        self.assertEqual(restored.clip(target).placed_transition,
                         project.clip(target).placed_transition)
