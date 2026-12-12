import json
from pathlib import Path
import tempfile
import unittest
import wave
from unittest.mock import patch

import numpy as np

from berofel.services.voice_intelligence.bvi33 import Result
from berofel.services.voice_intelligence.bvi33_integration import (
    process_completed_narration,
)


class TestBVI33HostIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='bvi33-host-')
        self.root = Path(self.temp.name)
        self.source = self.root / 'voice_bvi31.wav'
        samples = (np.sin(np.arange(24000, dtype=np.float32) *
                          (2 * np.pi * 180 / 24000)) * .2)
        with wave.open(str(self.source), 'wb') as out:
            out.setnchannels(1); out.setsampwidth(2); out.setframerate(24000)
            out.writeframes(np.rint(samples * 32768).astype('<i2').tobytes())
        self.spans = [{'start_frame': 0, 'end_frame': 24000,
                       'real_start_frame': 0, 'real_end_frame': 24000}]
        self.units = [{'start': 0, 'end': 5, 'style': 'joy',
                       'conditioning': {'profile_sha256': 'profile-hash'}}]

    def tearDown(self):
        self.temp.cleanup()

    def test_publishes_new_hashed_wav_and_keeps_source(self):
        audio = np.zeros(24000, dtype=np.float32)
        audio[1000:2000] = .1
        with patch('berofel.services.voice_intelligence.bvi33_integration.process',
                   return_value=Result(audio, {'status': 'processed_unverified',
                                                'operations': []})):
            result = process_completed_narration(self.source, self.spans,
                self.units, self.root / 'outputs', voice_identity_hash='opaque-id',
                engine='qwen3-tts-purec-int8', ffmpeg=None)
        self.assertEqual(result['status'], 'processed_unverified')
        self.assertTrue(Path(result['path']).is_file())
        self.assertTrue(Path(result['sidecar_path']).is_file())
        with wave.open(result['path'], 'rb') as out:
            self.assertEqual((out.getnchannels(), out.getsampwidth(),
                              out.getframerate(), out.getnframes()), (1, 2, 24000, 24000))
        sidecar = json.loads(Path(result['sidecar_path']).read_text(encoding='utf-8'))
        self.assertFalse(sidecar['content_verified'])
        self.assertEqual(sidecar['segments'][0]['conditioning_hash'], 'profile-hash')
        self.assertTrue(self.source.is_file())

    def test_review_falls_back_without_publishing_partial_wav(self):
        with patch('berofel.services.voice_intelligence.bvi33_integration.process',
                   return_value=Result(np.zeros(24000, dtype=np.float32),
                                       {'status': 'review', 'reason': 'duration_limit'})):
            result = process_completed_narration(self.source, self.spans,
                self.units, self.root / 'outputs', voice_identity_hash='opaque-id',
                engine='qwen3-tts-purec-int8', ffmpeg=None)
        self.assertIsNone(result['path'])
        self.assertEqual(result['status'], 'review')
        self.assertTrue(self.source.is_file())
        self.assertFalse((self.root / 'outputs').exists() and
                         list((self.root / 'outputs').glob('*.wav')))

    def test_cache_reuses_only_hash_valid_pair(self):
        audio = np.full(24000, .01, dtype=np.float32)
        with patch('berofel.services.voice_intelligence.bvi33_integration.process',
                   return_value=Result(audio, {'status': 'processed_unverified',
                                                'operations': []})) as run:
            first = process_completed_narration(self.source, self.spans,
                self.units, self.root / 'outputs', voice_identity_hash='opaque-id',
                engine='qwen3-tts-purec-int8', ffmpeg=None)
            second = process_completed_narration(self.source, self.spans,
                self.units, self.root / 'outputs', voice_identity_hash='opaque-id',
                engine='qwen3-tts-purec-int8', ffmpeg=None)
        self.assertFalse(first['cache_hit'])
        self.assertTrue(second['cache_hit'])
        run.assert_called_once()

    def test_invalid_offsets_rejected_before_processing(self):
        with patch('berofel.services.voice_intelligence.bvi33_integration.process') as run:
            with self.assertRaises(ValueError):
                process_completed_narration(self.source,
                    [{'start_frame': 0, 'end_frame': 26000}], self.units,
                    self.root / 'outputs', voice_identity_hash='opaque-id',
                    engine='qwen3-tts-purec-int8', ffmpeg=None)
        run.assert_not_called()

    def test_optional_parakeet_uses_real_word_spans_as_24k_samples(self):
        ffmpeg = self.root / 'ffmpeg.exe'
        ffmpeg.write_bytes(b'placeholder: subprocess is mocked')
        asr = ('hello there', [
            {'start': .10, 'end': .25, 'text': 'hello'},
            {'start': .25, 'end': .40, 'text': 'there'}],
            {'model': 'parakeet-tdt-0.6b-v3-int8',
             'timestamp_kind': 'onnx-asr-token-frame'})
        audio = np.full(24000, .01, dtype=np.float32)
        self.units = [{'spoken_text': 'hello there', 'style': 'neutral'}]
        with patch('berofel.services.parakeet_asr.load_model', return_value=object()), patch(
                   'berofel.services.parakeet_asr.load_vad', return_value=object()), patch(
                   'berofel.services.voice_intelligence.bvi33_integration._parakeet_wav',
                   side_effect=[asr, asr]), patch(
                   'berofel.services.voice_intelligence.bvi33_integration.process',
                   return_value=Result(audio, {'status': 'processed_unverified',
                                                'operations': []})) as run:
            result = process_completed_narration(self.source, self.spans,
                self.units, self.root / 'outputs', voice_identity_hash='opaque-id',
                engine='qwen3-tts-purec-int8', ffmpeg=str(ffmpeg),
                verify_content=True, expected_text='hello there')
        self.assertEqual(result['parakeet_before']['status'], 'asr_no_new_divergence')
        self.assertEqual(result['parakeet_after']['status'], 'asr_no_new_divergence')
        kwargs = run.call_args.kwargs
        self.assertTrue(kwargs['asr_complete'])
        self.assertEqual([(word.start, word.end) for word in kwargs['words']],
                         [(2400, 6000), (6000, 9600)])


if __name__ == '__main__':
    unittest.main()
