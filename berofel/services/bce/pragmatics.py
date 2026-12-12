"""Leitura pragmática de transcrições PT-BR com evidências auditáveis."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite, log2
import re
from statistics import median
import unicodedata

from .discourse import Dependency


@dataclass(frozen=True)
class Prosody:
    """Medições opcionais de voz por segmento e grupo acústico."""

    f0_hz: float | None = None
    energy_db: float | None = None
    words_per_sec: float | None = None
    laughter: bool = False
    group: str = ""


@dataclass(frozen=True)
class Cue:
    unit: int
    source: str
    detail: str


@dataclass(frozen=True)
class Reading:
    label: str
    confidence: str
    evidence: tuple[Cue, ...]


@dataclass(frozen=True)
class PragmaticUnit:
    intent: Reading | None = None
    emotion: Reading | None = None
    humor: Reading | None = None
    emotion_scope: str = "indeterminado"
    activation: float | None = None
    delivery: str | None = None
    valence: str | None = None


@dataclass(frozen=True)
class TimingWindow:
    start_ms: int
    end_ms: int
    unit: int


def joke_timing_windows(items, edges):
    punchlines = {edge.dependent for edge in edges
                  if edge.relation == "preparacao_piadas" and edge.strength == "forte"}
    latest_end = 0
    suggestions = []
    for index, item in enumerate(items):
        if index in punchlines and 0 < item.start_ms - latest_end <= 1800:
            suggestions.append(TimingWindow(latest_end, item.start_ms, index))
        latest_end = max(latest_end, item.end_ms)
    return tuple(suggestions)


def _rules(patterns):
    return tuple((label, re.compile(pattern)) for label, pattern in patterns.items())


INTENTS = _rules({
    "brincar": r"^(?:vou contar (?:uma|a) piada|tô brincando|estou brincando|era brincadeira|de brincadeira)",
    "avisar": r"^(?:atenção\b|cuidado\b|fica o aviso\b|não esqueça\b)",
    "agradecer": r"^(?:obrigad[oa]\b|valeu\b|agradeço\b|quero agradecer\b)",
    "pedir_desculpas": r"^(?:desculp[ae]\b|peço desculpas\b|me perdo[ae]\b)",
    "convocar": r"^(?:se inscrev[ae]\b|deix[ae] (?:o|seu) like\b|compartilh[ae]\b|se puder,? compartilhe\b)",
    "oferecer": r"^(?:posso te ajudar\b|quer que eu\b|deixa que eu\b)",
    "prometer": r"^(?:prometo\b|eu me comprometo\b)",
    "anunciar_objetivo": r"^(?:hoje (?:nós )?vamos\b|meu objetivo\b|a nossa meta\b)",
})
ACT_INTENTS = {
    "pedido": "solicitar", "instrucao": "instruir", "pergunta": "perguntar",
    "pedido_confirmacao": "confirmar", "resposta": "responder", "explicacao": "explicar",
    "discordancia": "discordar", "acordo": "concordar", "correcao": "corrigir",
    "objetivo_declarado": "anunciar_objetivo", "declaracao": "informar",
}
EMOTIONS = _rules({
    "euforia": r"\b(?:tô|estou|fiquei) (?:eufóric[oa]|radiante)\b|^(?:uhul+|vencemos!+|ganhamos!+)(?:$|[ !,.])",
    "alegria": r"\b(?:que alegria|tô feliz|estou feliz|fiquei feliz|feliz demais|fico feliz|estou contente)\b",
    "tristeza": r"\b(?:que tristeza|tô triste|estou triste|fiquei triste|estou arrasad[oa]|tô arrasad[oa]|estou de luto)\b",
    "raiva": r"\b(?:que raiva|tô com raiva|estou com raiva|fiquei com raiva|fiquei furios[oa]|estou furios[oa]|tô indignad[oa])\b",
    "medo": r"\b(?:que medo|estou com medo|tô com medo|fiquei com medo|estou assustad[oa])\b",
    "surpresa": r"\b(?:que surpresa|me surpreendi|fiquei surpres[oa]|não esperava por isso|eu não esperava essa)\b",
    "alivio": r"\b(?:que alívio|ufa|fiquei aliviad[oa]|foi um alívio)\b",
    "suspense": r"\b(?:o que será que tem|ninguém sabe o que vai acontecer|mal sabia eu o que estava por vir|ainda não sabemos se)\b",
    "curiosidade": r"\b(?:tô curios[oa]|estou curios[oa]|quero descobrir o que)\b",
})
REPORTED = re.compile(r"\b(?:disse|falou|escreveu|segundo|afirmou|citou|no roteiro|na cena)\b")
HYPOTHETICAL = re.compile(r"^\s*(?:se\b|e se\b|caso\b|imagina se\b|será que\b)")
QUOTES = re.compile(r'"[^"\n]*"|“[^”\n]*”|«[^»\n]*»')
NEGATION = re.compile(r"\b(?:não|nem|nunca|jamais|sem)\b(?:[ \t]+[\w-]+){0,3}[ \t]*$")
CLAUSE = re.compile(r"[.!?;,]|\b(?:mas|porém|embora|só que)\b")
EMOTION_TURN = re.compile(r"\b(?:agora|finalmente|mas|depois disso)\b")
CAUSE = re.compile(r"\b(?:porque|por causa d[aeo]|depois que)\s+(\S.*)")

SETUP = re.compile(r"^(?:vou contar (?:uma|a) piada|lá vai (?:uma|a) piada|adivinha|sabe qual é a graça)\b")
EXPLICIT_JOKE = re.compile(r"^(?:vou contar (?:uma|a) piada|lá vai (?:uma|a) piada)\b")
PUNCHLINE = re.compile(r"^(?:porque|pois|a resposta é|a graça é|o engraçado é que)\b")
PLAY = re.compile(r"^(?:tô brincando|estou brincando|era brincadeira|é brincadeira|tô zoando|estou zoando)\b")
REACTION = re.compile(r"^[\[\(\s]*(?:risos|risadas|kkkk+|hahaha+)[\]\)\s.!]*$")
PRAISE = re.compile(r"^(?:ótimo|perfeito|parabéns|genial|que maravilha|que beleza|nossa,? (?:ótimo|perfeito))[!,. ]")
ADVERSE = re.compile(r"\b(?:perdi (?:tudo|o arquivo)|apagou tudo|deu (?:erro|tudo errado)|travou(?: de novo)?|quebrou|caiu de novo|falhou(?: de novo)?|estragou tudo)\b")
RESOLVED = re.compile(r"\b(?:resolvi|corrigi|recuperei|consertei|resolvido|funcionou|deu certo|voltou a funcionar|tudo certo)\b")
TOPIC_SWITCH = re.compile(r"^(?:mudando de assunto|agora outro assunto|voltando ao assunto)\b")
INTERRUPTION = re.compile(r"\b(?:só que|mas aí|até que|quando vi)\b")
STYLES = {
    "alegria": "alegre", "euforia": "entusiasmado", "tristeza": "contido",
    "medo": "tenso", "raiva": "firme", "alivio": "aliviado",
    "surpresa": "surpreso", "suspense": "suspense", "curiosidade": "curioso",
}
VALENCE = {"alegria": "positiva", "euforia": "positiva", "alivio": "positiva",
           "tristeza": "negativa", "medo": "negativa", "raiva": "negativa", "mista": "mista"}


def _previous(items, topics, text, index, *, window=5, limit_ms=15_000):
    item = items[index]
    for prior in range(index - 1, max(-1, index - window - 1), -1):
        candidate = items[prior]
        gap = item.start_ms - candidate.end_ms
        if topics[prior] != topics[index] or TOPIC_SWITCH.match(text[prior]):
            break
        if not 0 <= gap <= limit_ms or candidate.uncertain:
            continue
        same = candidate.speaker == item.speaker
        if same:
            yield prior


def _score_prosody(items, prosody):
    samples = defaultdict(list)
    metrics = ("f0_hz", "energy_db", "words_per_sec")
    # Diferenças mínimas reduzem a influência de pequenas flutuações de medição.
    floors = (1.5, 3.0, 0.6)
    for index, reading in prosody.items():
        if not isinstance(reading, Prosody) or type(index) is not int or not 0 <= index < len(items):
            raise ValueError("Prosódia deve ser indexada por uma unidade válida.")
        for metric in metrics:
            value = getattr(reading, metric)
            if value is None:
                continue
            if not isfinite(value) or (metric != "energy_db" and value <= 0):
                raise ValueError(f"Medição prosódica inválida: {metric}")
            if items[index].speaker and not items[index].uncertain and not reading.laughter:
                value = 12 * log2(value) if metric == "f0_hz" else value
                samples[items[index].speaker, reading.group, metric].append(value)
    bases = {}
    for key, values in samples.items():
        if len(values) >= 5:
            center = median(values)
            spread = median(abs(value - center) for value in values)
            bases[key] = center, spread * 1.4826
    activation = {}
    for index, reading in prosody.items():
        deviations = []
        if items[index].uncertain or reading.laughter:
            continue
        for metric, floor in zip(metrics, floors):
            key = items[index].speaker, reading.group, metric
            value = getattr(reading, metric)
            if value is not None and key in bases:
                center, spread = bases[key]
                value = 12 * log2(value) if metric == "f0_hz" else value
                deviations.append(max(-3, min(3, (value - center) / max(spread, floor))))
        if len(deviations) >= 2:
            activation[index] = round(sum(deviations) / (3 * len(deviations)), 3)
    return activation


def _intent(text, acts, index):
    if REPORTED.search(text) and not re.search(r"^(?:eu )?(?:disse|falei)\b", text):
        return Reading("relatar", "media", (Cue(index, "texto", "discurso relatado"),))
    for label, pattern in INTENTS:
        match = pattern.search(text)
        if match:
            return Reading(label, "alta", (Cue(index, "texto", match[0]),))
    kinds = {act.kind for act in acts}
    for kind, label in ACT_INTENTS.items():
        if kind in kinds:
            return Reading(label, "media", (Cue(index, "ato_de_fala", kind),))
    return None


def _emotion(text, index):
    quoted = tuple(match.span() for match in QUOTES.finditer(text))
    candidates = []
    for label, pattern in EMOTIONS:
        for match in pattern.finditer(text):
            start, end = match.span()
            boundaries = [0, *(boundary.end() for boundary in CLAUSE.finditer(text, 0, start))]
            local = text[boundaries[-1]:start]
            if NEGATION.search(local):
                continue
            clause_end = CLAUSE.search(text, end)
            clause_end = clause_end.start() if clause_end else len(text)
            if any(left <= start < right for left, right in quoted) or REPORTED.search(local):
                scope = "relatado"
            elif label == "suspense":
                scope = "narrativo"
            elif HYPOTHETICAL.match(local) or text[clause_end:clause_end + 1] == "?":
                scope = "hipotetico"
            else:
                scope = "expressao"
            candidates.append((start, label, scope, match[0]))
    if not candidates:
        return None, "indeterminado"
    candidates.sort()
    primary = [candidate for candidate in candidates if candidate[2] in {"expressao", "narrativo"}] or candidates
    start, label, scope, detail = primary[-1]
    different = len({candidate[1] for candidate in primary}) > 1
    transition = len(primary) > 1 and EMOTION_TURN.search(text[primary[-2][0]:start])
    evidence = [Cue(index, "texto", detail)]
    cause = CAUSE.search(text, start)
    if cause:
        evidence.append(Cue(index, "causa_explicita", cause[1][:180]))
    if different and not transition:
        return Reading("mista", "media", tuple(Cue(index, "texto", item[3]) for item in primary)), scope
    confidence = "alta" if scope == "expressao" else "media"
    return Reading(label, confidence, tuple(evidence)), scope


def _has_adverse_event(text):
    for match in ADVERSE.finditer(text):
        boundaries = [0, *(boundary.end() for boundary in CLAUSE.finditer(text, 0, match.start()))]
        if not NEGATION.search(text[boundaries[-1]:match.start()]):
            return True
    return False


def _humor(items, topics, text, prosody, index):
    phrase = text[index]
    if REPORTED.search(phrase) or QUOTES.search(phrase) or HYPOTHETICAL.match(phrase):
        return None, None
    reaction = REACTION.fullmatch(phrase) or (index in prosody and prosody[index].laughter)
    label, confidence, evidence, anchor = None, None, [], None
    if SETUP.match(phrase):
        label, confidence, evidence = "preparacao", "media", [Cue(index, "texto", SETUP.match(phrase)[0])]
    if PLAY.match(phrase):
        label, confidence, evidence = "brincadeira_explicita", "alta", [Cue(index, "texto", PLAY.match(phrase)[0])]
        anchor = next(_previous(items, topics, text, index, window=1, limit_ms=3500), None)
    if PUNCHLINE.match(phrase) or INTERRUPTION.search(phrase):
        for prior in _previous(items, topics, text, index):
            if SETUP.match(text[prior]) and not REPORTED.search(text[prior]):
                anchor = prior
                explicit = items[index].speaker and EXPLICIT_JOKE.match(text[prior])
                label, confidence = "desfecho", "alta" if explicit else "media"
                evidence = [Cue(prior, "texto", "preparação explícita"), Cue(index, "texto", "marcador de desfecho")]
                break
    praise = PRAISE.match(phrase)
    if not label and praise and not RESOLVED.search(phrase):
        prior = next(_previous(items, topics, text, index, window=1, limit_ms=3500), None)
        event_unit = index if _has_adverse_event(phrase[praise.end():]) else prior
        if (event_unit is not None and _has_adverse_event(text[event_unit])
                and not RESOLVED.search(text[event_unit]) and not HYPOTHETICAL.match(text[event_unit])
                and not REPORTED.search(text[event_unit]) and not QUOTES.search(text[event_unit])):
            label, confidence = "ironia_possivel", "media"
            evidence = [Cue(index, "texto", praise[0].strip()), Cue(event_unit, "contexto", "contraste com evento adverso")]
            anchor = event_unit if event_unit != index else None
    if label:
        if reaction:
            evidence.append(Cue(index, "reacao", "risada observada"))
        return Reading(label, confidence, tuple(evidence)), anchor
    if reaction:
        return Reading("riso", "alta", (Cue(index, "reacao", "risada observada"),)), None
    return None, None


def analyze_pragmatics(items, topics, graph, prosody: Mapping[int, Prosody], check_cancel):
    check_cancel()
    activation = _score_prosody(items, prosody)
    text = [unicodedata.normalize("NFC", item.text).casefold().strip() for item in items]
    causes = {edge.dependent: edge.antecedent for edge in graph.edges
              if edge.relation == "resultado" and edge.strength == "forte"}
    units, edges, consumed = [], [], set()
    for index, item in enumerate(items):
        if index % 128 == 0:
            check_cancel()
        if item.uncertain or not text[index]:
            units.append(PragmaticUnit())
            continue
        intent = _intent(text[index], graph.acts[index], index)
        emotion, scope = _emotion(text[index], index)
        if emotion and scope == "expressao" and index in causes:
            prior = causes[index]
            evidence = Cue(prior, "causa_contextual", items[prior].text[:180])
            emotion = Reading(emotion.label, emotion.confidence, (*emotion.evidence, evidence))
        if emotion and scope == "expressao" and EMOTION_TURN.match(text[index]):
            prior = next(_previous(items, topics, text, index, window=1, limit_ms=3500), None)
            if prior is not None and units[prior].emotion_scope == "expressao":
                previous = units[prior].emotion.label
                if previous != emotion.label:
                    evidence = Cue(prior, "transicao_emocional", previous)
                    emotion = Reading(emotion.label, emotion.confidence, (*emotion.evidence, evidence))
        humor, anchor = _humor(items, topics, text, prosody, index)
        if humor and humor.label == "desfecho" and anchor in consumed:
            humor, anchor = None, None
        if anchor is not None:
            relationship = {"desfecho": "preparacao_piadas", "brincadeira_explicita": "retracao_humor"}.get(
                humor.label, "contexto_ironia")
            strength = "forte" if relationship == "preparacao_piadas" and humor.confidence == "alta" else "possivel"
            edges.append(Dependency(index, anchor, relationship, strength,
                                    tuple(cue.detail for cue in humor.evidence)))
            if relationship == "preparacao_piadas":
                consumed.add(anchor)
                for prior in range(index - 1, anchor, -1):
                    if (items[prior].speaker == item.speaker and items[prior].end_ms <= item.start_ms
                            and any(act.kind == "pergunta" for act in graph.acts[prior])):
                        edges.append(Dependency(index, prior, relationship, strength,
                                                ("pergunta entre a preparação e o desfecho",)))
                        break
        delivery = STYLES.get(emotion.label) if emotion and scope in {"expressao", "narrativo"} and emotion.label != "mista" else None
        if humor and humor.label == "desfecho" and humor.confidence == "alta":
            delivery = "desfecho_humoristico"
        elif humor and humor.label in {"ironia_possivel", "brincadeira_explicita"}:
            delivery = None
        valence = VALENCE.get(emotion.label) if emotion and scope == "expressao" else None
        units.append(PragmaticUnit(intent, emotion, humor, scope, activation.get(index), delivery, valence))
    return tuple(units), tuple(edges)
