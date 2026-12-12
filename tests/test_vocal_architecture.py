import unittest

from berofel.services.voice_intelligence.vocal_architecture import (
    group_adjacent_units, profile_review,
)


def unit(index, start, end, text, *, style="neutral", act="statement",
         emotion="neutral", intensity=0.5, manual=False, hard_break=False):
    return {
        "index": index, "start": start, "end": end, "text": text,
        "style": style, "act": act, "emotion": emotion,
        "intensity": intensity, "manual": manual,
        "hard_break_before": hard_break,
        "neural_request": {"emotion": emotion, "strength": 0.0},
        "pause_target_ms": 250,
    }


class VocalArchitectureTests(unittest.TestCase):
    def test_compatible_adjacent_phrases_become_one_exact_request(self):
        text = "Primeira frase. Segunda frase!"
        groups = group_adjacent_units([
            unit(0, 0, 14, "Primeira frase."),
            unit(1, 15, 30, "Segunda frase!"),
        ], text)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["text"], text)
        self.assertEqual(groups[0]["source_unit_indices"], [0, 1])
        self.assertEqual(groups[0]["source_unit_count"], 2)

    def test_style_or_act_change_keeps_request_boundary(self):
        text = "Pergunta? Resposta."
        groups = group_adjacent_units([
            unit(0, 0, 9, "Pergunta?", act="question"),
            unit(1, 10, 19, "Resposta."),
        ], text)
        self.assertEqual([item["source_unit_indices"] for item in groups], [[0], [1]])

    def test_manual_or_explicit_hard_break_is_not_grouped(self):
        text = "Fala um. Fala dois."
        groups = group_adjacent_units([
            unit(0, 0, 8, "Fala um."),
            unit(1, 9, 19, "Fala dois.", manual=True),
        ], text)
        self.assertEqual(len(groups), 2)
        groups = group_adjacent_units([
            unit(0, 0, 8, "Fala um."),
            unit(1, 9, 19, "Fala dois.", hard_break=True),
        ], text)
        self.assertEqual(len(groups), 2)

    def test_character_limit_preserves_order_and_text(self):
        text = "A" * 20 + " " + "B" * 20
        groups = group_adjacent_units([
            unit(0, 0, 20, "A" * 20),
            unit(1, 21, 41, "B" * 20),
        ], text, max_characters=30)
        self.assertEqual(len(groups), 2)
        self.assertEqual(" ".join(group["text"] for group in groups), text)

    def test_short_voice_profile_is_review_only_not_blocking(self):
        result = profile_review({
            "duration": 3.1, "active_fraction": 1.7 / 3.1,
            "source_duration": 6.1, "selected_start": 3.0,
            "cache_hit": True,
        }, sample_sha256="a" * 64)
        self.assertEqual(result["status"], "review_short_reference")
        self.assertAlmostEqual(result["useful_speech_seconds"], 1.7, places=2)
        self.assertFalse(result["blocking"])
        self.assertTrue(result["analysis_cache_hit"])

    def test_longer_reference_remains_usable(self):
        result = profile_review({
            "duration": 8, "active_fraction": 0.75, "source_duration": 8,
        })
        self.assertEqual(result["status"], "usable")


if __name__ == "__main__":
    unittest.main()
