"""Local-reference transcription and PT-BR clone-conditioning safeguards."""
from __future__ import annotations

from array import array
from pathlib import Path
import struct
import tempfile
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import patch

from berofel.services.narration_service import (
    NarrationRequest, validate_clone_conditioning,
)


class CloneConditioningTests(unittest.TestCase):
    def _request(self, engine='qwen3-tts-local', language='portuguese', text='',
                 reviewed=False):
        return NarrationRequest(text='frase nova', voice='voice.wav',
                                engine=engine, language=language,
                                reference_text=text,
                                reference_text_reviewed=reviewed)

    def test_ptbr_original_requires_reference_transcript(self):
        with self.assertRaisesRegex(ValueError, 'transcrição exata'):
            validate_clone_conditioning(self._request())

    def test_ptbr_purec_is_allowed_as_explicit_xvector_path(self):
        validate_clone_conditioning(self._request(
            'qwen3-tts-purec-int8', text=''))
        validate_clone_conditioning(self._request(
            'qwen3-tts-purec-mixed', text=''))

    def test_ptbr_native_q4_remains_blocked_until_validated(self):
        with self.assertRaisesRegex(ValueError, 'não foi validado'):
            validate_clone_conditioning(self._request('qwen3-tts-native-q4'))

    def test_ptbr_original_accepts_transcribed_reference(self):
        validate_clone_conditioning(self._request(text='texto exato',reviewed=True))

    def test_ptbr_original_rejects_unreviewed_asr_draft(self):
        with self.assertRaisesRegex(ValueError,'ainda não foi confirmada'):
            validate_clone_conditioning(self._request(text='rascunho Parakeet'))

    def test_non_portuguese_fast_backend_is_unaffected(self):
        validate_clone_conditioning(self._request(
            'qwen3-tts-purec-int8', language='english'))

    def test_purec_style_transfer_requires_reviewed_parakeet_transcript(self):
        request = NarrationRequest(
            text='fala de teste', voice='voice.wav', engine='qwen3-tts-purec-int8',
            emotion_by_example=True)
        with self.assertRaisesRegex(ValueError, 'Parakeet'):
            validate_clone_conditioning(request)
        with self.assertRaisesRegex(ValueError, 'Confirme'):
            validate_clone_conditioning(NarrationRequest(
                text='fala de teste', voice='voice.wav', engine='qwen3-tts-purec-int8',
                reference_text='texto transcrito pelo Parakeet',
                emotion_by_example=True))
        validate_clone_conditioning(NarrationRequest(
            text='fala de teste', voice='voice.wav', engine='qwen3-tts-purec-int8',
            reference_text='texto conferido pelo usuário',
            reference_text_reviewed=True, emotion_by_example=True))

    def test_emotional_reference_mode_rejects_non_purec_backend(self):
        with self.assertRaisesRegex(ValueError, 'Pure C'):
            validate_clone_conditioning(NarrationRequest(
                text='fala de teste', voice='voice.wav', engine='qwen3-tts-local',
                language='english', reference_text='reviewed',
                reference_text_reviewed=True, emotion_by_example=True))


class VoiceReferenceTranscriptionTests(unittest.TestCase):
    def test_director_microphone_native_stereo_float_is_valid_pcm(self):
        from berofel.services.voice_reference_transcription import write_microphone_wav
        capture=array('f',(1.2,-.5,float('nan'),float('inf'))*400).tobytes()+b'\0'
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'captura.wav'
            write_microphone_wav(path,capture,8000,2,'Float')
            with wave.open(str(path),'rb') as source:
                self.assertEqual((source.getnchannels(),source.getsampwidth(),source.getframerate(),
                                  source.getnframes()),(2,2,8000,800))
                self.assertEqual(struct.unpack('<4h',source.readframes(2)),(32767,-16384,0,0))

    def test_director_microphone_short_buffer_is_rejected_before_writing(self):
        from berofel.services.voice_reference_transcription import write_microphone_wav
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'captura.wav'
            with self.assertRaisesRegex(ValueError,'suficiente'):
                write_microphone_wav(path,b'\0'*100,48000,1,'Int16')
            self.assertFalse(path.exists())

    def test_transcribes_selected_window_offline_and_marks_text_for_review(self):
        from berofel.services.voice_reference_transcription import transcribe_voice_reference

        with tempfile.TemporaryDirectory(prefix='bfs_ref_asr_test_') as folder:
            root = Path(folder)
            source = root / 'authorized-reference.ogg'
            source.write_bytes(b'not decoded by this unit test' * 20)
            models = root / 'parakeet-tdt-v3-int8'
            models.mkdir()
            (models / 'encoder.int8.onnx').write_bytes(b'local model fixture')

            def make_wav(command, **_kwargs):
                with wave.open(command[-1],'wb') as wav:
                    wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000)
                    wav.writeframes(b'\0\0'*8000)
                return SimpleNamespace(returncode=0, stdout='', stderr='')

            def run_stage(name, payload, _output, **_kwargs):
                if name=='vad':
                    return {'result':{'speech':[{'start':0.2,'end':0.7}]}}
                if name=='parakeet':
                    self.assertEqual(payload['threads'],4)
                    self.assertEqual(payload['speech_spans'],[{'start':0.2,'end':0.7}])
                    return {'result':{
                        'language':'pt',
                        'segments':[{'text':' A gente vai narrar hoje. '}],
                        'words':[{'probability':.9}, {'probability':.8}],
                    }}
                raise AssertionError(name)

            with (patch('berofel.services.audio_reference._reference_window',
                        return_value=(12.5, 8.0, .91)),
                  patch('berofel.services.ffmpeg.ffmpeg_path', return_value='ffmpeg'),
                  patch('berofel.services.model_paths.parakeet_tdt_model_dir',
                        return_value=models),
                  patch('berofel.services.voice_reference_transcription.subprocess.run',
                        side_effect=make_wav)):
                result = transcribe_voice_reference(str(source), runner=run_stage)

        self.assertEqual(result['text'], 'A gente vai narrar hoje.')
        self.assertEqual(result['reference_window'], {'start': 12.5, 'duration': 8.0})
        self.assertEqual(result['word_count'], 5)
        self.assertAlmostEqual(result['mean_word_confidence'], .85)
        self.assertTrue(result['review_required'])

    def test_missing_local_parakeet_model_has_actionable_error(self):
        from berofel.services.voice_reference_transcription import transcribe_voice_reference

        with tempfile.TemporaryDirectory(prefix='bfs_ref_asr_missing_') as folder:
            source = Path(folder) / 'voice.wav'
            source.write_bytes(b'RIFF' + b'valid-enough-for-path-check' * 5)
            model_dir = Path(folder) / 'missing-model'
            with (patch('berofel.services.audio_reference._reference_window',
                        return_value=(0.0, 4.0, .8)),
                  patch('berofel.services.model_paths.parakeet_tdt_model_dir',
                        return_value=model_dir)):
                with self.assertRaisesRegex(FileNotFoundError, 'Parakeet TDT v3 ONNX INT8'):
                    transcribe_voice_reference(str(source))


if __name__ == '__main__':
    unittest.main()
