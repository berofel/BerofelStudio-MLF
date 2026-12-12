import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
import math
import struct
import wave

from berofel.core.project import Clip, Project
from berofel.core.motion import value_at
from berofel.services.bce.voice_director import (Action, Anchor, Cue, Occurrence, Preset, approve,
    mark_manual, occurrence_records, propose_manual, propose_voice)
from berofel.services.bce.visual_events import Span
from berofel.services.context_review import project_edit_fingerprint
from berofel.services.director_timeline import (TIMELINE_ANCHOR, adjust_director_protection,
    apply_occurrences, director_preview_position, import_asset, occurrence_timeline_span,
    preset_from_record, previous_director_context, protection_for_clips, reanchor_director_assets, reconcile_director,
    refresh_saved_proposal, restore_director_discard, saved_occurrences, voice_proposals)
from berofel.services.export_multitrack import export_audio_wav
from berofel.services.preview_pipeline import crop_project
from berofel.services.sequence_duration import apply_sequence_cuts


def _tone(path):
    samples=[round(6000*math.sin(index*2*math.pi/50)) for index in range(192000)]
    with wave.open(str(path),'wb') as out:
        out.setparams((1,2,48000,0,'NONE','not compressed'))
        out.writeframes(struct.pack(f'<{len(samples)}h',*samples))


def _rms(path,at):
    with wave.open(str(path),'rb') as src:
        rate=src.getframerate()
        src.setpos(round(rate*at))
        data=src.readframes(rate//10)
    values=[sample for sample, in struct.iter_unpack('<h',data)]
    return math.sqrt(sum(value**2 for value in values)/len(values))


class DirectorIntegrationTests(unittest.TestCase):
    def test_approved_preview_is_rejected_after_canvas_or_coverage_changes(self):
        original = Project()
        track = original.tracks[0].id
        clip = original.add_clip(Clip('source.mp4', 0, 8, track_id=track))
        span = Span(1000, 3000)
        preset = Preset('scene', 1, (), (Action('mark', 'marcador', track, 'Cena'),))
        proposal = propose_manual(preset, Anchor(clip.id, track, span), span,
                                  project_edit_fingerprint(original), 'manual-scene')
        accepted = approve(Occurrence(proposal), ('mark',))
        changes = (
            ('width', 720),
            ('height', 1280),
            ('ai_coverage', [{'source_start': 0., 'source_end': 4.}]),
            ('timelapse_enabled', True),
        )
        for field, value in changes:
            with self.subTest(field=field):
                project = deepcopy(original)
                setattr(project, field, value)
                state = project_edit_fingerprint(project)
                with self.assertRaisesRegex(ValueError, 'outra versão da timeline'):
                    apply_occurrences(project, (accepted,))
                self.assertEqual(project_edit_fingerprint(project), state)
                self.assertFalse(project.markers)
                self.assertFalse(saved_occurrences(project))

    def test_retrospective_question_and_reply_can_use_cached_contiguous_source(self):
        project=Project(fps=25)
        track=project.tracks[1].id
        original=project.add_clip(Clip('source.wav',0,14,kind='audio',track_id=track))
        project.split(original.id,6.)
        right=next(c for c in project.clips if c.start==6.)
        preset=Preset('scene',1,('cena triste',),(Action('mark','marcador',track),))
        previous=[]
        for start,phrase in ((3.2,('Onde','fica','a','espada?')),(4.8,('Fica','na','gaveta.'))):
            previous.extend(dict(text=word,source_start=start+i*.2,source_end=start+i*.2+.16)
                            for i,word in enumerate(phrase))
        current=[dict(text='Cena',source_start=9.,source_end=9.28),
                 dict(text='triste.',source_start=9.28,source_end=9.6)]
        pulled=[]
        def cached(clip):
            pulled.append(clip.id)
            return previous
        scope,context=previous_director_context(right,project.clips,cached,preset.lookback_ms)
        self.assertEqual(len(pulled),1)
        proposal,=voice_proposals(right,(preset,),current,project_edit_fingerprint(project),
                                  lookback_scope=scope,previous_words=context)
        self.assertEqual(proposal.interval,Span(3200,9000))
        self.assertIn('falas temporizadas',proposal.note)
        result=apply_occurrences(project,(approve(Occurrence(proposal),('mark',)),))
        self.assertEqual(result.markers[0]['time'],3.2)
        repeated=project.add_clip(Clip('source.wav',6.,14.,kind='audio',track_id=track,timeline_start=14.))
        scope,extra=previous_director_context(repeated,project.clips,cached,preset.lookback_ms)
        self.assertEqual((scope,extra),(Span(6000,14000),()))

    def test_approximate_trigger_never_drops_negation(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('voice.wav',0,12,kind='audio',track_id=project.tracks[1].id))
        preset=Preset('negation',1,('abre a janela',),(Action('mark','marcador',clip.track_id),),
                      anchor='no_comando')
        words=[dict(text=word,source_start=i*.3,source_end=i*.3+.2)
               for i,word in enumerate(('Não','abre','a','janela.'))]
        self.assertFalse(voice_proposals(clip,(preset,),words,project_edit_fingerprint(project)))

    def test_longest_prefixed_command_uses_only_its_own_word_times(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('voice.wav',0,12,kind='audio',track_id=project.tracks[1].id))
        action=Action('mark','marcador',clip.track_id)
        short=Preset('short',1,('cena',),(action,),prefix='ei berofel',anchor='no_comando')
        long=Preset('long',1,('cena triste',),(action,),prefix='ei berofel',anchor='no_comando')
        spoken=('Ei,','Berofél,','cena;','triste,','continuando','a','história.')
        words=[dict(text=word,source_start=2+i*.2,source_end=2+i*.2+.16)
               for i,word in enumerate(spoken)]
        found,=voice_proposals(clip,(short,long),words,project_edit_fingerprint(project))
        self.assertEqual(found.preset_id,'long')
        self.assertEqual(found.anchor.span,Span(2000,2760))
        self.assertIn('Fala: Ei, Berofél, cena; triste,',found.note)
        self.assertFalse(found.isolated_cue)

    def test_reported_command_and_ordinary_unprefixed_dialogue_do_not_trigger(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('voice.wav',0,12,kind='audio',track_id=project.tracks[1].id))
        action=Action('mark','marcador',clip.track_id)
        presets=(Preset('prefixed',1,('cena triste',),(action,),prefix='ei berofel',anchor='no_comando'),
                 Preset('brief',1,('diamante',),(action,),anchor='no_comando'))
        spoken=('Ela','disse:','Ei,','Berofel,','cena','triste.','Diamante,','neste','caso,','é','item.')
        words=[dict(text=word,source_start=2+i*.2,source_end=2+i*.2+.16)
               for i,word in enumerate(spoken)]
        self.assertEqual(voice_proposals(clip,presets,words,project_edit_fingerprint(project)),())

    def test_uncertain_trigger_preserves_literal_words_and_reconciles_exact_asr(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('voice.wav',0,12,kind='audio',track_id=project.tracks[1].id))
        preset=Preset('warm',1,('cena vermelha',),(Action('mark','marcador',clip.track_id),),
                      prefix='ei berofel',anchor='no_comando')
        spoken=('Ei,','Berofel,','cena','virmelha.')
        words=[dict(text=word,source_start=2+i*.2,source_end=2+i*.2+.16)
               for i,word in enumerate(spoken)]
        first,=voice_proposals(clip,(preset,),words,project_edit_fingerprint(project))
        self.assertIn('virmelha.',first.note)
        self.assertIn('incerto',first.note)
        self.assertFalse(first.isolated_cue)
        project.voice_director=occurrence_records((mark_manual(Occurrence(first),discard=True),))
        words[-1].update(text='vermelha.',source_end=2.8)
        fresh=voice_proposals(clip,(preset,),words,project_edit_fingerprint(project))
        revised,_=reconcile_director(project,fresh)
        self.assertEqual(len(revised),1)
        self.assertEqual((revised[0].proposal.id,revised[0].state),(first.id,'descartado'))

    def test_uncertain_ending_is_an_option_and_not_the_confirmed_cut_time(self):
        project=Project(fps=25)
        clip=project.add_clip(Clip('voice.wav',0,12,kind='audio',track_id=project.tracks[1].id))
        preset=Preset('lapso',1,('iniciar lapso',),
                      (Action('rate','velocidade',clip.track_id,speed=4),),
                      anchor='apos_comando',end_phrases=('encerrar lapso',),end_on_dialogue=True)
        words=[]
        for start,phrase in ((1.,('Iniciar','lapso.')),(4.,('Encerrrar','lapso.')),
                             (6.,('Retomamos','a','gravação.'))):
            words.extend(dict(text=word,source_start=start+i*.2,source_end=start+i*.2+.16)
                         for i,word in enumerate(phrase))
        found,=voice_proposals(clip,(preset,),words,project_edit_fingerprint(project))
        self.assertEqual(found.interval,Span(1360,6000))
        self.assertEqual(found.alternatives,(Span(1360,4000),))
        self.assertIn('Possível frase de término',found.note)

    def test_adjusted_protection_survives_ungroup_save_and_later_cut(self):
        project=Project(fps=25)
        source=project.add_clip(Clip('source.mp4',0,12,track_id=project.tracks[0].id))
        span=Span(2000,4000)
        preset=Preset('title',1,(),(Action('title','legenda',project.tracks[1].id,'Cena'),))
        proposal=propose_manual(preset,Anchor(source.id,source.track_id,Span(0,12000)),
                                span,project_edit_fingerprint(project),'tracked')
        edited=apply_occurrences(project,(approve(Occurrence(proposal),('title',)),))
        caption=next(c for c in edited.clips if c.kind=='text')
        edited.ungroup_clips({caption.id})
        edited.move_clip(caption.id,caption.track_id,6.)
        adjusted=adjust_director_protection(edited,saved_occurrences(edited)[0],from_group=True)
        occurrence,=saved_occurrences(adjusted)
        self.assertEqual(occurrence.state,'ajustado')
        self.assertEqual(occurrence.proposal.interval,span)
        self.assertEqual(occurrence.protection,Span(6000,8000))
        self.assertEqual(occurrence_timeline_span(adjusted,occurrence),(6.,8.))
        self.assertEqual(protection_for_clips(adjusted,adjusted.clips)[source.id],(Span(6000,8000),))
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'saved.berofel.json'
            adjusted.save(path)
            reopened=Project.load(path)
        before=deepcopy(reopened)
        reopened.cut_intervals(source.id,[(1.,2.)])
        reanchor_director_assets(before,reopened)
        self.assertEqual(reopened.clip(caption.id).timeline_start,5.)
        self.assertEqual(occurrence_timeline_span(reopened,saved_occurrences(reopened)[0]),(5.,7.))

    def test_restore_saved_discard_after_split_keeps_other_pending_occurrences(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        source=project.add_clip(Clip('source.mp4',0,12,track_id=track))
        preset=Preset('mark',1,('diamante',),(Action('mark','marcador',track),),anchor='no_comando')
        words=[{'text':'Diamante.','source_start':t,'source_end':t+.5} for t in (3.,8.)]
        pending,to_discard=voice_proposals(source,(preset,),words,project_edit_fingerprint(project))
        project.voice_director=occurrence_records((Occurrence(pending),
                                                  mark_manual(Occurrence(to_discard),discard=True)))
        project.split(source.id,6.)
        restored=restore_director_discard(project,saved_occurrences(project)[1])
        records={item.proposal.id:item for item in saved_occurrences(restored)}
        self.assertEqual(records[to_discard.id].state,'em_revisao')
        fresh=refresh_saved_proposal(restored,records[to_discard.id])
        self.assertEqual(director_preview_position(restored,fresh,8.),8.)
        reconciled,_=reconcile_director(restored,(fresh,),preserve_pending=True)
        self.assertEqual({item.proposal.id for item in reconciled},{pending.id,to_discard.id})
        self.assertEqual(saved_occurrences(project)[1].state,'descartado')

    def test_timeline_only_effect_protection_moves_with_accepted_ripple(self):
        project=Project(fps=25)
        source=project.add_clip(Clip('source.mp4',0,24,track_id=project.tracks[0].id,speed=2))
        lane=project.tracks[1].id
        span=Span(6000,8000)
        preset=Preset('title',1,(),(Action('title','legenda',lane,'Cena'),))
        proposal=propose_manual(preset,Anchor(TIMELINE_ANCHOR,lane,Span(0,12000)),
                                span,project_edit_fingerprint(project),'absolute')
        edited=apply_occurrences(project,(approve(Occurrence(proposal),('title',)),))
        self.assertEqual(protection_for_clips(edited,edited.clips)[source.id],(Span(12000,16000),))
        before=deepcopy(edited)
        apply_sequence_cuts(edited,[{'clip_id':source.id,'a':4.,'b':8.}])
        reanchor_director_assets(before,edited)
        occurrence,=saved_occurrences(edited)
        self.assertEqual(occurrence.protection,Span(4000,6000))
        self.assertEqual(occurrence_timeline_span(edited,occurrence),(4.,6.))
        piece=next(c for c in edited.clips if c.kind=='video' and c.start==8.)
        self.assertEqual(protection_for_clips(edited,[piece])[piece.id],(Span(12000,16000),))

    def test_duck_music_uses_cached_speech_and_renders_its_editable_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=root/'speech.wav'
            _tone(source)
            project=Project(fps=25)
            track=project.tracks[1].id
            reference=project.add_clip(Clip(str(source),0,4,kind='audio',track_id=track,volume=0.))
            project.transcripts=[{'source':str(source.resolve()),'source_start':1.,'source_end':2.}]
            interval=Span(0,4000)
            preset=Preset('mix',1,(),(Action('music','musica',project.tracks[2].id,
                                             str(source),duck_gain=.25),))
            proposal=propose_manual(preset,Anchor(reference.id,track,interval),interval,
                                    project_edit_fingerprint(project),'duck')
            result=apply_occurrences(project,(approve(Occurrence(proposal),('music',)),))
            music=next(c for c in result.clips if c.group_id==proposal.id)
            self.assertEqual(value_at(music,'volume',1.3),.25)
            self.assertEqual(value_at(music,'volume',2.3),1.)
            path=root/'mix.wav'
            export_audio_wav(result,str(path),pcm='pcm_s16le')
            self.assertAlmostEqual(_rms(path,1.3)/_rms(path,.3),.25,delta=.015)

    def test_isolated_command_is_muted_in_export_without_touching_volume_curve(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=root/'speech.wav'
            _tone(source)
            project=Project(fps=25)
            track=project.tracks[1].id
            clip=project.add_clip(Clip(str(source),0,4,kind='audio',track_id=track,
                keyframes={'volume':[{'t':0.,'value':.7},{'t':4.,'value':.7}]}))
            preset=Preset('anchor',1,('diamante',),(
                Action('mute','ocultar_comando',track),),anchor='no_comando')
            words=[{'text':'Diamante.','source_start':1.,'source_end':2.}]
            proposal,=voice_proposals(clip,(preset,),words,project_edit_fingerprint(project))
            result=apply_occurrences(project,(approve(Occurrence(proposal),('mute',)),))
            self.assertEqual(result.clip(clip.id).keyframes['volume'],clip.keyframes['volume'])
            self.assertNotIn('director_mute',clip.keyframes)
            saved=root/'saved.berofel.json'
            result.save(saved)
            reopened=Project.load(saved)
            out=root/'mute.wav'
            export_audio_wav(reopened,str(out),pcm='pcm_s16le')
            self.assertGreater(_rms(out,.3),1000)
            self.assertLess(_rms(out,1.3),1.)
            self.assertAlmostEqual(_rms(out,2.3)/_rms(out,.3),1.,delta=.02)
            preview,_=crop_project(reopened,1.2,1.3)
            chunk=root/'preview.wav'
            export_audio_wav(preview,str(chunk),pcm='pcm_s16le')
            self.assertLess(_rms(chunk,.2),1.)
            self.assertAlmostEqual(_rms(chunk,1.1),_rms(out,2.3),delta=2.)

    def test_caption_style_is_applied_before_reveal_to_editable_timeline_text(self):
        project=Project()
        track,captions,locked=project.tracks[:3]
        clip=project.add_clip(Clip('source.mp4',0,6,track_id=track.id))
        title=project.add_clip(Clip('',0,2,track_id=captions.id,timeline_start=1.,
                                   kind='text',text='Edição'))
        other=project.add_clip(Clip('',0,2,track_id=locked.id,timeline_start=1.,
                                   kind='text',text='Intacto'))
        crossing=project.add_clip(Clip('',0,2,track_id=captions.id,timeline_start=2.,
                                       kind='text',text='Fora do intervalo'))
        locked.locked=True
        span=Span(1000,3000)
        preset=Preset('caption',1,(),(
            Action('style','estilo_legenda',captions.id,'Shorts'),
            Action('reveal','animacao',captions.id,'letter')))
        proposal=propose_manual(preset,Anchor(clip.id,track.id,span),span,
                                project_edit_fingerprint(project),'styled')
        result=apply_occurrences(project,(approve(Occurrence(proposal),('style','reveal')),))
        self.assertEqual((result.clip(title.id).font_color,result.clip(title.id).caption_reveal),
                         ('#FFD166','letter'))
        self.assertEqual(result.clip(other.id).as_dict(),other.as_dict())
        self.assertEqual(result.clip(crossing.id).as_dict(),crossing.as_dict())

    def test_overlapping_dialogue_prevents_command_mute(self):
        project=Project()
        track=project.tracks[1].id
        clip=project.add_clip(Clip('speech.wav',0,4,kind='audio',track_id=track))
        preset=Preset('overlap',1,('diamante',),(
            Action('mark','marcador',track),Action('mute','ocultar_comando',track)),
            anchor='no_comando')
        proposal,=propose_voice((preset,),(Cue('command',Span(1000,2000),'Diamante'),
                                          Cue('dialogue',Span(1800,3200),'O que aconteceu?')),
                                clip_id=clip.id,source_track_id=track,scope=Span(0,4000),
                                revision=project_edit_fingerprint(project))
        self.assertFalse(proposal.isolated_cue)
        with self.assertRaisesRegex(ValueError,'comando isolado'):
            apply_occurrences(project,(approve(Occurrence(proposal),('mark','mute')),))
        self.assertEqual(project.markers,[])
        self.assertEqual(clip.keyframes,{})

    def test_new_recognized_words_build_anchored_caption_in_trimmed_source(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        clip=project.add_clip(Clip('source.mp4',10,26,track_id=track,speed=2))
        span=Span(14000,18000)
        preset=Preset('local-caption',1,(),(Action('caption','legenda',track),
                                           Action('animation','animacao',track,'word')))
        proposal=propose_manual(preset,Anchor(clip.id,track,span),span,
                                 project_edit_fingerprint(project),'words')
        words=[{'text':'Edição', 'source_start':14.4, 'source_end':15.0},
               {'text':'local', 'source_start':15.2, 'source_end':16.8}]
        result=apply_occurrences(project,(approve(Occurrence(proposal),('caption','animation')),),
                                 recognized_words=words)
        caption=next(c for c in result.clips if c.kind=='text')
        self.assertAlmostEqual(caption.timeline_start,2.2)
        self.assertAlmostEqual(caption.timeline_end,3.4)
        self.assertEqual((caption.caption_source_start,caption.caption_source_end),(14.4,16.8))
        self.assertEqual(caption.caption_words,words)
        self.assertEqual(caption.caption_reveal,'word')
        self.assertEqual(project.transcripts,[])

    def test_approved_action_only_is_applied_and_survives_reload(self):
        project=Project()
        track=project.tracks[0].id
        clip=project.add_clip(Clip('source.mp4',0,6,track_id=track))
        preset=Preset('scene',1,(),
            (Action('mark','marcador',track,'Cena'),Action('cut','remover',track)))
        interval=Span(1000,3000)
        proposal=propose_manual(preset,Anchor(clip.id,track,interval),interval,
                                project_edit_fingerprint(project),'manual-1')
        result=apply_occurrences(project,(approve(Occurrence(proposal),('mark',)),))
        self.assertFalse(project.markers)
        self.assertEqual(result.duration,6)
        self.assertEqual(result.markers[0]['time'],1)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'test.berofel.json'
            result.save(path)
            restored=Project.load(path)
        self.assertEqual(saved_occurrences(restored)[0].approved_actions,{'mark'})
        self.assertIn(interval,protection_for_clips(restored,restored.clips)[clip.id])

    def test_manual_asset_remains_after_original_is_moved(self):
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            original=folder/'original.mp4'
            original.write_bytes(b'asset editor')
            stored=import_asset(original,folder/'profile')
            original.rename(folder/'renamed.mp4')
            self.assertEqual(Path(stored).read_bytes(),b'asset editor')

    def test_cached_words_time_lapse_ends_on_dialogue_and_remains_protected(self):
        project=Project(fps=30)
        track=project.tracks[0].id
        clip=project.add_clip(Clip('source.mp4',0,10,track_id=track))
        preset=Preset('speed',1,('avançar',),(Action('rate','velocidade',track,speed=4),),
                      anchor='apos_comando',end_on_dialogue=True)
        words=[{'text':'Avançar.','source_start':1.,'source_end':2.},
               {'text':'Voltei.','source_start':6.,'source_end':7.}]
        proposal,=voice_proposals(clip,(preset,),words,project_edit_fingerprint(project))
        self.assertEqual(proposal.interval,Span(2000,6000))
        edited=apply_occurrences(project,(approve(Occurrence(proposal),('rate',)),))
        accelerated=next(c for c in edited.clips if c.speed==4)
        self.assertEqual((accelerated.start,accelerated.end),(2.,6.))
        self.assertIn(proposal.interval,protection_for_clips(edited,edited.clips)[accelerated.id])

    def test_speed_and_title_use_the_resulting_timeline_in_one_transaction(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        clip=project.add_clip(Clip('source.mp4',0,10,track_id=track))
        preset=Preset('combined',1,(),(
            Action('title','legenda',project.tracks[1].id,'Cena'),
            Action('rate','velocidade',track,speed=4),
        ))
        span=Span(2000,6000)
        proposal=propose_manual(preset,Anchor(clip.id,track,span),span,
                                project_edit_fingerprint(project),'mixed')
        updated=apply_occurrences(project,(approve(Occurrence(proposal),('title','rate')),))
        caption=next(c for c in updated.clips if c.kind=='text')
        self.assertEqual((caption.timeline_start,caption.timeline_end),(2.,3.))
        self.assertEqual(project.duration,10.)
        self.assertEqual(saved_occurrences(updated)[0].approved_actions,{'title','rate'})

    def test_combined_removal_and_speed_remap_title_after_ripple(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        audio=project.tracks[1].id
        clip=project.add_clip(Clip('source.mp4',0,12,track_id=track,group_id='pair'))
        project.add_clip(Clip('source.mp4',0,12,track_id=audio,kind='audio',group_id='pair'))
        marker=project.add_marker(10.,'depois')
        preset=Preset('mixed',1,(),(
            Action('title','legenda',project.tracks[2].id,'Cena'),
            Action('remove','remover',track,edit_start_ms=1000,edit_end_ms=3000,close_gap=True),
            Action('speed','velocidade',track,speed=4,edit_start_ms=5000,edit_end_ms=9000),
            Action('transition','transicao',track,'dissolve',edit_start_ms=4000,edit_end_ms=4500),
        ))
        span=Span(1000,11000)
        proposal=propose_manual(preset,Anchor(clip.id,track,span),span,
                                project_edit_fingerprint(project),'mixed-edits')
        updated=apply_occurrences(project,(approve(Occurrence(proposal),
                                                  ('title','remove','speed','transition')),))
        caption=next(c for c in updated.clips if c.kind=='text')
        self.assertEqual((caption.timeline_start,caption.timeline_end),(1.,6.))
        self.assertEqual(updated.duration,7.)
        self.assertEqual(next(m['time'] for m in updated.markers if m['id']==marker['id']),5.)
        def av(kind):
            return sorted((c.start,c.end,c.timeline_start,c.speed) for c in updated.clips if c.kind==kind)
        self.assertEqual(av('video'),av('audio'))
        self.assertIn((6.,10.,4.,4.),av('video'))
        placement,=[c.placed_transition for c in updated.clips if c.placed_transition]
        self.assertAlmostEqual(placement['cut_time'],3.)
        self.assertGreater(placement['duration'],0.)
        self.assertEqual(project.duration,12.)
        self.assertEqual(project.markers[0]['time'],10.)

    def test_combined_conflicting_actions_never_mutate_the_project(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        clip=project.add_clip(Clip('source.mp4',0,12,track_id=track))
        preset=Preset('conflict',1,(),(
            Action('speed','velocidade',track,speed=4,edit_start_ms=5000),
            Action('remove','remover',track,edit_start_ms=1000,edit_end_ms=6000,close_gap=True),
        ))
        span=Span(1000,11000)
        proposal=propose_manual(preset,Anchor(clip.id,track,span),span,
                                project_edit_fingerprint(project),'bad-edits')
        with self.assertRaisesRegex(ValueError,'sobrepostas'):
            apply_occurrences(project,(approve(Occurrence(proposal),('remove','speed')),))
        self.assertEqual(project.clips,[clip])
        self.assertEqual(project.voice_director,{})

    def test_explicit_keep_gap_preserves_positions_of_linked_tracks(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        audio=project.tracks[1].id
        clip=project.add_clip(Clip('source.mp4',0,12,track_id=track,group_id='pair'))
        project.add_clip(Clip('source.mp4',0,12,track_id=audio,kind='audio',group_id='pair'))
        preset=Preset('gap',1,(),(Action('remove','remover',track,edit_start_ms=500,
                                        edit_end_ms=2500,close_gap=False),))
        span=Span(1500,4500)
        proposal=propose_manual(preset,Anchor(clip.id,track,span),span,
                                project_edit_fingerprint(project),'keep-gap')
        updated=apply_occurrences(project,(approve(Occurrence(proposal),('remove',)),))
        for kind in ('video','audio'):
            clips=[c for c in updated.clips if c.kind==kind]
            self.assertEqual([(c.start,c.end,c.timeline_start) for c in clips],
                             [(0,2.,0.),(4.,12,4.)])
        self.assertEqual(updated.duration,12.)

    def test_named_destination_reuses_a_preset_in_a_different_project(self):
        first,second=Project(),Project()
        first_track=first.add_track('Direção')
        second_track=second.add_track('Direção')
        record={'preset':{'version':1,'phrases':[],
            'actions':[{'id':'title','kind':'legenda','asset_id':'Cena','target_track_name':'Direção'}]}}
        preset=preset_from_record('portable',record,first.tracks[0].id,tracks=first.tracks)
        self.assertEqual(preset.actions[0].track_id,first_track.id)
        preset=preset_from_record('portable',record,second.tracks[0].id,tracks=second.tracks)
        self.assertEqual(preset.actions[0].track_id,second_track.id)
        self.assertTrue(preset.actions[0].explicit_track)
        second.add_track('Direção')
        with self.assertRaisesRegex(ValueError,'precisa existir uma vez'):
            preset_from_record('portable',record,second.tracks[0].id,tracks=second.tracks)

    def test_speed_changes_only_the_reviewed_instance_of_a_reused_source(self):
        project=Project(fps=25)
        track=project.tracks[0].id
        first=project.add_clip(Clip('same.mp4',0,10,track_id=track))
        repeated=project.add_clip(Clip('same.mp4',0,10,track_id=track,timeline_start=10.))
        span=Span(2000,6000)
        preset=Preset('speed',1,(),(Action('speed','velocidade',track,speed=4),))
        proposal=propose_manual(preset,Anchor(repeated.id,track,span),span,
                                project_edit_fingerprint(project),'repeated')
        result=apply_occurrences(project,(approve(Occurrence(proposal),('speed',)),))
        self.assertEqual(result.clip(first.id).as_dict(),first.as_dict())
        changed,=[c for c in result.clips if c.speed==4]
        self.assertEqual(changed.director_source_id,repeated.id)
        self.assertAlmostEqual(result.duration,17.)

    def test_discard_is_reconciled_after_split_and_small_timestamp_change(self):
        project=Project()
        track=project.tracks[0].id
        source=project.add_clip(Clip('source.mp4',0,10,track_id=track))
        preset=Preset('mark',1,('diamante',),(Action('mark','marcador',track),),anchor='no_comando')
        words=[{'text':'Diamante.','source_start':7.,'source_end':7.5}]
        first,=voice_proposals(source,(preset,),words,project_edit_fingerprint(project))
        project.voice_director=occurrence_records((mark_manual(Occurrence(first),discard=True),))
        project.split(source.id,4.)
        remaining=next(c for c in project.clips if c.start==4.)
        corrected=[dict(words[0],source_start=7.1,source_end=7.55)]
        fresh=voice_proposals(remaining,(preset,),corrected,project_edit_fingerprint(project))
        revised,_=reconcile_director(project,fresh)
        self.assertEqual(len(revised),1)
        self.assertEqual((revised[0].state,revised[0].proposal.id),('descartado',first.id))

    def test_following_source_after_cut_keeps_manually_shifted_effect_offset(self):
        project=Project()
        track=project.tracks[0].id
        source=project.add_clip(Clip('source.mp4',0,10,track_id=track))
        preset=Preset('scene',1,(),(Action('title','legenda',project.tracks[1].id,'Cena'),))
        interval=Span(6000,8000)
        proposal=propose_manual(preset,Anchor(source.id,track,interval,source.id),interval,
                                project_edit_fingerprint(project),'my-effect')
        edited=apply_occurrences(project,(approve(Occurrence(proposal),('title',)),))
        title=next(c for c in edited.clips if c.kind=='text')
        title.timeline_start+=.5
        before=deepcopy(edited)
        edited.cut_intervals(source.id,[(2.,4.)])
        reanchor_director_assets(before,edited)
        self.assertEqual(title.timeline_start,4.5)
        descendant=next(c for c in edited.clips if c.start==4.)
        self.assertIn(interval,protection_for_clips(edited,edited.clips)[descendant.id])
