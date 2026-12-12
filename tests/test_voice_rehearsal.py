from __future__ import annotations

import hashlib
import ast
import json
import os
from pathlib import Path
import tempfile
import unittest
import wave

from berofel.services.voice_rehearsal import (
    RehearsalCancelled, VoiceRehearsal, recover_interrupted_sessions,
)

NO_ASR = object()


def write_wav(path: Path, *, seconds: float = .2, rate: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(b"\x01\x00" * frames)


class VoiceRehearsalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "private-cache" / "voice_rehearsals"
        self.reference = self.base / "referência original.wav"
        write_wav(self.reference, seconds=12)
        self.original_hash = hashlib.sha256(self.reference.read_bytes()).hexdigest()

    def factory(self, *, recognized=None, fail_generate=False, fail_evaluate=False,
                cancelled=None, calls=None):
        calls = calls if calls is not None else []
        counter = {"value": 0}

        def generate(span, parameters, destination):
            counter["value"] += 1
            calls.append((span.index, dict(parameters)))
            # This proves the previous candidate and pending file were removed
            # before each next generation starts.
            self.assertEqual([], list(destination.parent.glob("*.wav")))
            self.assertFalse(destination.exists())
            if fail_generate:
                raise RuntimeError("falha simulada de geração")
            write_wav(destination)
            if cancelled is not None and counter["value"] == 1:
                cancelled["value"] = True
            return {"conditioning_mode": "audio+transcript",
                    "conditioning_verified": True,
                    "sampling_profile": parameters.get("sampling_profile", "steady")}

        def evaluate(candidate, expected, _info):
            self.assertEqual([candidate], list(candidate.parent.glob("*.wav")))
            if fail_evaluate:
                raise RuntimeError("falha simulada de avaliação")
            text = (None if recognized is NO_ASR else
                    recognized(counter["value"], expected)
                    if callable(recognized) else expected)
            return {"recognized_text": text, "prosody_status": "não avaliada",
                    "identity_status": "não avaliada", "confidence": "timestamps indisponíveis"}

        return generate, evaluate, calls

    def new_session(self, generate, evaluate, **kwargs):
        return VoiceRehearsal(self.reference, "Primeira fala. Segunda fala?",
            engine="qwen3-tts-local", runtime_fingerprint="model-hash-test-only",
            generate=generate, evaluate=evaluate, root=self.root, **kwargs)

    def test_three_real_simulated_attempts_never_overlap_and_accept_is_new_file(self):
        generate, evaluate, calls = self.factory(
            recognized=lambda count, expected: "palavra errada" if count == 1 else expected)
        session = self.new_session(generate, evaluate, max_attempts=5)
        result = session.run(initial_parameters={"sampling_profile": "steady"},
                             supported_parameters={"sampling_profile"})
        self.assertEqual(3, len(calls))
        self.assertEqual("natural", calls[1][1]["sampling_profile"])
        self.assertTrue(Path(result["preview_path"]).is_file())
        self.assertEqual(self.original_hash, hashlib.sha256(self.reference.read_bytes()).hexdigest())
        destination = self.base / "narração final.wav"
        accepted = session.accept(destination)
        self.assertTrue(Path(accepted["path"]).is_file())
        self.assertFalse(Path(result["preview_path"]).exists())
        self.assertEqual(self.original_hash, hashlib.sha256(self.reference.read_bytes()).hexdigest())
        report = Path(result["report_path"])
        payload = json.loads(report.read_text(encoding="utf-8"))
        self.assertNotIn(str(self.reference), report.read_text(encoding="utf-8"))
        self.assertEqual("accepted", payload["status"])
        self.assertEqual(2, len(payload["segments"]))
        self.assertEqual("não avaliada", payload["segments"][0]["attempts"][0]["diagnosis"]["prosody_status"])

    def test_retry_only_selected_failed_segment(self):
        generate, evaluate, calls = self.factory(
            recognized=lambda count, expected: "palavra errada" if count == 1 else expected)
        session = self.new_session(generate, evaluate, max_attempts=3)
        result = session.run()
        self.assertEqual([0, 1], [call[0] for call in calls])
        updated = session.retry_segment(0, supported_parameters={"sampling_profile"})
        self.assertEqual([0, 1, 0], [call[0] for call in calls])
        self.assertTrue(Path(updated["preview_path"]).is_file())
        session.cleanup()
        self.assertEqual(self.original_hash, hashlib.sha256(self.reference.read_bytes()).hexdigest())

    def test_cancel_generation_failure_and_evaluation_failure_clean_attempts(self):
        cancelled = {"value": False}
        generate, evaluate, _ = self.factory(cancelled=cancelled)
        session = self.new_session(generate, evaluate, cancel=lambda: cancelled["value"])
        with self.assertRaises(RehearsalCancelled):
            session.run()
        self.assertFalse(list(session.folder.glob("*.wav")))
        self.assertEqual("cancelled", json.loads(session.manifest_path.read_text())["status"])

        for option in ("fail_generate", "fail_evaluate"):
            kwargs = {option: True}
            generate, evaluate, _ = self.factory(**kwargs)
            session = self.new_session(generate, evaluate)
            with self.assertRaises(RuntimeError):
                session.run()
            self.assertFalse(list(session.folder.glob("*.wav")))
            self.assertEqual("failed", json.loads(session.manifest_path.read_text())["status"])
            self.assertEqual(self.original_hash,
                             hashlib.sha256(self.reference.read_bytes()).hexdigest())

    def test_manual_retry_failure_cleans_preview_and_original_remains_unchanged(self):
        calls = {"count": 0}
        def generate(span, parameters, destination):
            calls["count"] += 1
            if calls["count"] == 3:
                write_wav(destination)
                raise RuntimeError("retry failed after writing pending")
            write_wav(destination)
            return {"sampling_profile": parameters.get("sampling_profile", "steady")}
        def evaluate(_path, expected, _info):
            return {"recognized_text": "conteúdo incorreto" if calls["count"] == 1 else expected}
        session = self.new_session(generate, evaluate, max_attempts=3)
        session.run(initial_parameters={"sampling_profile": "steady"})
        with self.assertRaises(RuntimeError):
            session.retry_segment(0, supported_parameters={"sampling_profile"})
        self.assertFalse(session.folder.joinpath("candidate.wav").exists())
        self.assertFalse(session.folder.joinpath("candidate.pending.wav").exists())
        self.assertEqual(self.original_hash, hashlib.sha256(self.reference.read_bytes()).hexdigest())
        self.assertEqual("failed", json.loads(session.manifest_path.read_text())["status"])

    def test_limit_is_bounded_and_no_asr_is_not_scored_as_text_failure(self):
        generate, evaluate, calls = self.factory(recognized=NO_ASR)
        session = self.new_session(generate, evaluate, max_attempts=50)
        self.assertEqual(8, session.max_attempts)
        result = session.run(initial_parameters={"sampling_profile": "natural"},
                             supported_parameters={"sampling_profile"})
        self.assertEqual(2, len(calls))
        first = result["segments"][0]["attempts"][0]["diagnosis"]["text"]
        self.assertFalse(first["available"])
        session.cleanup()

    def test_attempt_wav_is_removed_before_retry_and_cache_does_not_reuse_audio(self):
        generate, evaluate, calls = self.factory()
        first = self.new_session(generate, evaluate)
        result1 = first.run(initial_parameters={"sampling_profile": "steady"})
        first_preview = Path(result1["preview_path"])
        self.assertTrue(first_preview.exists())
        first.cleanup()
        second = self.new_session(generate, evaluate)
        result2 = second.run(initial_parameters={"sampling_profile": "natural"})
        self.assertNotEqual(result1["session_id"], result2["session_id"])
        self.assertEqual(4, len(calls))
        second.cleanup()

    def test_recovery_removes_only_session_children(self):
        outside = self.base / "keep.wav"
        write_wav(outside)
        self.root.mkdir(parents=True, exist_ok=True)
        interrupted = self.root / "interrupted"
        interrupted.mkdir()
        write_wav(interrupted / "candidate.wav")
        (interrupted / "session.json").write_text(json.dumps({
            "status": "awaiting_manual_approval"}), encoding="utf-8")
        (interrupted / ".rehearsal-transient.request.json").write_text(
            '{"private":"temporary request"}', encoding="utf-8")
        active = self.root / "active"
        active.mkdir()
        (active / "session.lock").write_text(str(os.getpid()), encoding="ascii")
        write_wav(active / "candidate.wav")
        (self.root / "notes.txt").write_text("keep", encoding="utf-8")
        report = recover_interrupted_sessions(self.root)
        self.assertEqual(1, report["removed"])
        self.assertTrue(outside.exists())
        self.assertTrue((self.root / "notes.txt").exists())
        self.assertTrue((interrupted / "session.json").exists())
        self.assertEqual("interrupted_recovered",
            json.loads((interrupted / "session.json").read_text())["status"])
        self.assertFalse((interrupted / ".rehearsal-transient.request.json").exists())
        self.assertTrue((active / "candidate.wav").exists())
        self.assertEqual(self.original_hash, hashlib.sha256(self.reference.read_bytes()).hexdigest())

    def test_measured_reference_pause_is_preserved_in_preview(self):
        generate, evaluate, _ = self.factory()
        session = self.new_session(generate, evaluate,
            reference_pause_after_seconds={0: 0.25})
        result = session.run(initial_parameters={"sampling_profile": "natural"})
        with wave.open(result["preview_path"], "rb") as preview:
            expected = int(0.2 * 24000) * 2 + int(0.25 * 24000) * 2 + int(0.2 * 24000) * 2
            self.assertEqual(expected, preview.getnframes() * preview.getsampwidth())
        self.assertEqual({"0": 0.25}, json.loads(session.manifest_path.read_text())[
            "reference_pause_after_seconds"])
        session.cleanup()

    def test_aligned_rhythm_difference_can_trigger_one_supported_retry(self):
        calls = []
        def generate(span, parameters, destination):
            self.assertFalse(list(destination.parent.glob("*.wav")))
            calls.append(dict(parameters))
            write_wav(destination)
            return {"sampling_profile": parameters.get("sampling_profile")}
        def evaluate(_path, expected, _info):
            difference = 40.0 if len(calls) == 1 else 0.0
            return {"recognized_text": expected,
                "rhythm_comparison": {"status": "aligned_word_sequence",
                    "wpm_difference_percent": difference,
                    "pause_position_mae_seconds": 0.0}}
        session = VoiceRehearsal(self.reference, "Uma frase completa.",
            engine="qwen3-tts-local", runtime_fingerprint="runtime-test",
            generate=generate, evaluate=evaluate, max_attempts=5, root=self.root)
        result = session.run(initial_parameters={"sampling_profile": "steady"},
            supported_parameters={"sampling_profile"})
        self.assertEqual(["steady", "natural"],
            [item["sampling_profile"] for item in calls])
        self.assertEqual(2, result["segments"][0]["best_attempt"])
        session.cleanup()

    def test_existing_destination_is_never_overwritten(self):
        generate, evaluate, _ = self.factory()
        session = self.new_session(generate, evaluate)
        session.run(initial_parameters={"sampling_profile": "natural"})
        destination = self.base / "already-there.wav"
        destination.write_bytes(b"preserve me")
        with self.assertRaises(ValueError):
            session.accept(destination)
        self.assertEqual(b"preserve me", destination.read_bytes())
        session.cleanup()

    def test_audio_playback_is_only_attached_to_explicit_listen_handler(self):
        source = (Path(__file__).parents[1] / "berofel" / "ui" /
                  "voice_rehearsal_dialog.py").read_text(encoding="utf-8")
        module = ast.parse(source)
        player_play_methods = []
        for node in ast.walk(module):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                       and item.func.attr == "play" and isinstance(item.func.value, ast.Attribute)
                       and item.func.value.attr == "_player" for item in ast.walk(node)):
                    player_play_methods.append(node.name)
        self.assertEqual(["_listen"], player_play_methods)


if __name__ == "__main__":
    unittest.main()
