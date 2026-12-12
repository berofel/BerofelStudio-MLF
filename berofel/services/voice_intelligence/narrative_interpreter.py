"""Deterministic PT-BR narrative and prosody planning (no model or network).

The result is advisory metadata. It does not claim to steer Qwen: the installed
Pure C server has no validated per-sentence prosody/emotion control contract.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re
import unicodedata

INTERPRETER_VERSION = 2

_SENTENCE_BREAK = re.compile(r"[.!?\n]+", re.UNICODE)
_WORD = re.compile(r"[\wÀ-ÿ]+", re.UNICODE)
_ABBREVIATIONS = {"dr.", "dra.", "sr.", "sra.", "av.", "etc.", "prof.", "profa."}

# Small, intentionally conservative vocabulary. A token is evidence, never a
# universal label; negation and contradictory cues reduce confidence.
_CUES = {
    "joy": ("feliz", "alegre", "conseguimos", "consegui", "adorei", "maravilhoso", "ótimo", "incrível", "funcionou", "vitória"),
    "sadness": ("triste", "saudade", "adeus", "perdi", "perda", "lamento", "sozinho", "chorar", "falhou"),
    "fear": ("medo", "assustado", "perigo", "ameaça", "passos", "silêncio", "socorro", "terror"),
    "anger": ("raiva", "furioso", "absurdo", "inaceitável", "irritado", "revoltante"),
    "surprise": ("surpresa", "surpreso", "inesperado", "espere", "como assim", "não acredito"),
    "curiosity": ("como funciona", "por que", "qual", "vamos conhecer", "descobrir", "investigar"),
    "confidence": ("garanto", "com certeza", "comprovado", "preste atenção", "precisamos resolver"),
    "humor": ("engraçado", "piada", "brincadeira", "aparentemente discordou", "que beleza"),
}
_NEGATORS = {"nao", "nunca", "jamais", "nem"}
_INTENSIFIERS = {"muito", "extremamente", "realmente", "totalmente", "demais", "tão"}
_NEGATIVE_CUES = {"perdi", "perda", "falhou", "problema", "terrível", "adeus", "medo", "perigo"}

# Interpretive styles are kept separate from the basic emotion label. These
# lexical patterns are advisory signals, not a semantic or acoustic model.
_SUSPENSE_CUES = (
    "de repente", "lentamente", "do outro lado", "alguma coisa",
    "escutei um barulho", "ouvi os passos", "não sabia o que fazer",
    "tudo estava silencioso", "tudo estava em silêncio",
)
_IRONY_POSITIVE_CUES = ("que maravilha", "que beleza", "ótimo", "incrível", "perfeito")
_IRONY_MARKERS = ("só que não", "claro que não", "imagina", "mal sabia eu")
_EUPHORIA_CUES = ("conseguimos", "finalmente", "vitória", "deu certo", "funcionou", "incrível")

_PROSODY = {
    "neutral": (1.00, 1.00, 1.00), "joy": (1.04, 1.15, 1.00),
    "sadness": (0.93, 0.82, 1.20), "fear": (1.02, 1.18, 1.16),
    "anger": (1.04, 1.20, 0.92), "surprise": (1.03, 1.20, 1.05),
    "curiosity": (0.99, 1.08, 1.05), "confidence": (0.98, 0.92, 1.00),
    "humor": (1.00, 1.12, 1.15),
}
_STYLE_PROSODY = {
    "suspense": (0.90, 0.82, 1.25),
    "euphoria": (1.08, 1.28, 0.92),
    "sarcasm": (1.00, 1.08, 1.10),
}


def _fold(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(ch for ch in value if not unicodedata.combining(ch))


def _tokens(value: str) -> list[str]:
    return _WORD.findall(_fold(value))


def sentence_spans(source: str) -> list[tuple[int, int, str]]:
    """Split at sentence punctuation while preserving exact source offsets."""
    spans: list[tuple[int, int, str]] = []
    cursor = 0
    for match in _SENTENCE_BREAK.finditer(source):
        mark = match.group()
        end = match.end()
        if mark == "\n" or "\n" in mark:
            boundary = end
        else:
            before = source[max(cursor, match.start() - 6):match.start() + 1]
            if any(_fold(before).endswith(_fold(abbr)) for abbr in _ABBREVIATIONS):
                continue
            if (source[match.start():match.start() + 1] == "." and
                    match.start() > 0 and end < len(source) and
                    source[match.start() - 1].isdigit() and source[end].isdigit()):
                continue
            if end < len(source) and not source[end].isspace():
                continue
            boundary = end
        left = cursor
        right = boundary
        while left < right and source[left].isspace():
            left += 1
        while right > left and source[right - 1].isspace():
            right -= 1
        if right > left:
            spans.append((left, right, source[left:right]))
        cursor = boundary
    left = cursor
    right = len(source)
    while left < right and source[left].isspace():
        left += 1
    while right > left and source[right - 1].isspace():
        right -= 1
    if right > left:
        spans.append((left, right, source[left:right]))
    return spans


@dataclass(frozen=True)
class SentencePlan:
    index: int
    start: int
    end: int
    text: str
    emotion: str
    style: str
    style_confidence: float
    confidence: float
    valence: float
    arousal: float
    dominance: float
    narrative_state: str
    speed_target: float
    melodic_range_target: float
    pause_target: float
    evidence: tuple[str, ...]


def _state(text: str, index: int, count: int) -> str:
    tokens = _tokens(text)
    words = set(tokens)
    folded = _fold(text)
    if any(marker in folded for marker in ("resumindo", "por fim", "em conclusao", "para concluir")):
        return "conclusion"
    if "?" in text or (tokens and tokens[0] in {"como", "qual", "quando", "onde", "quem", "por"}):
        return "question"
    if any(marker in folded for marker in ("a resposta", "porque", "isso acontece", "o motivo")):
        return "explanation"
    if index == 0 and count > 1:
        return "introduction"
    return "development"


def _score(text: str) -> tuple[str, float, float, float, float, tuple[str, ...]]:
    tokens = _tokens(text)
    token_set = set(tokens)
    folded = _fold(text)
    scores = {name: 0.0 for name in _CUES}
    evidence: list[str] = []
    for emotion, cues in _CUES.items():
        for cue in cues:
            cue_tokens = _tokens(cue)
            if len(cue_tokens) > 1:
                found = " ".join(cue_tokens) in " ".join(tokens)
                positions = [i for i in range(len(tokens) - len(cue_tokens) + 1)
                             if tokens[i:i + len(cue_tokens)] == cue_tokens] if found else []
            else:
                positions = [i for i, token in enumerate(tokens) if token == cue_tokens[0]]
            for position in positions:
                negated = any(token in _NEGATORS for token in tokens[max(0, position - 3):position])
                intensity = 1.25 if any(token in _INTENSIFIERS for token in tokens[max(0, position - 2):position]) else 1.0
                score = intensity * (-0.7 if negated else 1.0)
                # Irony is only a weak negative cue when a positive expression
                # co-occurs with explicit loss/failure; it never forces a label.
                if emotion == "joy" and token_set.intersection(_NEGATIVE_CUES):
                    score *= 0.15
                scores[emotion] += score
                evidence.append(f"{emotion}:{cue}" + (":negated" if negated else ""))
    if "!" in text and max(scores.values(), default=0) > 0:
        for name in ("joy", "anger", "surprise", "fear"):
            scores[name] += 0.12
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    name, best = ranked[0]
    second = ranked[1][1]
    if best < 0.85:
        name = "neutral"
        confidence = 0.35
    else:
        # A heuristic certainty indicator, not a calibrated probability.
        confidence = min(0.95, 0.45 + 0.18 * best + 0.12 * max(0.0, best - second))
        if best - second < 0.25:
            confidence = min(confidence, 0.58)
    positive = sum(scores[key] for key in ("joy", "humor", "confidence", "curiosity"))
    negative = sum(scores[key] for key in ("sadness", "fear", "anger"))
    valence = max(-1.0, min(1.0, (positive - negative) / max(1.0, positive + negative)))
    arousal = 0.40 + min(0.45, 0.12 * best) if name != "neutral" else 0.40
    if name in {"anger", "fear", "surprise"}:
        arousal = min(1.0, arousal + 0.12)
    dominance = 0.78 if name == "anger" else 0.72 if name == "confidence" else 0.25 if name in {"fear", "sadness"} else 0.5
    return name, confidence, valence, arousal, dominance, tuple(evidence[:12])


def _interpret_style(text: str, emotion: str,
                     context_text: str | None = None) -> tuple[str, float, tuple[str, ...]]:
    """Infer a narrow performance style from explicit PT-BR narrative cues.

    This intentionally prefers false negatives over assigning sarcasm or
    suspense from a single ambiguous word. The returned score is heuristic.
    """
    folded = _fold(text)
    tokens = _tokens(text)
    context = str(context_text if context_text is not None else text)
    context_folded = _fold(context)
    context_tokens = _tokens(context)
    evidence: list[str] = []

    suspense_hits = [cue for cue in _SUSPENSE_CUES if _fold(cue) in context_folded]
    local_suspense_hits = [cue for cue in _SUSPENSE_CUES if _fold(cue) in folded]
    fear_hits = [cue for cue in _CUES["fear"] if cue in context_tokens]
    if (local_suspense_hits and
            (len(suspense_hits) >= 2 or (suspense_hits and fear_hits))):
        evidence.extend(f"suspense:{cue}" for cue in suspense_hits[:4])
        evidence.extend(f"fear_context:{cue}" for cue in fear_hits[:2])
        return "suspense", min(0.88, 0.62 + 0.08 * len(suspense_hits) + 0.04 * len(fear_hits)), tuple(evidence)

    negative = sorted(token for token in set(tokens) if token in _NEGATIVE_CUES)
    irony_markers = [cue for cue in _IRONY_MARKERS if _fold(cue) in folded]
    positive_phrases = [cue for cue in _IRONY_POSITIVE_CUES if _fold(cue) in folded]
    if irony_markers or (positive_phrases and negative):
        evidence.extend(f"sarcasm_marker:{cue}" for cue in irony_markers[:3])
        evidence.extend(f"positive_negative_contrast:{cue}" for cue in positive_phrases[:2])
        evidence.extend(f"negative_outcome:{cue}" for cue in negative[:3])
        # Explicit discourse markers are stronger than inferred contrast.
        confidence = 0.82 if irony_markers else 0.66
        return "sarcasm", confidence, tuple(evidence)

    euphoria_hits = [cue for cue in _EUPHORIA_CUES if _fold(cue) in context_folded]
    exclamations = context.count("!")
    local_euphoria = any(_fold(cue) in folded for cue in _EUPHORIA_CUES)
    if emotion == "joy" and local_euphoria and len(euphoria_hits) >= 2 and exclamations >= 2:
        evidence.extend(f"euphoria:{cue}" for cue in euphoria_hits[:4])
        if exclamations:
            evidence.append(f"emphatic_exclamations:{exclamations}")
        return "euphoria", min(0.88, 0.65 + 0.05 * len(euphoria_hits) + 0.03 * min(exclamations, 3)), tuple(evidence)

    if emotion == "humor":
        return "humorous", 0.62, ("humor_lexical_cue",)
    if emotion == "confidence":
        return "documentary", 0.58, ("confidence_or_explanatory_cue",)
    return emotion, 0.35 if emotion == "neutral" else 0.50, ()


def plan_narrative_interpretation(text: str) -> dict:
    """Build a low-cost sentence-level plan; never calls an ASR or LLM.

    ``prosody_application`` is deliberately ``analysis_only``. Values are
    relative targets for future validated controls, not applied audio effects.
    """
    source = str(text or "")
    sentences = sentence_spans(source)
    plans = []
    prior_emotion = "neutral"
    for index, (start, end, sentence) in enumerate(sentences):
        emotion, confidence, valence, arousal, dominance, evidence = _score(sentence)
        # Hysteresis: weak one-line changes do not create an emotional jump.
        if (index and emotion != "neutral" and confidence < 0.60 and
                emotion != prior_emotion):
            emotion = prior_emotion
            confidence = min(confidence, 0.5)
        context_start = sentences[max(0, index - 1)][0]
        context_end = sentences[min(len(sentences) - 1, index + 1)][1]
        style_context = source[context_start:context_end]
        style, style_confidence, style_evidence = _interpret_style(
            sentence, emotion, style_context)
        speed, melodic, pause = _STYLE_PROSODY.get(
            style, _PROSODY.get(emotion, _PROSODY["neutral"]))
        state = _state(sentence, index, len(sentences))
        plans.append(asdict(SentencePlan(index=index, start=start, end=end,
            text=sentence, emotion=emotion, style=style,
            style_confidence=round(style_confidence, 3), confidence=round(confidence, 3),
            valence=round(valence, 3), arousal=round(arousal, 3),
            dominance=round(dominance, 3), narrative_state=state,
            speed_target=speed, melodic_range_target=melodic,
            pause_target=pause, evidence=tuple(evidence) + tuple(style_evidence))))
        if confidence >= 0.60:
            prior_emotion = emotion
    return {
        "schema_version": INTERPRETER_VERSION,
        "method": "deterministic_pt_br_rules",
        "sentence_count": len(plans),
        "sentences": plans,
        "prosody_application": "analysis_only_backend_capability_unverified",
        "score_note": "Heuristic cues; confidence is not a calibrated probability.",
    }
