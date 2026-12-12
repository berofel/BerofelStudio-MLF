from dataclasses import dataclass
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from berofel.services.qwen_hybrid_icl import (
    MODE, compose_hybrid_prompt, hybrid_prompt_key, sha256_file,
    validate_hybrid_inputs,
)


@dataclass
class Prompt:
    ref_code: object
    ref_spk_embedding: object
    x_vector_only_mode: bool
    icl_mode: bool
    ref_text: str | None = None


class HybridPromptTests(unittest.TestCase):
    def test_composition_uses_identity_embedding_and_guide_codes_and_text(self):
        embedding = [0.25, 0.75]
        codes = [11, 22, 33]
        identity = [Prompt(None, embedding, True, False, None)]
        guide = [Prompt(codes, [0.1, 0.2], False, True, 'fala revisada')]
        result = compose_hybrid_prompt(identity, guide,
            prompt_item_type=Prompt, expected_guide_text='fala revisada')
        self.assertEqual(len(result), 1)
        self.assertIs(result[0].ref_spk_embedding, embedding)
        self.assertIs(result[0].ref_code, codes)
        self.assertEqual(result[0].ref_text, 'fala revisada')
        self.assertFalse(result[0].x_vector_only_mode)
        self.assertTrue(result[0].icl_mode)

    def test_rejects_missing_codes_or_wrong_guide_text(self):
        identity = [Prompt(None, [1.0], True, False)]
        for guide in ([Prompt(None, [1.0], False, True, 'texto')],
                      [Prompt([1], [1.0], False, True, 'outro')]):
            with self.subTest(guide=guide), self.assertRaises(ValueError):
                compose_hybrid_prompt(identity, guide, prompt_item_type=Prompt,
                                      expected_guide_text='texto')

    def test_rejects_invalid_identity_and_guide_tensors(self):
        for identity, guide in (
            ([Prompt(None, [], True, False)], [Prompt([1], [1.0], False, True, 'x')]),
            ([Prompt(None, [float('nan')], True, False)], [Prompt([1], [1.0], False, True, 'x')]),
            ([Prompt(None, [1.0], True, False)], [Prompt([float('inf')], [1.0], False, True, 'x')]),
        ):
            with self.subTest(identity=identity, guide=guide), self.assertRaises(ValueError):
                compose_hybrid_prompt(identity, guide, prompt_item_type=Prompt,
                                      expected_guide_text='x')

    def test_cache_key_changes_for_each_prompt_input(self):
        base = dict(model_fingerprint={'model': 'base'}, runtime_revision='0.1.1',
            identity_sha256='identity', guide_sha256='guide', guide_text='literal',
            identity_window=(0.0, 10.0), guide_window=(1.0, 5.0))
        original = hybrid_prompt_key(**base)
        variants = (
            {'identity_sha256': 'identity2'}, {'guide_sha256': 'guide2'},
            {'guide_text': 'literal revisado'}, {'identity_window': (1.0, 10.0)},
            {'guide_window': (2.0, 5.0)}, {'runtime_revision': '0.1.2'},
            {'model_fingerprint': {'model': 'other'}},
        )
        for change in variants:
            changed = dict(base, **change)
            with self.subTest(change=change):
                self.assertNotEqual(original, hybrid_prompt_key(**changed))
        self.assertEqual(len(original), 64)
        self.assertEqual(MODE, 'hybrid-icl-experimental')

    def test_input_validation_is_fail_closed_and_checks_audio_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            identity = Path(temporary) / 'identity.wav'
            guide = Path(temporary) / 'guide.wav'
            identity.write_bytes(b'i' * 128)
            guide.write_bytes(b'g' * 128)
            valid = dict(identity_audio=identity, guide_audio=guide,
                guide_text='transcrição exata', guide_reviewed=True,
                guide_authorized=True, same_speaker_confirmed=True,
                language='portuguese', guide_language='portuguese',
                guide_window_start=0.0, guide_window_duration=3.0,
                expected_guide_sha256=sha256_file(guide))
            self.assertEqual(validate_hybrid_inputs(**valid),
                             (identity.resolve(), guide.resolve()))
            for change in ({'guide_reviewed': False}, {'guide_authorized': False},
                           {'same_speaker_confirmed': False},
                           {'guide_language': 'english'},
                           {'guide_window_duration': 31.0},
                           {'guide_window_start': float('nan')}):
                with self.subTest(change=change), self.assertRaises((ValueError, PermissionError)):
                    validate_hybrid_inputs(**dict(valid, **change))
            guide.write_bytes(b'x' * 128)
            with self.assertRaises(ValueError):
                validate_hybrid_inputs(**valid)

    def test_service_accepts_only_local_base_and_does_not_require_identity_transcript(self):
        try:
            from dataclasses import replace
            from berofel.services.narration_service import (
                NarrationRequest, validate_clone_conditioning)
        except ImportError as exc:
            self.skipTest(f'ambiente sem dependências do serviço: {exc}')
        with tempfile.TemporaryDirectory() as temporary:
            identity = Path(temporary) / 'identity.wav'
            guide = Path(temporary) / 'guide.wav'
            identity.write_bytes(b'i' * 128)
            guide.write_bytes(b'g' * 128)
            request = NarrationRequest(text='texto alvo', voice=str(identity),
                consent=True, engine='qwen3-tts-local', hybrid_icl_enabled=True,
                acting_guide_profile_id='authorized-local-profile',
                acting_guide_path=str(guide), acting_guide_text='guia literal',
                acting_guide_text_reviewed=True, acting_guide_authorized=True,
                acting_guide_same_speaker_confirmed=True,
                acting_guide_language='portuguese',
                acting_guide_window_start=0.0,
                acting_guide_window_duration=3.0,
                acting_guide_sha256=sha256_file(guide))
            validate_clone_conditioning(request)
            with self.assertRaises(ValueError):
                validate_clone_conditioning(replace(request, engine='qwen3-tts-purec-int8'))
            with self.assertRaises(ValueError):
                validate_clone_conditioning(replace(request,
                    acting_guide_text_reviewed=False))

    def test_worker_simulation_passes_composed_prompt_to_generation(self):
        try:
            import numpy as np
            from berofel.services import qwen3_tts_worker as worker
        except ImportError as exc:
            self.skipTest(f'ambiente sem dependências do worker: {exc}')

        class FakeQwenModule:
            VoiceClonePromptItem = Prompt

        class FakeModel:
            def __init__(self):
                self.generated_prompt = None

            def create_voice_clone_prompt(self, ref_audio, ref_text=None,
                                          x_vector_only_mode=False):
                if x_vector_only_mode:
                    return [Prompt(None, [0.2, 0.8], True, False)]
                return [Prompt([7, 8, 9], [0.9, 0.1], False, True, ref_text)]

            def generate_voice_clone(self, *, text, language, voice_clone_prompt,
                                     max_new_tokens, **kwargs):
                self.generated_prompt = voice_clone_prompt
                return [np.zeros(2400, dtype=np.float32)], 24000

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            identity = root / 'identity.wav'
            guide = root / 'guide.wav'
            output = root / 'generated.wav'
            identity.write_bytes(b'i' * 128)
            guide.write_bytes(b'g' * 128)
            model = FakeModel()
            request = {'consent': True, 'reference': str(identity),
                'reference_text': '', 'reference_window_start': 0.0,
                'reference_window_duration': 8.0, 'hybrid_icl_enabled': True,
                'guide_reference': str(guide), 'guide_text': 'texto literal revisado',
                'guide_window_start': 1.0, 'guide_window_duration': 4.0,
                'model_fingerprint': 'test-model', 'runtime_revision': '0.1.1',
                'text': 'fala de teste', 'language': 'Portuguese',
                'sampling_profile': 'steady', 'output': str(output)}
            def prepared(source, target, **kwargs):
                return (str(source), None)
            with patch.dict('sys.modules', {'qwen_tts': FakeQwenModule}), \
                 patch.object(worker, 'prepare_audio_prompt', side_effect=prepared), \
                 patch('berofel.services.audio_reference.validate_reference_transcript'), \
                 patch('importlib.metadata.version', return_value='0.1.1'):
                result = worker._synthesize(model, request, {})
            self.assertTrue(output.is_file())
            self.assertEqual(result['conditioning_mode'], MODE)
            self.assertTrue(result['conditioning_verified'])
            self.assertEqual(model.generated_prompt[0].ref_spk_embedding,
                             [0.2, 0.8])
            self.assertEqual(model.generated_prompt[0].ref_code, [7, 8, 9])
            self.assertEqual(model.generated_prompt[0].ref_text,
                             'texto literal revisado')
            self.assertEqual(result['speaker_embedding_dimensions'], [2])


if __name__ == '__main__':
    unittest.main()
