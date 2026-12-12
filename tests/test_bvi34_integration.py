import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

from berofel.services.voice_intelligence import bvi34_integration as host


class TestBvi34HostDiagnostics(unittest.TestCase):
    def test_report_is_unrated_and_contains_no_source_paths_or_vectors(self):
        with tempfile.TemporaryDirectory() as directory:
            reference = Path(directory) / 'reference.wav'
            generated = Path(directory) / 'generated.wav'
            for path in (reference, generated):
                with wave.open(str(path), 'wb') as out:
                    out.setnchannels(1)
                    out.setsampwidth(2)
                    out.setframerate(24000)
                    out.writeframes((np.zeros(2400, dtype='<i2')).tobytes())
            pcm = (0.1 * np.sin(2 * np.pi * 180 * np.arange(24000) / 24000)).astype('<f4')
            completed = type('Completed', (), {'returncode': 0, 'stdout': pcm.tobytes(), 'stderr': b''})()
            with patch.object(host.subprocess, 'run', return_value=completed):
                report = host.diagnose_pair(reference, generated,
                                            cosine_similarity=0.9, ffmpeg='ffmpeg')
            self.assertEqual(report['status'], 'identity_unverified')
            self.assertEqual(report['calibration_status'], 'pending')
            self.assertFalse(report['scope_complete'])
            self.assertEqual(report['promotion'], 'not_eligible')
            self.assertFalse(report['audio_modified'])
            self.assertFalse(report['profile_modified'])
            self.assertFalse(report['autoplay'])
            serialized = str(report)
            self.assertNotIn(str(reference), serialized)
            self.assertNotIn(str(generated), serialized)
            self.assertNotIn('embedding', serialized.lower())
            self.assertIsNotNone(report['reference_features'])
            self.assertIsNotNone(report['output_features'])

    def test_pcm_decoder_fails_closed_on_empty_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'source.wav'
            path.write_bytes(b'placeholder')
            completed = type('Completed', (), {'returncode': 0, 'stdout': b'', 'stderr': b''})()
            with patch.object(host.subprocess, 'run', return_value=completed):
                with self.assertRaises(ValueError):
                    host._load_pcm24k(path, 'ffmpeg')


if __name__ == '__main__':
    unittest.main()
