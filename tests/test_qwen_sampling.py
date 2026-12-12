from __future__ import annotations

import json
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')

from berofel.services.narration_service import (
    NarrationRequest, _segment_request_signature, generate_narration,
)
from berofel.services.qwen3_purec_tts import _generation_payload
from berofel.services.voice_intelligence.sampling import (
    NATURAL, STEADY, get_sampling_profile,
)
from berofel.services import qwen3_tts_worker as worker


class QwenSamplingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app=QApplication.instance() or QApplication([])

    def test_profiles_are_explicit_and_unknown_profile_is_rejected(self):
        self.assertEqual(get_sampling_profile('steady'), STEADY)
        self.assertEqual(get_sampling_profile('natural'), NATURAL)
        with self.assertRaises(ValueError):
            get_sampling_profile('unknown')

    def test_purec_payload_changes_only_temperature_for_experiment(self):
        baseline = NarrationRequest(text='Texto A/B', voice='voice.wav', consent=True,
            engine='qwen3-tts-purec-int8')
        steady = json.loads(_generation_payload(baseline))
        natural = json.loads(_generation_payload(
            NarrationRequest(**{**baseline.__dict__, 'sampling_profile':'natural'})))
        self.assertEqual((steady['temperature'], steady['top_k'], steady['top_p'],
            steady['rep_penalty']), (.5, 50, 1.0, 1.05))
        self.assertEqual((natural['temperature'], natural['top_k'], natural['top_p'],
            natural['rep_penalty']), (.65, 50, 1.0, 1.05))
        self.assertEqual(steady['text'], natural['text'])

    def test_default_signature_remains_legacy_and_experiment_changes_cache_key(self):
        request = NarrationRequest(text='mesmo texto', voice='missing.wav',
                                   engine='qwen3-tts-purec-int8')
        steady = _segment_request_signature(request)
        natural = _segment_request_signature(NarrationRequest(
            **{**request.__dict__, 'sampling_profile':'natural'}))
        self.assertNotEqual(steady, natural)
        self.assertEqual(steady, _segment_request_signature(request))

    def test_q4_rejects_experimental_profile_before_backend_work(self):
        request = NarrationRequest(text='teste', voice='voice.wav', consent=True,
            engine='qwen3-tts-native-q4', sampling_profile='natural')
        with self.assertRaisesRegex(ValueError, 'não está disponível no servidor Q4'):
            generate_narration(request)

    def test_ui_exposes_supported_profile_and_passes_selected_value(self):
        from PySide6.QtCore import QSettings
        from berofel.ui.narration_panel import NarrationPanel

        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            old_path=QSettings(QSettings.Format.IniFormat,
                QSettings.Scope.UserScope,'Berofel','BerofelStudio').fileName()
            QSettings.setPath(QSettings.Format.IniFormat,QSettings.Scope.UserScope,
                              str(root/'settings'))
            try:
                reference=root/'reference.wav'
                with wave.open(str(reference),'wb') as wav:
                    wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(24000)
                    wav.writeframes(np.zeros(24000,dtype='<i2').tobytes())
                panel=NarrationPanel()
                try:
                    panel.voice.setCurrentIndex(panel.voice.findData('__custom__'))
                    panel.clone_engine.setCurrentIndex(
                        panel.clone_engine.findData('qwen3-tts-purec-int8'))
                    panel.sample_path.setText(str(reference))
                    panel.text.setPlainText('Frase de teste.')
                    panel.authorized.setChecked(True)
                    panel.sampling_profile.setCurrentIndex(
                        panel.sampling_profile.findData('natural'))
                    self.assertFalse(panel.sampling_profile.isHidden())
                    self.assertTrue(panel.authorized.isChecked())
                    captured=[];panel.on_generate=lambda request,_timeline:captured.append(request)
                    with patch('berofel.ui.narration_panel.validate_clone_conditioning'):
                        panel._generate(False)
                    self.assertEqual(len(captured),1)
                    self.assertEqual(captured[0].sampling_profile,'natural')
                finally:
                    panel.close()
            finally:
                QSettings.setPath(QSettings.Format.IniFormat,QSettings.Scope.UserScope,
                                  str(Path(old_path).parent))

    def test_python_worker_uses_sampling_kwargs_only_for_experiment(self):
        class FakeModel:
            def __init__(self):
                self.kwargs = []
            def generate_voice_clone(self, **kwargs):
                self.kwargs.append(kwargs)
                return [np.full(2400, .1, dtype=np.float32)], 24000

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reference = root / 'reference.wav'
            reference.write_bytes(b'authorized local fixture')
            model = FakeModel()
            base = {'consent':True, 'reference':str(reference), 'text':'fala teste',
                'language':'Portuguese', 'output':str(root/'out.wav')}
            with patch.object(worker, '_voice_prompt', return_value=(object(),False,0.0)), \
                 patch.object(worker, '_verify_clone_conditioning', return_value={
                     'mode':'speaker-embedding-only', 'icl_mode':False,
                     'x_vector_only_mode':True, 'reference_audio_code_count':0,
                     'speaker_embedding_dimensions':[1024]}):
                steady_result = worker._synthesize(model, base, {})
                natural_request = {**base, 'output':str(root/'natural.wav'),
                                   'sampling_profile':'natural'}
                natural_result = worker._synthesize(model, natural_request, {})
            self.assertNotIn('temperature', model.kwargs[0])
            self.assertEqual(model.kwargs[1]['temperature'], 1.0)
            self.assertEqual(model.kwargs[1]['top_k'], 50)
            self.assertEqual(model.kwargs[1]['top_p'], 1.0)
            self.assertEqual(steady_result['sampling_profile'], 'steady')
            self.assertEqual(natural_result['sampling_profile'], 'natural')
            self.assertTrue((root/'out.wav').is_file())
            self.assertTrue((root/'natural.wav').is_file())


if __name__ == '__main__':
    unittest.main()
