import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

from berofel.services.narration_service import NarrationRequest, generate_narration
from berofel.services.voice_intelligence.bvi3_adapter import (
    apply_to_wav, make_plan,
)


def write_tone(path, *, seconds=1.2, sample_rate=24000):
    t = np.arange(round(seconds * sample_rate), dtype=np.float64) / sample_rate
    pcm = np.clip(np.rint(.12 * np.sin(2 * np.pi * 155 * t) * 32767),
                  -32768, 32767).astype('<i2')
    with wave.open(str(path), 'wb') as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(sample_rate)
        wav.writeframes(pcm.tobytes())


class BVI3AdapterTests(unittest.TestCase):
    def test_manual_plan_preserves_sentence_offsets_and_global_scope(self):
        source = 'Primeira frase. Segunda frase!'
        result = make_plan(source, mode='manual', style='joy', intensity=50)
        self.assertEqual(result['effective_style'], 'joy')
        self.assertEqual(result['effective_emotion'], 'joy')
        self.assertFalse(result['neural_per_sentence_supported'])
        for sentence in result['sentences']:
            self.assertEqual(source[sentence['start']:sentence['end']], sentence['text'])

    def test_disabled_plan_does_not_modify_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'input.wav'; write_tone(source)
            before = source.read_bytes()
            report = apply_to_wav(source, None)
            self.assertEqual(report['status'], 'disabled')
            self.assertEqual(source.read_bytes(), before)

    def test_manual_emotion_applies_measured_dsp_non_destructively(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'input.wav'; write_tone(source)
            before = source.read_bytes()
            plan = make_plan('Finalmente conseguimos terminar.', mode='manual',
                             style='joy', intensity=50)
            report = apply_to_wav(source, plan)
            self.assertEqual(report['status'], 'applied')
            self.assertEqual(report['mechanism'], 'acoustic_dsp')
            self.assertTrue(Path(report['path']).is_file())
            self.assertEqual(source.read_bytes(), before)
            with wave.open(report['path'], 'rb') as output:
                self.assertEqual(output.getnframes(), round(1.2 * 24000))

    def test_narration_service_reports_bvi3_and_preserves_backend_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            voice = root / 'voice.wav'; write_tone(voice, seconds=2)
            source = root / 'raw.wav'; write_tone(source)

            def fake_generate(request, **_kwargs):
                return {'path': str(source), 'duration': 1.2, 'engine': request.engine,
                        'title': request.title, 'cache_hit': False,
                        'conditioning_mode': 'speaker-embedding-only',
                        'emotion_conditioning': {'mode': 'neutral_fallback',
                            'emotion': request.emotion, 'requested_intensity': request.emotion_intensity,
                            'applied_intensity': 0.0, 'conditioning_cosine': 1.0,
                            'reason': 'asset de emoção ausente'}}

            request = NarrationRequest(text='Finalmente conseguimos terminar.',
                voice=str(voice), consent=True, engine='qwen3-tts-purec-int8',
                interpretation_mode='manual', style='joy', emotion_intensity=50)
            with patch('berofel.services.qwen3_purec_tts.generate_purec_clone',
                       side_effect=fake_generate):
                result = generate_narration(request)
            self.assertEqual(result['bvi3_interpretation']['effective_style'], 'joy')
            self.assertEqual(result['bvi3_audio']['status'], 'applied')
            self.assertEqual(result['emotion_conditioning']['mode'], 'neutral_fallback')
            self.assertEqual(Path(result['raw_path']).read_bytes(), source.read_bytes())
            self.assertNotEqual(Path(result['path']), source)


if __name__ == '__main__':
    unittest.main()
