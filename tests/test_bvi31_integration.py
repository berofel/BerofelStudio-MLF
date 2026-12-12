from __future__ import annotations

import hashlib
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from berofel.services.narration_service import NarrationRequest, _segment_request_signature
from berofel.services.voice_intelligence.bvi31.adapter import plan_script
from berofel.services.voice_intelligence.bvi31.performance import Directive


class BVI31PlanningTests(unittest.TestCase):
    def test_off_bypasses_planner(self):
        self.assertIsNone(plan_script("Olá.", mode="off"))

    def test_automatic_plan_covers_non_whitespace(self):
        text = "Você sabia? Finalmente deu certo!"
        plan = plan_script(text, mode="automatic", intensity=70)
        self.assertEqual("".join(text.split()), "".join(
            text[item["start"]:item["end"]] for item in plan["units"]).replace(" ", ""))
        self.assertGreaterEqual(len(plan["units"]), 2)

    def test_manual_style_overrides_auto_and_keeps_exact_offsets(self):
        text = "😀 Que notícia boa!"
        start = text.index("Que")
        item = Directive(start, len(text), "joy", .8, act="exclamation")
        plan = plan_script(text, mode="manual", directives=[item])
        unit = next(unit for unit in plan["units"] if unit["text"].startswith("Que"))
        self.assertEqual("joy", unit["style"])
        self.assertTrue(unit["manual"])
        self.assertEqual(start, unit["start"])

    def test_manual_unselected_units_are_neutral(self):
        text = "Primeira frase. Segunda frase."
        start = text.index("Segunda")
        plan = plan_script(text, mode="manual", style="joy", directives=[
            Directive(start, len(text), "sadness", 1.)])
        self.assertEqual("neutral", plan["units"][0]["style"])
        self.assertEqual("sadness", plan["units"][1]["style"])

    def test_question_act_resolved_even_when_neutral(self):
        plan = plan_script("Você sabe o que aconteceu?", mode="manual")
        self.assertIn(plan["units"][0]["act"], {"yes_no_question", "wh_question"})

    def test_continuation_not_forced_to_sentence_fall(self):
        plan = plan_script("Eu estava feliz, mas algo mudou.", mode="manual", style="joy")
        self.assertTrue(any(unit["act"] == "continuation" for unit in plan["units"]))

    def test_overlapping_manual_directives_rejected(self):
        text = "Uma frase inteira."
        with self.assertRaises(ValueError):
            plan_script(text, mode="manual", directives=[
                Directive(0, 12, "joy"), Directive(6, len(text), "sadness")])

    def test_invalid_source_script_change_cannot_reuse_old_offsets(self):
        text = "😀 Oi."
        with self.assertRaises(ValueError):
            plan_script(text, mode="manual", directives=[Directive(3, 4, "joy")])

    def test_intensity_zero_neural_request_is_neutral(self):
        plan = plan_script("Conseguimos!", mode="manual", style="euphoria", intensity=0)
        self.assertEqual("neutral", plan["units"][0]["neural_request"]["emotion"])
        self.assertEqual(0.0, plan["units"][0]["neural_request"]["strength"])

    def test_uncertain_automatic_neural_request_is_neutral(self):
        from berofel.services.voice_intelligence.bvi31.performance import neural_request
        self.assertEqual("neutral", neural_request("joy", .9, .19)["emotion"])

    def test_manual_emotion_does_not_require_auto_confidence(self):
        from berofel.services.voice_intelligence.bvi31.performance import neural_request
        result = neural_request("joy", .8, 0, manual=True)
        self.assertEqual("joy", result["emotion"])
        self.assertGreater(result["strength"], 0)

    def test_segment_signature_captures_bvi31_directives(self):
        base = NarrationRequest(text="Oi", voice="x", language="portuguese",
            consent=True, engine="qwen3-tts-purec-int8")
        acting = NarrationRequest(text="Oi", voice="x", language="portuguese",
            consent=True, engine="qwen3-tts-purec-int8", bvi31_enabled=True,
            interpretation_mode="manual", acting_directives=(Directive(0, 2, "joy"),))
        self.assertNotEqual(_segment_request_signature(base),
                            _segment_request_signature(acting))

    def test_auto_studio_invalidates_only_its_enabled_signature(self):
        base = NarrationRequest(text='Oi', voice='x', language='portuguese',
            consent=True, engine='qwen3-tts-purec-int8', bvi31_enabled=True,
            interpretation_mode='manual')
        enabled = NarrationRequest(text='Oi', voice='x', language='portuguese',
            consent=True, engine='qwen3-tts-purec-int8', bvi31_enabled=True,
            interpretation_mode='manual', auto_studio_enabled=True)
        self.assertNotEqual(_segment_request_signature(base),
                            _segment_request_signature(enabled))

    def test_plan_hash_changes_when_script_changes(self):
        a = plan_script("Olá.", mode="automatic")
        b = plan_script("Olá!", mode="automatic")
        self.assertNotEqual(a["source_sha256"], b["source_sha256"])

    def test_demo_harness_does_not_treat_missing_assets_as_available(self):
        from scripts.bvi31_demo import inspect_local_assets
        with tempfile.TemporaryDirectory(prefix="bvi31-no-assets-") as folder:
            statuses = inspect_local_assets(Path(folder))
        self.assertTrue(statuses)
        self.assertTrue(all(not item["available"] for item in statuses.values()))


class BVI31AudioSafetyTests(unittest.TestCase):
    def test_output_processing_preserves_source_and_exact_duration(self):
        from berofel.services.voice_intelligence.bvi31.adapter import process_unit_wav
        from berofel.services.voice_intelligence.bvi31.pitch_probe import probe_pitch_capabilities
        ffmpeg = Path(__file__).resolve().parents[1] / "tools" / "ffmpeg" / "ffmpeg.exe"
        if not ffmpeg.is_file():
            self.skipTest("FFmpeg empacotado ausente")
        sr = 24000
        t = np.arange(sr * 2, dtype=np.float32) / sr
        pcm = (.15 * np.sin(2 * np.pi * 160 * t)).astype("<f4")
        with tempfile.TemporaryDirectory(prefix="bvi31-test-") as folder:
            source = Path(folder) / "source.wav"
            with wave.open(str(source), "wb") as out:
                out.setnchannels(1); out.setsampwidth(2); out.setframerate(sr)
                out.writeframes(np.clip(pcm * 32768, -32768, 32767).astype("<i2").tobytes())
            before = hashlib.sha256(source.read_bytes()).hexdigest()
            caps = probe_pitch_capabilities(str(ffmpeg), cache_dir=Path(folder) / "probe-cache")
            unit = {"directive": None, "style": "joy", "act": "celebration",
                    "intensity": 1., "neural_request": {"emotion": "joy"}}
            result = process_unit_wav(source, unit, ffmpeg=str(ffmpeg), capabilities=caps)
            self.assertEqual(before, hashlib.sha256(source.read_bytes()).hexdigest())
            with wave.open(result["path"], "rb") as final:
                self.assertEqual(sr * 2, final.getnframes())
            self.assertIn(result["status"], {"processed", "no_change"})
            self.assertIn(result["report"]["pitch"].get("reason"),
                          {"rendered_after_signal_probe", "acoustic_proxy_only", "no_change",
                           "effect_not_measured_raw_preserved", "dynamic_not_verified", None})

    def test_missing_emotion_assets_resolve_to_explicit_neutral_fallback(self):
        from berofel.services.voice_intelligence.emotion_conditioning import resolve_emotional_profile
        with tempfile.TemporaryDirectory(prefix="bvi31-assets-") as folder:
            root = Path(folder); neutral = root / "neutral.bin"
            vector = np.zeros(1024, dtype=np.float32); vector[0] = 1
            neutral.write_bytes(vector.astype("<f4").tobytes())
            result = resolve_emotional_profile(neutral, emotion="anger", intensity=100,
                fidelity_priority=100, cache_root=root / "cache", direction_dir=root / "empty")
            self.assertEqual("neutral_fallback", result["mode"])
            self.assertEqual("unavailable", result["source_type"])
            self.assertTrue(Path(result["path"]).samefile(neutral))

    def test_anger_resolver_uses_official_dir_ang_name(self):
        from berofel.services.voice_intelligence.emotion_conditioning import resolve_emotional_profile
        from berofel.services.voice_intelligence.speaker_fingerprint import read_purec_xvector
        with tempfile.TemporaryDirectory(prefix="bvi31-anger-map-") as folder:
            root = Path(folder); neutral = root / "neutral.bin"; directions = root / "directions"
            directions.mkdir()
            base = np.zeros(1024, dtype="<f4"); base[0] = 1
            target = np.zeros(1024, dtype="<f4"); target[1] = 1
            decoy = np.zeros(1024, dtype="<f4"); decoy[2] = 1
            neutral.write_bytes(base.tobytes())
            (directions / "dir_ang.bin").write_bytes(target.tobytes())
            (directions / "dir_anger.bin").write_bytes(decoy.tobytes())
            result = resolve_emotional_profile(neutral, emotion="anger", intensity=100,
                fidelity_priority=0, cache_root=root / "cache", direction_dir=directions)
            vector = np.asarray(read_purec_xvector(result["path"]))
            self.assertEqual("upstream_emotion_direction", result["source_type"])
            self.assertGreater(vector[1], vector[2])


@unittest.skipUnless(__import__("importlib").util.find_spec("PySide6"),
                     "PySide6 indisponível")
class BVI31PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        cls.original_settings_dir = Path(QSettings(
            QSettings.Format.IniFormat, QSettings.Scope.UserScope,
            "Berofel", "BerofelStudio").fileName()).parent
        cls.settings_dir = tempfile.TemporaryDirectory(prefix="bvi31-ui-settings-")
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                          cls.settings_dir.name)
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        from PySide6.QtCore import QSettings
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                          str(cls.original_settings_dir))
        cls.settings_dir.cleanup()

    def _panel(self):
        from unittest.mock import patch
        from berofel.ui.narration_panel import NarrationPanel
        stack = self.enterContext(patch("berofel.services.qwen3_tts_local.is_ready", return_value=False))
        self.enterContext(patch("berofel.services.qwen3_native_tts.is_ready", return_value=False))
        self.enterContext(patch("berofel.services.qwen3_purec_tts.is_ready", return_value=False))
        return NarrationPanel()

    def test_manual_selection_uses_utf16_offsets_and_adds_real_directive(self):
        panel = self._panel()
        try:
            from PySide6.QtGui import QTextCursor
            text = "😀 Que bom!"
            panel.text.setPlainText(text)
            panel.interpretation_mode.setCurrentIndex(
                panel.interpretation_mode.findData("manual"))
            panel.acting_directive_style.setCurrentIndex(
                panel.acting_directive_style.findData("joy"))
            cursor = panel.text.textCursor()
            cursor.setPosition(3)
            cursor.setPosition(11, QTextCursor.MoveMode.KeepAnchor)
            panel.text.setTextCursor(cursor)
            panel._add_acting_directive()
            self.assertEqual((2, len(text)),
                (panel._bvi31_directives[0].start, panel._bvi31_directives[0].end))
            self.assertEqual("joy", panel._bvi31_directives[0].style)
        finally:
            panel.close()

    def test_editing_script_invalidates_manual_offsets(self):
        panel = self._panel()
        try:
            panel.text.setPlainText("Boa notícia!")
            panel._bvi31_directives.append(Directive(0, 12, "joy"))
            panel._bvi31_script_hash = "stale"
            panel.text.insertPlainText("!")
            self.assertEqual([], panel._bvi31_directives)
        finally:
            panel.close()

    def test_manual_controls_are_visible_only_for_manual_mode(self):
        panel = self._panel()
        try:
            panel.interpretation_mode.setCurrentIndex(
                panel.interpretation_mode.findData("manual"))
            self.assertFalse(panel.acting_add_directive.isHidden())
            panel.interpretation_mode.setCurrentIndex(
                panel.interpretation_mode.findData("automatic"))
            self.assertTrue(panel.acting_add_directive.isHidden())
        finally:
            panel.close()

    def test_auto_studio_toggle_is_visible_and_enabled_by_default(self):
        panel = self._panel()
        try:
            self.assertFalse(panel.auto_studio_enabled.isHidden())
            self.assertTrue(panel.auto_studio_enabled.isChecked())
            self.assertIn('Auto Studio', panel.auto_studio_enabled.text())
            self.assertEqual(panel.auto_studio_version.currentData(), '3.3')
            self.assertEqual(panel.auto_studio_version.count(), 2)
        finally:
            panel.close()


if __name__ == "__main__":
    unittest.main()
