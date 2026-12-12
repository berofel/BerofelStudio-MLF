"""Conservative, deterministic style resolution and applied audio targets."""
from __future__ import annotations

from collections import Counter
import math

PROSODY_VERSION = 1

# speed, max residual pitch (semitones), max residual gain (dB), pause target
# These are editable engineering defaults, not universal emotion measurements.
STYLE_TARGETS = {
    "neutral": (1.00, 0.0, 0.0, 250),
    "joy": (1.04, 0.5, 1.0, 220),
    "euphoria": (1.08, 0.8, 2.0, 160),
    "humor": (1.00, 0.3, 0.5, 280),
    "suspense": (0.92, -0.4, -1.0, 480),
    "fear": (1.04, 0.5, 0.5, 250),
    "sadness": (0.92, -0.5, -1.5, 450),
    "anger": (1.04, 0.3, 2.0, 180),
    "surprise": (1.03, 0.5, 0.5, 220),
    "sarcasm": (0.98, 0.0, 0.0, 350),
    "authority": (0.97, -0.2, 1.0, 300),
    "serenity": (0.92, 0.0, -1.0, 450),
    "documentary": (0.98, 0.0, 0.0, 300),
    "educational": (0.96, 0.0, 0.0, 300),
    "terror": (1.02, 0.3, 0.0, 480),
    "melancholy": (0.94, -0.3, -1.0, 420),
    "indignation": (1.03, 0.2, 1.5, 200),
    "enthusiasm": (1.05, 0.6, 1.5, 200),
    "publicity": (1.04, 0.4, 1.0, 220),
}

STYLE_NEURAL_EMOTION = {
    "neutral": "neutral", "joy": "joy", "euphoria": "joy",
    "humor": "joy", "suspense": "fear", "fear": "fear",
    "sadness": "sadness", "anger": "anger", "surprise": "surprise",
    "sarcasm": "neutral", "authority": "neutral", "serenity": "neutral",
    "documentary": "neutral", "educational": "neutral", "terror": "fear",
    "melancholy": "sadness", "indignation": "anger",
    "enthusiasm": "joy", "publicity": "joy",
}


def resolve_style(text: str, *, mode: str, selected_style: str = "neutral",
                  interpretation: dict | None = None) -> str:
    """Choose manual style or the strongest high-confidence deterministic cue."""
    if mode == "off":
        return "neutral"
    if mode == "manual":
        style = str(selected_style or "neutral").strip().casefold()
        if style not in STYLE_TARGETS:
            raise ValueError(f"Estilo de narração não reconhecido: {style}.")
        return style
    if mode != "automatic":
        raise ValueError("Modo de interpretação deve ser off, automatic ou manual.")
    plan = interpretation
    if not isinstance(plan, dict):
        from .narrative_interpreter import plan_narrative_interpretation
        plan = plan_narrative_interpretation(text)
    votes: list[str] = []
    for sentence in plan.get("sentences") or ():
        if not isinstance(sentence, dict):
            continue
        style = str(sentence.get("style") or "neutral").casefold()
        if style == "humorous":
            style = "humor"
        style_conf = float(sentence.get("style_confidence") or 0.0)
        emotion = str(sentence.get("emotion") or "neutral").casefold()
        confidence = float(sentence.get("confidence") or 0.0)
        if style in STYLE_TARGETS and style not in {"neutral", "joy", "sadness", "fear", "anger", "surprise", "humor"} and style_conf >= .60:
            votes.append(style)
        elif emotion in STYLE_TARGETS and emotion != "neutral" and confidence >= .65:
            votes.append(emotion)
        elif style in STYLE_TARGETS and style != "neutral" and style_conf >= .65:
            votes.append(style)
    if not votes:
        return "neutral"
    counts = Counter(votes)
    return sorted(counts, key=lambda item: (-counts[item], item))[0]


def neural_emotion_for_style(style: str) -> str:
    key = str(style or "neutral").casefold()
    try:
        return STYLE_NEURAL_EMOTION[key]
    except KeyError as exc:
        raise ValueError(f"Estilo sem mapeamento emocional: {key}.") from exc


def plan_prosody(style: str, intensity: int | float, *,
                 baseline_wpm: float | None = None,
                 generated_wpm: float | None = None,
                 reference_f0: float | None = None,
                 generated_f0: float | None = None,
                 existing_pause_ms: float | None = None) -> dict:
    """Return bounded targets and only DSP operations supported by evidence."""
    key = str(style or "neutral").casefold()
    if key not in STYLE_TARGETS:
        raise ValueError(f"Estilo de narração não reconhecido: {key}.")
    amount = float(intensity) / 100.0
    if not math.isfinite(amount) or not 0.0 <= amount <= 1.0:
        raise ValueError("Intensidade deve ficar entre 0 e 100.")
    speed, pitch, gain, pause = STYLE_TARGETS[key]
    speed_target = 1.0 + amount * (speed - 1.0)
    applied_speed = 1.0
    speed_note = 'Sem baseline WPM comparável; velocidade original preservada.'
    if (baseline_wpm is not None and generated_wpm is not None and
            math.isfinite(baseline_wpm) and math.isfinite(generated_wpm) and
            baseline_wpm > 0 and generated_wpm > 0):
        target_wpm = baseline_wpm * speed_target
        ratio = target_wpm / generated_wpm
        if abs(ratio - 1.0) >= .03:
            applied_speed = max(.92, min(1.08, ratio))
            speed_note = 'Velocidade corrigida em relação ao baseline WPM medido.'
        else:
            applied_speed = 1.0
            speed_note = 'Taxa observada está dentro de 3%; velocidade preservada.'
    target_pitch = pitch * amount
    applied_pitch = 0.0
    pitch_reason = "F0 comparável ainda não foi fornecido; pitch preservado."
    if (reference_f0 is not None and generated_f0 is not None and
            math.isfinite(reference_f0) and math.isfinite(generated_f0) and
            reference_f0 > 0 and generated_f0 > 0):
        target_f0 = reference_f0 * (2.0 ** (target_pitch / 12.0))
        residual = 12.0 * math.log2(target_f0 / generated_f0)
        if abs(residual) > .15:
            applied_pitch = max(-.8, min(.8, residual))
            pitch_reason = "Pitch residual estimado com F0 válido."
        else:
            pitch_reason = "Pitch dentro da margem; nenhuma correção aplicada."
    target_pause = pause * amount
    pause_known = (existing_pause_ms is not None and
                   math.isfinite(float(existing_pause_ms)) and
                   float(existing_pause_ms) >= 0.0)
    existing = max(0.0, float(existing_pause_ms)) if pause_known else None
    extra_pause = (max(0.0, min(600.0, target_pause - existing))
                   if existing is not None else 0.0)
    actual_gain = max(-2.0, min(2.0, gain * amount))
    operations = []
    if abs(applied_speed - 1.0) >= .005:
        operations.append("tempo")
    if abs(applied_gain := actual_gain) >= .05:
        operations.append("gain")
    if abs(applied_pitch) >= .15:
        operations.append("pitch_requires_formant_preserving_filter")
    if extra_pause >= 10:
        operations.append("planned_pause")
    return {
        "version": PROSODY_VERSION, "style": key, "intensity": int(round(amount * 100)),
        "target_speed": speed_target, "applied_speed": applied_speed,
        "speed_note": speed_note,
        "target_pitch_shift": target_pitch, "applied_pitch_shift": applied_pitch,
        "pitch_note": pitch_reason,
        "target_energy_gain_db": gain * amount, "applied_energy_gain_db": applied_gain,
        "target_pause_ms": target_pause, "existing_pause_ms": existing,
        "pause_measurement_available": pause_known,
        "additional_pause_ms": extra_pause,
        "applied_operations": operations,
    }
