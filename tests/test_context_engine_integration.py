"""Contrato BCE com o cache Parakeet e a revisão não destrutiva do editor."""
from types import SimpleNamespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from berofel.core.project import Project, Clip
from berofel.services.context_review import (frame_checked_context_choices,
                                              project_edit_fingerprint,validate_bce_choices)

from berofel.services.automatic_cleanup import (
    EditOptions, _BCE_CACHE, _bce_context_candidates, _bce_review_evidence, analyze_automatic_cleanup)


def clip(name='selected', start=0., end=20.):
    return SimpleNamespace(id=name,title=name,start=start,end=end,
                           speed=1.,timeline_start=start,track_id='video',source='media.mp4')


def phrase(text,start):
    parts=text.split()
    return [{'text':word,'source_start':start+i*.25,'source_end':start+i*.25+.2,
             'probability':None} for i,word in enumerate(parts)]


class ContextIntegrationTests(unittest.TestCase):
    def setUp(self):
        _BCE_CACHE.clear()

    def test_review_evidence_keeps_unit_numbers_words_and_uncertainty(self):
        from berofel.services.bce.engine import Segment, analyze_with_graph
        analysis=analyze_with_graph([
            Segment(0,1200,'O programa travou de novo.',speaker='Bia',visual_clear=True),
            Segment(2000,3200,'Ótimo.',speaker='Bia',visual_clear=True),
            Segment(4000,5200,'A espada fica na gaveta.',speaker='Bia',visual_clear=True),
        ])
        notes=_bce_review_evidence(analysis)
        self.assertTrue(any('ironia possivel' in text and 'força heurística' in text and
                            'unidade 1 (0.00–1.20 s na fonte)' in text for text in notes[1]))
        self.assertTrue(any('Entidade “espada” em “espada”' in text for text in notes[2]))

    def test_cached_parakeet_words_reach_bce_without_transcription(self):
        item=clip()
        transcript=(phrase('A espada fica nesta mesa.',1.)+
                    phrase('A espada fica nesta mesa.',4.)+
                    phrase('Vamos explorar a dungeon.',8.))
        calls=[]
        def analyzer(clips,**kwargs):
            calls.append(kwargs['mode'])
            self.assertEqual(kwargs['mode'],'silence')
            return {'reports':[{'clip_id':item.id,'title':item.title,'words':[],
                                'speech':[],'suggestions':[]}],
                    'suggestions':[],'cache_hits':1,'cache_misses':0,'stages':[]}
        plan=analyze_automatic_cleanup([item],EditOptions(analyze_context=True),
            known_words={item.id:transcript},analyze=analyzer)
        self.assertEqual(calls,['silence'])
        self.assertEqual(plan.stats['transcription_calls'],0)
        self.assertTrue(any(c.id.startswith('bce:') and c.requires_individual_review
                            for c in plan.candidates))

    def test_adjacent_cached_neighbor_is_context_only(self):
        previous=clip('previous',0,3)
        current=clip('current',3,12)
        neighbor_words=phrase('A espada fica nesta mesa.',.5)
        current_words=(phrase('A espada fica nesta mesa.',4.)+
                       phrase('Vamos explorar a dungeon.',7.))
        candidates,_=_bce_context_candidates(current,{'words':current_words},[],
                         neighbors=((previous,neighbor_words),))
        self.assertTrue(any(c.id.startswith('bce:') for c in candidates))
        self.assertTrue(all(c.start>=0 and c.end<=current.end-current.start for c in candidates))

    def test_cache_key_changes_with_intensity_and_cancel_does_not_store(self):
        item=clip();report={'words':phrase('Uma frase completa aqui.',1.)}
        with patch('berofel.services.automatic_cleanup.analyze_context_units',
                   wraps=__import__('berofel.services.context_engine',fromlist=['analyze_with_graph']).analyze_with_graph) as spy:
            _bce_context_candidates(item,report,[],intensity='equilibrado')
            _bce_context_candidates(item,report,[],intensity='equilibrado')
            _bce_context_candidates(item,report,[],intensity='agressivo')
            self.assertEqual(spy.call_count,2)
        _BCE_CACHE.clear()
        class Cancel:
            def checkpoint(self):raise RuntimeError('cancelado')
        with self.assertRaisesRegex(RuntimeError,'cancelado'):
            _bce_context_candidates(item,report,[],control=Cancel())
        self.assertFalse(_BCE_CACHE)

    def test_frame_rounding_rejects_new_speech_overlap(self):
        project=Project(fps=10)
        item=Clip('source.mp4',0,3,track_id=project.tracks[0].id)
        project.clips.append(item)
        finding={'clip_id':item.id,'a':.16,'b':.86,'candidate_id':'bce:test'}
        words=lambda _clip:[{'source_start':.87,'source_end':1.1}]
        with self.assertRaisesRegex(ValueError,'fala fora'):
            frame_checked_context_choices(project,[finding],words)
        self.assertEqual((finding['a'],finding['b']),(.16,.86))

    def test_frame_rounding_for_silence_keeps_words_outside_the_pause(self):
        project=Project(fps=10)
        item=project.add_clip(Clip('source.mp4',0,3,track_id=project.tracks[0].id))
        finding={'clip_id':item.id,'a':.16,'b':.86,'candidate_id':'duration:test','type':'silencio'}
        words=lambda _clip:[{'source_start':.87,'source_end':1.1}]
        checked,=frame_checked_context_choices(project,[finding],words)
        self.assertEqual((checked['a'],checked['b']),(.2,.8))

    def test_project_revision_changes_when_timeline_changes(self):
        project=Project();initial=project_edit_fingerprint(project)
        project.clips.append(Clip('source.mp4',0,3,track_id=project.tracks[0].id))
        self.assertNotEqual(initial,project_edit_fingerprint(project))

    def test_automatic_pause_residuals_preserve_director_window(self):
        from berofel.services.bce.visual_events import Span
        item=clip()
        def analyzer(clips,**kwargs):
            return {'reports':[],'suggestions':[{'clip_id':item.id,'a':2,'b':16,
                     'type':'silencio'}]}
        plan=analyze_automatic_cleanup([item],EditOptions(remove_silences=True),
            analyze=analyzer,director_pins={item.id:(Span(5000,6500),)})
        self.assertEqual([(candidate.start,candidate.end) for candidate in plan.candidates],
                         [(2.,5.),(6.5,16.)])

    def test_review_approval_is_per_unit_and_does_not_release_strong_protection(self):
        project=Project()
        video=project.add_clip(Clip('source.mp4',0,8,track_id=project.tracks[0].id))
        guard={'clip_id':video.id,'_bce_review':{
            'units':[(1000,2000,True),(3000,4000,True)],'review':[0],
            'protected':[1],'timing':[],'edges':[]}}
        candidate={'clip_id':video.id,'a':1.,'b':2.,'requires_individual_review':True}
        with self.assertRaisesRegex(ValueError,'aprovação individual'):
            validate_bce_choices(project,[candidate],[guard])
        candidate['bce_unit']=0
        validate_bce_choices(project,[candidate],[guard])
        with self.assertRaisesRegex(ValueError,'protegida'):
            validate_bce_choices(project,[dict(candidate,a=3.,b=4.,bce_unit=1)],[guard])

    def test_duration_preview_excludes_visual_event_protected_by_the_prior_phrase(self):
        from berofel.services.bce.visual_events import Scan, Span, VisualEvent
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/'media.mp4'
            source.touch()
            item=clip(end=32.)
            item.source,item.kind=str(source),'video'
            transcript=(phrase('Vou mostrar o resultado.',.02)
                        +phrase('Esta foi a etapa.',31.02))
            def analyze(clips,**kwargs):
                return {'reports':[],'suggestions':[{'clip_id':item.id,'a':1.,'b':31.,
                                                   'type':'silencio'}]}
            scan=Scan(coverage=(Span(1000,31000),),
                      events=(VisualEvent(Span(2900,3200),'mudanca_na_regiao'),))
            with patch('berofel.services.automatic_cleanup._visual_scan',return_value=scan):
                plan=analyze_automatic_cleanup([item],EditOptions(
                    analyze_context=True,target_seconds=4.),known_words={item.id:transcript},
                    analyze=analyze)
            self.assertLess(plan.stats['duration_preview']['protected_minimum_ms'],5000)
            self.assertTrue(plan.candidates)
            self.assertTrue(all(candidate.end<=2.55 or candidate.start>=4.
                                for candidate in plan.candidates))

    def test_duration_groups_visual_windows_from_same_media_before_scanning(self):
        from berofel.services.bce.visual_events import Scan, Span
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/'media.mp4'
            source.touch()
            first=clip('first',0,10)
            second=clip('second',10,20)
            for item in (first,second):
                item.kind='video'
                item.source=str(source)
            def analyze(clips,**kwargs):
                return {'reports':[],'suggestions':[{'clip_id':item.id,'a':2,'b':4,'type':'silencio'}
                                                    for item in clips]}
            windows=(Span(2000,4000),Span(12000,14000))
            with patch('berofel.services.automatic_cleanup._visual_scan',
                       return_value=Scan(coverage=windows)) as scanner:
                plan=analyze_automatic_cleanup([first,second],EditOptions(
                    remove_silences=True,analyze_context=True),known_words={'first':[],'second':[]},
                    analyze=analyze,sequence_duration=True)
            scanner.assert_called_once()
            self.assertEqual(scanner.call_args.args[1],windows)
            self.assertEqual(plan.stats['visual_sources_checked'],1)
            self.assertEqual([(item.clip_id,item.start,item.end) for item in plan.candidates],
                             [('first',2.,4.),('second',2.,4.)])


if __name__=='__main__':unittest.main()
