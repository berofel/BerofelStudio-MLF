import json
import os
import shutil
import tempfile
import unittest
import wave
from argparse import Namespace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import numpy as np

from berofel.services import multivoice_narration as multi
from berofel.services import qwen3_purec_tts as purec
from berofel.services.narration_service import (
    NarrationRequest,
    _split_narration_text,
    prepare_spoken_text,
    persistent_folder,
)
from berofel.services.ffmpeg import ffmpeg_path, ffprobe_path
from berofel.services.voice_intelligence.cadence import internal_pause, quiet_edges
from scripts.medir_narrador_local import cadence_ab, noise_window


def wav(path, pcm, channels=1, rate=24000):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes(np.asarray(pcm, dtype="<i2").tobytes())
    return path


def samples(path):
    with wave.open(str(path), "rb") as stream:
        return np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2")


class DialogueCadenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = str(self.root / "cena.bfs")
        self.pcm = np.r_[np.zeros(1920), np.full(2400, 400), np.zeros(2880)].astype("<i2")
        self.ref = wav(self.root / "voz.wav", self.pcm)
        self.profile = {"id": "p1", "language": "portuguese", "authorized": True,
                            "reference_text": "Uma referência.", "reference_text_reviewed": True,
                            "sample_path": str(self.ref)}
        self.profiles = {"p1": self.profile}
        self.script = multi.create_script("[001 | V1]\nVocê voltou?\n[002 | V1]\nVoltei, sim.",
            {"V1": {"profile_id": "p1"}}, purec.ENGINE_ID)
        self.calls = []

    def make(self, req, **kwargs):
        self.calls.append(req)
        dest = persistent_folder(req.project_path) / (req.title + "_purec_unico.wav")
        return {"path": str(wav(dest, self.pcm)), "generation_seconds": .12, "cache_hit": False}

    def render(self):
        return multi.generate_script_audio(self.script, self.profiles, self.project,
            generator=self.make, engine_fingerprint="same-build")

    def test_guidance_reaches_request_sampling_and_cache_and_survives_reopen(self):
        baseline = self.render()
        plain = [line.audio_path for line in baseline.lines]
        self.assertEqual(len(self.calls), 2)
        self.script.reading_mode = "guided"
        self.script.sampling_profile = "natural"
        with patch.object(purec, "supports_emotion_by_example", return_value=True):
            self.render()
            self.assertEqual(len(self.calls), 4)
            request = self.calls[-1]
            self.assertTrue(request.emotion_by_example and request.reference_text_reviewed)
            self.assertEqual(request.reference_text, self.profile["reference_text"])
            self.assertEqual(request.voice, str(self.ref))
            self.assertEqual(json.loads(purec._generation_payload(request))["temperature"], .65)
            guided_paths = [line.audio_path for line in self.script.lines]
            self.assertTrue(all(a != b for a, b in zip(plain, guided_paths)))
            self.assertAlmostEqual(self.script.lines[0].synthesized_seconds, 0.30)
            restored = multi.MultiVoiceScript.from_dict(self.script.to_dict())
            self.assertEqual(restored.reading_mode, "guided")
            self.assertEqual(restored.sampling_profile, "natural")
            self.render()
            self.assertEqual(len(self.calls), 4)
            self.assertTrue(all(line.cache_hit and line.synthesized_seconds == 0
                                and line.generation_seconds == 0 for line in self.script.lines))
            self.script.sampling_profile = "steady"
            self.render()
            self.assertEqual(len(self.calls), 6)

    def test_guidance_validates_all_used_voices_before_first_call_even_when_cached(self):
        self.script.reading_mode = "guided"
        with patch.object(purec, "supports_emotion_by_example", return_value=False), self.assertRaises(ValueError):
            self.render()
        self.script.voices["V2"] = {"profile_id": "p2"}
        self.script.lines[1].voice_id = "V2"
        self.profiles["p2"] = dict(self.profile, id="p2", reference_text_reviewed=False)
        with patch.object(purec, "supports_emotion_by_example", return_value=True), self.assertRaisesRegex(ValueError, "V2"):
            self.render()
        self.assertEqual(self.calls, [])

    def test_old_project_and_audio_keep_fixed_spacing(self):
        raw = self.script.to_dict()
        for key in ("reading_mode", "sampling_profile"):
            del raw[key]
        for line in raw["lines"]:
            for key in ("leading_quiet", "trailing_quiet", "synthesized_seconds"):
                del line[key]
        old = multi.MultiVoiceScript.from_dict(raw)
        self.assertEqual(old.reading_mode, "classic")
        self.assertEqual(old.gaps_after()[old.lines[0].id], .2)
        self.assertEqual(old.sampling_profile, "steady")

    def test_listening_trial_uses_timeline_gaps_and_releases_previous_scene(self):
        args = Namespace(perfil="voz", segundo_perfil=None, motor="turbo",
                         comparar="ritmo", escuta_manual=True)
        rendered = []
        engine_routes = []

        def record(label, scene):
            self.assertTrue(scene.is_file())
            self.assertTrue(all(not old.exists() for old in rendered))
            rendered.append(scene)
            with wave.open(str(scene)) as stream:
                engine_routes.append(stream.getnframes() / stream.getframerate())
            return {"fluidez": 4, "fidelidade": 5, "finais": 5}

        with (
            patch.object(purec, "is_ready", return_value=True),
            patch("berofel.services.voice_profiles.VoiceProfileManager.list_profiles",
                  return_value=[dict(self.profile, name="voz")]),
            patch("berofel.services.voice_intelligence.capabilities.supports_request_seed", return_value=True),
            patch("berofel.services.narration_service.generate_narration", side_effect=self.make),
            patch("scripts.medir_narrador_local._listen", side_effect=record),
        ):
            results = cadence_ab(args)
        self.assertEqual(len(self.calls), 6)
        self.assertEqual({r.seed for r in self.calls}, {42})
        self.assertEqual(sorted(round(d, 2) for d in engine_routes), [.9, 1.3])
        self.assertEqual({r["modo"] for r in results["tomadas"]}, {"classic", "continuous"})
        self.assertTrue(all(not path.exists() for path in rendered))

    def test_continuous_inference_uses_full_turn_and_returns_independent_pcm(self):
        self.script.lines[0].text = ("Eu ia sair, mas lembrei que a chave ficou na mesa. " * 20).strip()
        self.assertTrue(800 < len(self.script.lines[0].text) < 1200)
        self.script.reading_mode = "continuous"
        original = self.ref.read_bytes()
        self.render()
        normalized = [prepare_spoken_text(line.text, self.profile["sample_path"], "portuguese", [])
                      [0] for line in self.script.lines]
        self.assertEqual([r.text for r in self.calls], normalized)
        self.assertEqual(len({line.audio_path for line in self.script.lines}), 2)
        root = persistent_folder(self.project)
        output_root = persistent_folder(self.project) / "roteiros" / self.script.id
        self.assertEqual(len(list(output_root.glob("*.wav"))), 2)
        self.assertTrue(list((output_root / "chunks").glob("*.wav")))
        for line in self.script.lines:
            self.assertEqual(Path(line.audio_path).read_bytes(), original)
            self.assertAlmostEqual(line.leading_quiet, .08)
            self.assertAlmostEqual(line.trailing_quiet, .12)
        self.assertAlmostEqual(self.script.gaps_after()[self.script.lines[0].id], 0)
        self.script.pause_ms = 350
        self.assertAlmostEqual(self.script.gaps_after()[self.script.lines[0].id], .15)
        self.assertEqual(self.ref.read_bytes(), original)

    def test_join_inserts_only_missing_frames_and_preserves_waveforms(self):
        left = wav(self.root / "a.wav", [1000] * 1000 + [0] * 720)
        right = wav(self.root / "b.wav", [0] * 480 + [-1000] * 2000)
        dst = self.root / "mix.wav"
        multi._merge_wavs([left, right], dst, texts=["Terminou?", "Ainda não."])
        expected = np.r_[samples(left), np.zeros(960), samples(right)]  # .09 - .03 - .02
        np.testing.assert_array_equal(samples(dst), expected)
        multi._merge_wavs([left, right], dst, texts=["Se você", "quiser, eu vou."])
        np.testing.assert_array_equal(samples(dst), np.r_[samples(left), samples(right)])
        self.assertEqual(internal_pause("Espere…”"), .12)

    def test_portuguese_overlong_clause_keeps_the_article_with_its_noun(self):
        text = "Quando abri a janela eu vi uma criança andando na rua com a lanterna apagada na mão."
        limit = text.index(" lanterna")
        parts = _split_narration_text(text, limit, portuguese=True)
        self.assertTrue(all(len(part) <= limit for part in parts))
        self.assertFalse(parts[0].endswith((" a", " com")))
        self.assertIn("a lanterna", parts[1])
        self.assertEqual(" ".join(parts), text)
        self.assertEqual(_split_narration_text(text, len(text), portuguese=True), [text])

    def test_stereo_transient_protects_breath_and_truncated_wav_is_rejected(self):
        pcm = np.zeros((1200, 2), dtype="<i2")
        pcm[505, 1] = 100
        path = wav(self.root / "stereo.wav", pcm, channels=2)
        head, _ = quiet_edges(path)
        self.assertAlmostEqual(head, .020)
        original = wav(self.root / "aprovado.wav", self.pcm)
        data = original.read_bytes()
        truncated = wav(self.root / "bad.wav", [400] * 1200)
        truncated.write_bytes(truncated.read_bytes()[:-64])
        self.assertFalse(multi._cached_wav_valid(truncated)[1])
        with self.assertRaises(ValueError):
            multi._merge_wavs([self.ref, truncated], original)
        self.assertEqual(original.read_bytes(), data)
        self.assertFalse(list(self.root.glob("*.pending.wav")))

    def test_digest_invalidated_for_changed_reference(self):
        purec._digest_at_version.cache_clear()
        with patch.object(purec, "file_sha256", wraps=purec.file_sha256) as digest:
            first = purec._reference_digest(self.ref)
            self.assertEqual(first, purec._reference_digest(self.ref))
            if self.ref.stat().st_ino:
                self.assertEqual(digest.call_count, 1)
            other = wav(self.root / "outro.wav", -self.pcm)
            os.replace(other, self.ref)
            new = purec._reference_digest(self.ref)
            self.assertNotEqual(first, new)
            self.assertEqual(new, sha256(self.ref.read_bytes()).hexdigest())

    def test_atomic_publication_preserves_cached_or_private_sources(self):
        req = NarrationRequest(text="Olá", voice=str(self.ref), title="teste", project_path=self.project)
        target = self.root / "aprovada.wav"
        data = self.ref.read_bytes()
        multi._publish_take(req, {"path": str(self.ref), "cache_hit": False}, target, None)
        self.assertEqual(self.ref.read_bytes(), data)
        source = wav(persistent_folder(self.project) / "teste_externa.wav", self.pcm)
        multi._publish_take(req, {"path": str(source), "cache_hit": True}, target, None)
        self.assertTrue(source.is_file())
        class Cancel:
            def checkpoint(self):
                raise RuntimeError("cancelado")
        with self.assertRaisesRegex(RuntimeError, "cancelado"):
            multi._publish_take(req, {"path": str(source), "cache_hit": False}, target, Cancel())
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), data)

    @unittest.skipUnless(Path(ffmpeg_path()).is_file() and Path(ffprobe_path()).is_file(), "Requer FFmpeg/FFprobe")
    def test_noise_band_reports_six_db_for_double_amplitude_of_same_high_tone(self):
        pcm = (1000 * np.sin(2*np.pi*6000*np.arange(24000)/24000)).astype("<i2")
        low = noise_window(wav(self.root / "tone.wav", pcm), .2, .7)
        high = noise_window(wav(self.root / "loud.wav", 2*pcm), .2, .7)
        key = "agudos_rms_dbfs_canal_mais_forte"
        self.assertAlmostEqual(high[key] - low[key], 6.02, places=1)
        self.assertAlmostEqual(high[key], high["rms_dbfs_canal_mais_forte"], places=1)
        with self.assertRaisesRegex(ValueError, "excede"):
            noise_window(self.root / "tone.wav", 1.1, 1.5)
