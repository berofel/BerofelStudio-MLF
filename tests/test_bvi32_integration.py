from __future__ import annotations

import json
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from berofel.services.voice_intelligence.bvi32 import Config
from berofel.services.voice_intelligence.bvi32.integration import (
    process_completed_narration, segments_from_assembly,
)


def _write_voice(path: Path) -> None:
    sr = 24000
    t = np.arange(sr, dtype=np.float32) / sr
    audio = np.concatenate([
        amp * np.sin(2 * np.pi * 170 * t) for amp in (.02, .08, .45)
    ]).astype(np.float32)
    pcm = np.rint(audio * 32768).clip(-32768, 32767).astype('<i2')
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(1); output.setsampwidth(2); output.setframerate(sr)
        output.writeframes(pcm.tobytes())


class BVI32HostIntegrationTests(unittest.TestCase):
    def test_assembler_records_exact_source_and_padding_frames(self):
        from berofel.services.voice_intelligence.bvi31.adapter import assemble_unit_wavs
        with tempfile.TemporaryDirectory(prefix='bvi32-assembly-') as folder:
            root = Path(folder); paths = []
            for index in range(2):
                path = root / f'unit-{index}.wav'; paths.append(path)
                pcm = np.full(24000, 6000, dtype='<i2')
                with wave.open(str(path), 'wb') as output:
                    output.setnchannels(1); output.setsampwidth(2); output.setframerate(24000)
                    output.writeframes(pcm.tobytes())
            units = [{'path': str(path), 'index': i, 'pause_target_ms': 100,
                      'text': 'unidade', 'style': 'neutral'}
                     for i, path in enumerate(paths)]
            duration, spans = assemble_unit_wavs(units, root / 'assembled.wav')
            self.assertEqual(duration, 2.1)
            self.assertEqual((spans[0]['start_frame'], spans[0]['real_start_frame']), (0, 0))
            self.assertEqual(spans[0]['real_end_frame'], spans[0]['speech_end_frame'])
            self.assertEqual(spans[0]['end_frame'] - spans[0]['real_end_frame'],
                             spans[0]['added_pause_frames'])
            self.assertEqual(spans[1]['start_frame'], spans[0]['end_frame'])

    def test_real_bounds_exclude_only_inserted_padding(self):
        units = [
            {'style': 'joy', 'conditioning': {'profile_sha256': 'profile-a'}},
            {'style': 'sadness', 'conditioning': {'profile_sha256': 'profile-b'}},
        ]
        spans = [
            {'start_frame': 0, 'speech_end_frame': 24000, 'end_frame': 30000,
             'real_start_frame': 0, 'real_end_frame': 24000},
            {'start_frame': 30000, 'speech_end_frame': 50000, 'end_frame': 50000,
             'real_start_frame': 30000, 'real_end_frame': 50000},
        ]
        segments = segments_from_assembly(spans, speaker='opaque-id', units=units)
        self.assertEqual((segments[0].start, segments[0].end), (0, 30000))
        self.assertEqual((segments[0].real_start, segments[0].real_end), (0, 24000))
        self.assertIsNone(segments[0].target_db)
        self.assertEqual(segments[0].conditioning, 'profile-a')
        self.assertEqual(segments[1].style, 'sadness')

    def test_publishes_new_wav_and_reuses_verified_cache(self):
        with tempfile.TemporaryDirectory(prefix='bvi32-integração-') as folder:
            root = Path(folder); source = root / 'narração_bvi31.wav'
            output = root / 'narracoes'
            _write_voice(source)
            before = source.read_bytes()
            units = [
                {'style': 'neutral', 'conditioning': {'effective_mode': 'neutral'}}
                for _ in range(3)
            ]
            spans = [
                {'start_frame': i * 24000, 'speech_end_frame': (i + 1) * 24000,
                 'end_frame': (i + 1) * 24000, 'real_start_frame': i * 24000,
                 'real_end_frame': (i + 1) * 24000}
                for i in range(3)
            ]
            config = Config(denoise_db=0, continuity=False, compress=True,
                            mastering=False)
            first = process_completed_narration(source, spans, units, output,
                voice_identity_hash='opaque-voice-hash', engine='qwen3-tts-purec-mixed',
                ffmpeg=None, config=config)
            self.assertEqual(first['status'], 'processed')
            self.assertNotEqual(Path(first['path']), source)
            self.assertEqual(source.read_bytes(), before)
            self.assertTrue(Path(first['sidecar_path']).is_file())
            sidecar = json.loads(Path(first['sidecar_path']).read_text(encoding='utf-8'))
            self.assertEqual(sidecar['input_sha256'], sidecar['report']['input_sha256'])
            self.assertEqual(sidecar['frame_mapping'], 'identity_samples')
            second = process_completed_narration(source, spans, units, output,
                voice_identity_hash='opaque-voice-hash', engine='qwen3-tts-purec-mixed',
                ffmpeg=None, config=config)
            self.assertTrue(second['cache_hit'])
            self.assertEqual(first['path'], second['path'])

    def test_bad_offsets_are_rejected_before_processing(self):
        with tempfile.TemporaryDirectory(prefix='bvi32-offsets-') as folder:
            root = Path(folder); source = root / 'source.wav'; _write_voice(source)
            with self.assertRaises(ValueError):
                process_completed_narration(source,
                    [{'start_frame': 0, 'end_frame': 72001,
                      'real_start_frame': 0, 'real_end_frame': 72000}],
                    [{'style': 'joy', 'conditioning': {}}], root / 'out',
                    voice_identity_hash='voice', engine='qwen3-tts-purec-int8',
                    ffmpeg=None)

    def test_no_effect_falls_back_without_publishing_a_copy(self):
        with tempfile.TemporaryDirectory(prefix='bvi32-fallback-') as folder:
            root = Path(folder); source = root / 'source.wav'; _write_voice(source)
            before = source.read_bytes()
            units = [{'style': 'neutral', 'conditioning': {}} for _ in range(3)]
            spans = [{'start_frame': i * 24000, 'end_frame': (i + 1) * 24000,
                      'real_start_frame': i * 24000, 'real_end_frame': (i + 1) * 24000}
                     for i in range(3)]
            result = process_completed_narration(source, spans, units, root / 'out',
                voice_identity_hash='voice', engine='qwen3-tts-purec-int8',
                ffmpeg=None, config=Config(denoise_db=0, continuity=False,
                                           compress=False, mastering=False))
            self.assertIsNone(result['path'])
            self.assertEqual(result['reason'], 'no_effective_processing')
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(list((root / 'out').glob('*_bvi32_*.wav')),
                             [])


if __name__ == '__main__':
    unittest.main()
