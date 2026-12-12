"""Conservative profile review and adjacent request grouping.

This module records deterministic facts about a local voice profile and
coalesces only adjacent BVI units whose effective request is identical. It
does not infer identity or claim perceptual quality.
"""
from __future__ import annotations

from hashlib import sha256
import json
import math
from typing import Iterable


PROFILE_SCHEMA = "vocal-profile-review-v1"
GROUPING_SCHEMA = "adjacent-synthesis-groups-v1"
MIN_USEFUL_SPEECH_SECONDS = 3.0
MAX_GROUP_CHARACTERS = 360


def _canonical_hash(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return sha256(payload).hexdigest()


def profile_review(report: dict, *, sample_sha256: str = "") -> dict:
    """Return a non-blocking review summary from the existing cached report."""
    if not isinstance(report, dict):
        raise ValueError("Relatório de referência inválido")
    vad_active = report.get("active_seconds")
    if vad_active is None and report.get("active_fraction") is not None:
        vad_active = float(report.get("duration", 0.0)) * float(report["active_fraction"])
    audible = report.get("audible_signal_seconds")
    available = [float(value) for value in (vad_active, audible)
                 if value is not None and math.isfinite(float(value)) and float(value) >= 0]
    useful = min(available) if available else None
    metric = ("conservative_min_vad_and_audible" if len(available) == 2 else
              "vad_active_fraction" if vad_active is not None else
              "above_silence_floor")
    if useful is None or not math.isfinite(float(useful)) or float(useful) < 0:
        useful = None
    duration = report.get("source_duration", report.get("duration"))
    if duration is not None and (not math.isfinite(float(duration)) or float(duration) < 0):
        duration = None
    status = ("review_short_reference" if useful is not None and
              useful < MIN_USEFUL_SPEECH_SECONDS else "usable")
    return {
        "schema": PROFILE_SCHEMA,
        "status": status,
        "useful_speech_seconds": round(float(useful), 3) if useful is not None else None,
        "useful_speech_measure": metric,
        "source_duration_seconds": round(float(duration), 3) if duration is not None else None,
        "selected_start_seconds": round(float(report.get("selected_start", 0.0)), 3),
        "selected_duration_seconds": round(float(report.get("duration", 0.0)), 3),
        "sample_sha256": sample_sha256 or report.get("source_sha256"),
        "analysis_cache_hit": bool(report.get("cache_hit")),
        "blocking": False,
        "identity_claim": False,
    }


def _group_key(unit: dict) -> str:
    neural = unit.get("neural_request") or {}
    directive = unit.get("directive")
    # Manual text spans may encode a deliberate acting boundary, even if the
    # resulting emotion token happens to be equal.
    if unit.get("manual") or directive or unit.get("focus_offsets"):
        return ""
    return _canonical_hash({
        "style": unit.get("style"), "emotion": unit.get("emotion"),
        "act": unit.get("act"), "intensity": round(float(unit.get("intensity", 0)), 6),
        "neural_request": neural,
    })


def group_adjacent_units(units: Iterable[dict], source_text: str, *,
                         max_characters: int = MAX_GROUP_CHARACTERS) -> list[dict]:
    """Group compatible neighbours without reordering or dropping source text.

    An explicit pause, manual directive, or difference in style/act/conditioning
    keeps a hard boundary. Grouped records retain the original unit indexes.
    """
    items = list(units)
    if not items:
        return []
    if max_characters < 1:
        raise ValueError("Limite de caracteres inválido")
    out: list[dict] = []
    pending: list[dict] = []

    def emit():
        if not pending:
            return
        first, last = pending[0], pending[-1]
        record = dict(first)
        record.update({
            "index": int(first["index"]),
            "start": int(first["start"]), "end": int(last["end"]),
            "text": source_text[int(first["start"]):int(last["end"])],
            "source_unit_indices": [int(unit["index"]) for unit in pending],
            "source_unit_count": len(pending),
            # The boundary after the combined request is the only external
            # pause to apply; natural sentence punctuation remains in text.
            "pause_target_ms": int(last.get("pause_target_ms", 0)),
            "grouping_schema": GROUPING_SCHEMA,
        })
        if not record["text"].strip():
            raise ValueError("Agrupamento produziu texto vazio")
        out.append(record)
        pending.clear()

    previous = None
    for unit in items:
        start, end = int(unit["start"]), int(unit["end"])
        if not 0 <= start < end <= len(source_text):
            raise ValueError("Offsets BVI inválidos")
        if previous is not None and int(previous["end"]) > start:
            raise ValueError("Unidades BVI sobrepostas ou fora de ordem")
        key = _group_key(unit)
        if pending:
            prior = pending[-1]
            prior_key = _group_key(prior)
            candidate_chars = end - int(pending[0]["start"])
            hard_boundary = (
                not key or not prior_key or key != prior_key or
                bool(unit.get("hard_break_before")) or
                candidate_chars > max_characters or
                int(unit["start"]) < int(prior["end"])
            )
            if hard_boundary:
                emit()
        pending.append(unit)
        previous = unit
    emit()
    return out
