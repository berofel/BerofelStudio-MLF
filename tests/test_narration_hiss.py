import io
import json
import tempfile
import unittest
import wave
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from berofel.services import multivoice_narration as mv
from berofel.services import narration_service as ns
from berofel.services import qwen3_purec_tts as purec
from berofel.services.ai_cache import file_sha256
from berofel.services.voice_intelligence import hiss
from scripts.tratar_chiado import main


def wav(path, data, rate=24000):
    channels = data.shape[1] if data.ndim == 2 else 1
    with wave.open(str(path), "wb") as stream:
        stream.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes(
            np.rint(np.clip(data, -1, 32767 / 32768) * 32768).astype("<i2").tobytes()
        )
    return path


def samples(path):
    with wave.open(str(path)) as reader:
        return np.frombuffer(reader.readframes(reader.getnframes()), "<i2").reshape(
            -1, reader.getnchannels()
        )


def signals(rate=24000):
    rng = np.random.default_rng(271)
    t = np.arange(3 * rate + 37) / rate
    voice = (
        0.28
        * np.sin(2 * np.pi * 201 * t)
        * (((t > 0.52) & (t < 1.08)) | ((t > 1.7) & (t < 2.38)))
    )
    fricative = np.r_[0.0, np.diff(rng.normal(size=len(t)))]
    voice += ((t > 1.13) & (t < 1.48)) * 0.11 * fricative / fricative.std()
    noise = np.r_[0.0, np.diff(rng.normal(size=len(t)))]
    noise *= 0.018 / noise.std()
    return voice, noise


class HissTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.voice, self.noise = signals()
        self.src = wav(self.root / "tomada.wav", self.voice + self.noise)

    def test_service_hiss_creates_a_separate_result_and_preserves_raw(self):
        source_bytes = self.src.read_bytes()
        request = ns.NarrationRequest(
            "fala de teste", str(self.src), consent=True,
            engine=purec.ENGINE_INT8_ID, hiss_mode="moderado")
        result = ns._apply_requested_hiss(
            {"path": str(self.src), "raw_path": str(self.src)}, request)
        self.assertTrue(result["hiss_applied"])
        self.assertNotEqual(result["path"], str(self.src))
        self.assertEqual(result["raw_path"], str(self.src))
        self.assertTrue(Path(result["path"]).is_file())
        self.assertEqual(self.src.read_bytes(), source_bytes)
        with wave.open(result["path"], "rb") as treated:
            self.assertEqual(treated.getnframes(), len(self.voice))
            self.assertEqual(treated.getframerate(), 24000)

    def test_hiss_fails_closed_for_unsupported_engine_and_auto_studio(self):
        with self.assertRaises(ValueError):
            ns.validate_hiss_mode("forte", "qwen3-tts-local")
        request = ns.NarrationRequest(
            "fala", str(self.src), consent=True,
            engine=purec.ENGINE_INT8_ID, hiss_mode="forte",
            auto_studio_enabled=True)
        with self.assertRaisesRegex(ValueError, "não podem ser empilhados"):
            ns.generate_narration(request)

    def test_noise_reduced_and_fricative_retained_at_two_strengths(self):
        before = hiss.interval_levels(self.src, (0.08, 0.44))["agudos_dbfs"][0]
        fricative = hiss.interval_levels(self.src, (1.17, 1.43))["agudos_dbfs"][0]
        src = self.src.read_bytes()
        gains = []
        for strength in ("moderado", "forte"):
            dest = self.root / f"{strength}.wav"
            report = hiss.reduce_wav(self.src, dest, strength)
            self.assertTrue(report["aplicado"])
            self.assertEqual(samples(dest).shape, (len(self.voice), 1))
            gains.append(
                before - hiss.interval_levels(dest, (0.08, 0.44))["agudos_dbfs"][0]
            )
            self.assertLess(
                abs(
                    hiss.interval_levels(dest, (1.17, 1.43))["agudos_dbfs"][0]
                    - fricative
                ),
                0.5,
            )
            self.assertGreater(report["pico_saida"], 0.1)
        self.assertGreater(gains[0], 6.0)
        self.assertGreater(gains[1], gains[0] + 2.0)
        self.assertEqual(self.src.read_bytes(), src)

    def test_zero_silence_sibilance_tone_and_impulses_are_not_stationary_hiss(self):
        t = np.arange(len(self.voice)) / 24000
        clicks = self.voice.copy()
        clicks[::4800] += 0.18
        for tag, signal in {
            "fricativa": self.voice,
            "apito": self.voice + 0.03 * np.sin(2 * np.pi * 5700 * t),
            "rede": self.voice + 0.03 * np.sin(2 * np.pi * 60 * t),
            "cliques": clicks,
            "digital": self.voice * 0,
            "curto": self.voice[:50],
        }.items():
            with self.subTest(tag=tag):
                src = wav(self.root / f"{tag}.wav", signal)
                dst = self.root / f"{tag}-teste.wav"
                self.assertFalse(hiss.reduce_wav(src, dst, "forte")["aplicado"])
                self.assertEqual(dst.read_bytes(), src.read_bytes())

    def test_stereo_rates_length_and_residue_of_same_take(self):
        for rate in (16000, 24000, 48000):
            clean, noise = signals(rate)
            stereo = np.column_stack((clean + noise, clean))
            source = wav(self.root / f"in{rate}.wav", stereo, rate)
            dest, residual = (
                self.root / f"out{rate}.wav",
                self.root / f"delta{rate}.wav",
            )
            r = hiss.reduce_wav(source, dest, pause=(0.03, 0.48))
            self.assertEqual(r["canais"][0]["decisao"], "perfil_de_chiado")
            self.assertEqual(r["canais"][1]["decisao"], "sem_fundo_agudo_continuo")
            hiss.reduce_wav(source, residual, pause=(0.03, 0.48), residue=True)
            inp, out, rem = (
                samples(p).astype(np.int32) for p in (source, dest, residual)
            )
            np.testing.assert_array_equal(inp[:, 1], out[:, 1])
            np.testing.assert_array_equal(out + rem, inp)

    def test_blocks_and_single_pass_are_identical_at_seams(self):
        with wave.open(str(self.src)) as stream:
            profile = hiss.estimate(stream)
            window, freq = hiss._bins(profile.rate)
            hop = len(window) // 2
            raw = samples(self.src).ravel() / 32768.0
            padded = np.pad(raw, (2 * hop, 2 * hop + (-len(raw)) % hop))
            noise = hiss._frequency_smooth(profile.channels[0].profile[None, :])[0]
            expected = hiss._render_channel(
                padded, window, freq, noise, 10 ** (-10 / 20)
            )[hop : hop + len(raw)]
            output = np.concatenate(
                [
                    buf[:, 0]
                    for _, buf in hiss._blocks(stream, profile, "moderado", None)
                ]
            )
            np.testing.assert_array_equal(
                output, np.clip(np.rint(expected * 32768), -32768, 32767).astype("<i2")
            )

    def test_tonal_diagnostics_and_relative_levels_in_cli(self):
        t = np.arange(48000) / 24000
        rumble = 0.03 * np.sin(2 * np.pi * 60 * t) + 0.01 * np.sin(2 * np.pi * 5500 * t)
        src = wav(self.root / "picos.wav", rumble)
        rows = hiss.tonal_peaks(src, (0.1, 1.1))["canais"][0]
        self.assertIn(60, rows["picos_proximos_de_50_60_e_harmonicas_hz"])
        self.assertAlmostEqual(rows["pico_agudo_estreito_hz"], 5500, delta=2)
        other = wav(self.root / "forte.wav", (self.voice + self.noise) * 1.25)
        with redirect_stdout(io.StringIO()) as stream:
            main(
                [
                    "comparar",
                    "--etapa",
                    "bruto",
                    str(self.src),
                    ".06",
                    ".46",
                    ".55",
                    "1.03",
                    "--etapa",
                    "ganho",
                    str(other),
                    ".06",
                    ".46",
                    ".55",
                    "1.03",
                ]
            )
        a, b = json.loads(stream.getvalue())
        self.assertAlmostEqual(
            a["agudos_da_pausa_relativos_a_fala_db"][0],
            b["agudos_da_pausa_relativos_a_fala_db"][0],
            delta=0.03,
        )
        self.assertAlmostEqual(
            b["pausa"]["agudos_dbfs"][0] - a["pausa"]["agudos_dbfs"][0],
            1.94,
            delta=0.03,
        )

    def test_clipping_invalid_interval_cancel_and_ownership(self):
        rail = wav(
            self.root / "saturado.wav", np.r_[np.full(12000, -1.0), np.ones(12000)]
        )
        self.assertEqual(
            hiss.interval_levels(rail, (0, 1))["amostras_no_limite"], 24000
        )
        with self.assertRaises(FileExistsError):
            hiss.reduce_wav(self.src, self.src)
        with self.assertRaises(ValueError):
            hiss.reduce_wav(self.src, self.root / "a.wav", pause=(0.01, 0.08))
        target = self.root / "b.wav"

        def cancel(*_):
            raise RuntimeError("cancelado")

        with (
            patch.object(hiss, "_blocks", side_effect=cancel),
            self.assertRaisesRegex(RuntimeError, "cancelado"),
        ):
            hiss.reduce_wav(self.src, target)
        self.assertFalse(target.exists())
        self.assertFalse(list(self.root.glob("*.tmp")))
        damaged = self.root / "truncado.wav"
        damaged.write_bytes(self.src.read_bytes()[:-2])
        with self.assertRaises(ValueError):
            hiss.reduce_wav(damaged, target)
        self.assertFalse(target.exists())

    def test_real_http_adapter_manifest_multivoice_and_cache(self):
        vec = self.root / "vetor"
        np.ones(1024, dtype="<f4").tofile(vec)
        request = ns.NarrationRequest(
            "A fala. \n\nOutra fala.",
            str(self.src),
            consent=True,
            project_path=str(self.root / "ensaio.bfs"),
            engine=purec.ENGINE_INT8_ID,
            direction=ns.ReadingDirection(paragraphs=True),
            hiss_mode="forte",
        )
        original = self.src.read_bytes()
        with ExitStack() as stack:
            stack.enter_context(
                patch.multiple(
                    purec,
                    is_ready=lambda: True,
                    _PROCESS=Mock(poll=lambda: None),
                    _ACTIVE_PROFILE_FINGERPRINT=file_sha256(vec),
                    _ACTIVE_STYLE_FINGERPRINT="",
                    _ACTIVE_ENGINE=request.engine,
                    _ACTIVE_THREADS=6,
                    _SERVER_STATE="READY",
                )
            )
            stack.enter_context(
                patch.object(
                    purec,
                    "prepare_voice_profile",
                    return_value={
                        "path": str(vec),
                        "cache_hit": True,
                        "profile_prepare_seconds": 0,
                    },
                )
            )
            stack.enter_context(
                patch.object(purec, "_start_server", return_value=(9821, 0))
            )
            conn = stack.enter_context(
                patch.object(purec.http.client, "HTTPConnection")
            ).return_value
            pcm = samples(self.src).tobytes()

            def reply():
                res = Mock(status=200)
                res.read1.side_effect = [pcm[:211], pcm[211:], b""]
                return res

            conn.getresponse.side_effect = reply
            generated = ns.generate_narration(request)
            self.assertEqual(generated["hiss_checked_parts"], 1)
            self.assertEqual(generated["hiss_applied_parts"], 1)
            self.assertEqual(
                ns.load_narration_segment_manifest(generated["path"], request)[
                    "total_frames"
                ],
                2 * len(self.voice),
            )
            with self.assertRaises(ValueError):
                ns.load_narration_segment_manifest(
                    generated["path"], replace(request, hiss_mode="off")
                )
            script = mv.create_script(
                "[001 | V1]\nA fala.", {"V1": {"profile_id": "p"}}, request.engine
            )
            profile = {
                "p": {
                    "id": "p",
                    "sample_path": str(self.src),
                    "language": "portuguese",
                    "authorized": True,
                }
            }
            previous = script.to_dict()
            previous.pop("hiss_mode")
            self.assertEqual(mv.MultiVoiceScript.from_dict(previous).hiss_mode, "off")
            takes = []
            for mode in ("off", "forte", "forte"):
                script.hiss_mode = mode
                mv.generate_script_audio(
                    script,
                    profile,
                    request.project_path,
                    engine_fingerprint="fixture-build",
                )
                takes.append((script.lines[0].audio_path, script.lines[0].cache_hit))
            self.assertNotEqual(takes[0][0], takes[1][0])
            self.assertEqual([x[1] for x in takes], [False, False, True])
            self.assertTrue(np.any(samples(takes[0][0]) != samples(takes[1][0])))
            self.assertEqual(conn.getresponse.call_count, 4)
        self.assertEqual(original, self.src.read_bytes())
