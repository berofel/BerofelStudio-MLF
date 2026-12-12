"""Validated, opt-in Qwen sampling profiles."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SamplingProfile:
    identifier: str
    label: str
    temperature: float
    python_temperature: float
    top_k: int
    top_p: float
    repetition_penalty: float


STEADY = SamplingProfile("steady", "Padrão do Qwen", 0.50, 0.90, 50, 1.00, 1.05)
NATURAL = SamplingProfile(
    "natural", "Naturalidade experimental", 0.65, 1.00, 50, 1.00, 1.05,
)
PROFILES = {profile.identifier: profile for profile in (STEADY, NATURAL)}


def get_sampling_profile(identifier: str) -> SamplingProfile:
    try:
        return PROFILES[str(identifier)]
    except KeyError as exc:
        raise ValueError("Perfil de amostragem do Qwen desconhecido.") from exc
