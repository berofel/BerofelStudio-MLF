import re
import unicodedata
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import log, sqrt
from statistics import median
from typing import Callable

from .discourse import DiscourseGraph, build_graph
from .entity_memory import EntityMemory, EntitySpec, build_memory
from .pragmatics import PragmaticUnit, Prosody, TimingWindow, analyze_pragmatics, joke_timing_windows
from .visual_events import Span, advise_visual, visual_promises

VERSION = "2.1.0"


@dataclass(frozen=True)
class Segment:
    start_ms: int
    end_ms: int
    text: str
    editable: bool = True
    visual_clear: bool = False
    speaker: str = ""
    uncertain: bool = False
    emphasis: float | None = None


def terms(text):
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFC", text).casefold()))


def cosine(left, right, right_norm_squared=None):
    if not left or not right:
        return 0.0
    dot = sum(value * right.get(term, 0) for term, value in left.items())
    if right_norm_squared is None:
        right_norm_squared = sum(v*v for v in right.values())
    return dot / sqrt(sum(v*v for v in left.values()) * right_norm_squared)


@dataclass(frozen=True)
class Decision:
    segment: Segment
    topic: int
    score: int
    action: str
    reasons: tuple[str, ...]
    depends_on: tuple[int, ...]


@dataclass(frozen=True)
class Analysis:
    decisions: tuple[Decision, ...]
    graph: DiscourseGraph
    memory: EntityMemory = EntityMemory((), (), ())
    pragmatics: tuple[PragmaticUnit, ...] = ()
    timing_windows: tuple[TimingWindow, ...] = ()
    protected_units: tuple[int, ...] = ()
    review_units: tuple[int, ...] = ()

    def plan_duration(self, target_ms, total_ms, **options):
        """Cria prévia de duração-alvo a partir do resultado da análise."""
        from .duration import plan_duration

        return plan_duration(self, target_ms, total_ms, **options)

    def review_visual(self, proposals, scan, *, pinned=()):
        """Cruza os intervalos finais com mídia, fala e anotações já mapeadas."""
        return advise_visual(
            proposals,
            scan,
            promises=visual_promises(decision.segment for decision in self.decisions),
            timing=(Span(window.start_ms, window.end_ms) for window in self.timing_windows),
            pinned=pinned,
        )


OBJECTIVE = re.compile(r"^(?:hoje vamos|meu objetivo|preciso|vamos começar|agora sim)\b")
REPAIR = re.compile(r"^(?:não[, ]+)?(?:na verdade|quer dizer)[, ]+")
NUMBER = re.compile(r"\d|\b(?:zero|dois|duas|três|quatro|cinco|seis|sete|oito|nove|dez|vinte|trinta|quarenta|cinquenta|cem|mil|milhão|reais)\b")
SENSITIVE = re.compile(r"\b(?:não|nem|nunca|sem|somente|apenas|exceto|só|ninguém|sempre)\b")
STOP = frozenset(("a", "o", "os", "as", "e", "da", "de", "do", "para", "com", "que", "em", "no", "na"))
SWITCH = re.compile(r"^(?:mudando de assunto|agora outro assunto|voltando ao assunto)\b")


def _window(vectors, start, step, budget=65):
    bag = Counter()
    size = 0
    for index in range(start, len(vectors) if step > 0 else -1, step):
        bag.update(vectors[index])
        size += sum(vectors[index].values())
        if size >= budget or abs(index - start) >= 9:
            break
    return bag, size


def _topics(segments, text, vectors, check):
    dips = []
    for index in range(1, len(text)):
        if index % 128 == 0:
            check()
        left, left_size = _window(vectors, index - 1, -1)
        right, right_size = _window(vectors, index, 1)
        similarity = cosine(left, right)
        pause = segments[index].start_ms - segments[index - 1].end_ms
        depth = (1 - similarity) if min(left_size, right_size) >= 12 else 0
        dips.append(min(1.0, depth + (0.12 if depth and pause >= 850 else 0)))
    chapters = [0] if text else []
    for index, depth in enumerate(dips, 1):
        neighbors = dips[max(0, index - 4):index + 3]
        local_peak = depth >= max(neighbors) and depth >= median(neighbors) + 0.10
        if SWITCH.match(text[index]) or (index - chapters[-1] >= 3 and depth >= 0.76 and local_peak):
            chapters.append(index)
    topic_ids = [0] * len(text)
    profiles = []
    for topic, (start, stop) in enumerate(zip(chapters, chapters[1:] + [len(text)])):
        profile = Counter()
        for index in range(start, stop):
            profile.update(vectors[index])
            topic_ids[index] = topic
        profiles.append(profile)
    return topic_ids, profiles


def _repair(previous, current):
    marker = REPAIR.match(current)
    if not marker:
        return False
    before, after = terms(previous), terms(current[marker.end():])
    if len(before) != len(after) or len(before) < 4:
        return False
    changes = [(left, right) for left, right in zip(before, after) if left != right]
    return len(changes) == 1 and all(token.isdecimal() for token in changes[0])


def _check_input(items):
    for index, segment in enumerate(items):
        if type(segment.start_ms) is not int or type(segment.end_ms) is not int:
            raise ValueError("Timestamps devem ser inteiros em milissegundos.")
        if not 0 <= segment.start_ms < segment.end_ms:
            raise ValueError("Intervalo inválido.")
        if segment.emphasis is not None and not 0 <= segment.emphasis <= 1:
            raise ValueError("A ênfase deve estar entre 0 e 1.")
        if index and items[index - 1].start_ms > segment.start_ms:
            raise ValueError("Ordene as unidades pelo início.")


def analyze(segments, *, intensity="equilibrado", lexical_groups: Mapping[str, str] | None = None,
            check_cancel: Callable[[], None] = lambda: None, entities: Iterable[EntitySpec] = (),
            prosody: Mapping[int, Prosody] | None = None):
    """Interface compatível com o BCE 1.0."""
    return analyze_with_graph(segments, intensity=intensity, lexical_groups=lexical_groups,
                              check_cancel=check_cancel, entities=entities, prosody=prosody).decisions


def analyze_with_graph(segments, *, intensity="equilibrado", lexical_groups: Mapping[str, str] | None = None,
                       check_cancel: Callable[[], None] = lambda: None, entities: Iterable[EntitySpec] = (),
                       prosody: Mapping[int, Prosody] | None = None):
    """Retorna o plano contextual e as evidências. O callback pode cancelar o worker."""
    limits = {"conservador": (0.92, 2), "equilibrado": (0.83, 5), "agressivo": (0.72, 8)}
    if intensity not in limits:
        raise ValueError("Intensidade desconhecida.")
    threshold, span = limits[intensity]
    items = tuple(segments)
    check_cancel()
    _check_input(items)
    graph = build_graph(items, check_cancel)
    text = [unicodedata.normalize("NFC", s.text).casefold().strip() for s in items]
    words = [terms(x) for x in text]
    vectors = [Counter(w for w in ws if w not in STOP) for ws in words]
    topic_vectors = vectors
    if lexical_groups:
        topic_vectors = [vector.copy() for vector in vectors]
        for vector in topic_vectors:
            for word in tuple(vector):
                group = lexical_groups.get(word)
                if group:
                    vector["@" + group] += 0.35 * vector[word]
    topics, profiles = _topics(items, text, topic_vectors, check_cancel)
    memory, memory_edges = build_memory(items, topics, entities, check_cancel)
    pragmatics, pragmatic_edges = analyze_pragmatics(items, topics, graph, prosody or {}, check_cancel)
    graph = DiscourseGraph(graph.acts, graph.edges + memory_edges + pragmatic_edges)
    frequencies = Counter()
    for vector in vectors:
        frequencies.update(vector.keys())
    idf = {w: 1 + log((1 + len(items)) / (1 + count)) for w, count in frequencies.items()}

    def weighted(vector):
        return {w: count * idf[w] for w, count in vector.items()}

    for vector in topic_vectors:
        for word in vector:
            idf.setdefault(word, 1.0)
    profiles = [weighted(profile) for profile in profiles]
    profile_norms = [sum(value * value for value in profile.values()) for profile in profiles]
    thematic_vectors = [weighted(vector) for vector in topic_vectors]
    vectors = [weighted(vector) for vector in vectors] if lexical_groups else thematic_vectors
    safety = [set() for _ in items]
    cautions = [set() for _ in items]
    for index, _ in memory.unresolved:
        cautions[index].add("referência de entidade sem confirmação")
    for index, reading in enumerate(pragmatics):
        if reading.humor:
            cautions[index].add(f"humor ou reação: {reading.humor.label}")
        if reading.intent and reading.intent.confidence == "alta" and reading.intent.label in {"avisar", "prometer"}:
            safety[index].add(f"intenção sinalizada: {reading.intent.label}")
    repairs = set()
    latest_end = -1
    latest_index = 0
    for index, item in enumerate(items):
        if index % 128 == 0:
            check_cancel()
        phrase = text[index]
        if item.start_ms < latest_end:
            safety[index].add("sobreposição de fala")
            safety[latest_index].add("sobreposição de fala")
        if item.end_ms > latest_end:
            latest_end, latest_index = item.end_ms, index
        if NUMBER.search(phrase):
            safety[index].add("quantidade ou número")
        if SENSITIVE.search(phrase):
            safety[index].add("negação, ênfase ou restrição")
        if index in (0, len(items) - 1):
            safety[index].add("limite da análise")
        if len(words[index]) >= 2 and any(a == b for a, b in zip(words[index], words[index][1:])):
            safety[index].add("possível repetição enfática")
        if item.emphasis is not None and item.emphasis >= .85:
            safety[index].add("ênfase acústica")
        if item.uncertain or not words[index]:
            safety[index].add("transcrição incerta")
        if index and item.start_ms - items[index - 1].end_ms <= 2500:
            prev = index - 1
            same_voice = items[prev].speaker == item.speaker
            if same_voice and not items[prev].uncertain and not item.uncertain and _repair(text[prev], phrase):
                repairs.add(prev)
                safety[index].add("versão corrigida")
        kinds = {act.kind for act in graph.acts[index]}
        if kinds.intersection({"pergunta", "pedido_confirmacao"}) or OBJECTIVE.match(phrase) or SWITCH.match(phrase):
            safety[index].add("pergunta, objetivo ou transição")
        for kind in ("condicao", "discordancia", "correcao"):
            if kind in kinds:
                safety[index].add(f"ato de fala: {kind}")

    protected_units = tuple(index for index, reasons in enumerate(safety) if reasons)
    review_units = tuple(index for index, reasons in enumerate(cautions) if reasons)
    links = [set() for _ in items]
    for edge in graph.edges:
        links[edge.dependent].add(edge.antecedent)
        guards = safety if edge.strength == "forte" else cautions
        relation = edge.relation.replace("_", " ")
        guards[edge.dependent].add(f"relação discursiva: {relation}")
        guards[edge.antecedent].add(f"antecedente discursivo: {relation}")
    decisions = []
    recent = deque(maxlen=span)
    for index, item in enumerate(items):
        if index % 128 == 0:
            check_cancel()
        phrase = text[index]
        same_context = [
            j for j in recent
            if topics[j] == topics[index] and items[j].speaker == item.speaker
            and 0 <= item.start_ms - items[j].end_ms <= 25000
            and decisions[j].action == "manter" and not items[j].uncertain
        ]
        similar = max((cosine(vectors[j], vectors[index]) for j in same_context), default=0.0)
        exact = any(words[j] == words[index] and text[j] == phrase for j in same_context)
        topic = topics[index]
        thematic = cosine(thematic_vectors[index], profiles[topic], profile_norms[topic])
        continuity = cosine(vectors[index - 1], vectors[index]) if index else 0
        density = min(1.0, len(vectors[index]) / max(5, len(words[index])))
        acoustic = .05 * item.emphasis if item.emphasis is not None else 0.0
        weight = 1.0 if item.emphasis is not None else .95
        score = round(100 * (
            .20 * thematic + .20 * bool(safety[index]) + .20 * bool(links[index])
            + .15 * (1 - similar) + .10 * continuity + .10 * density
            + acoustic
        ) / weight)
        action = "manter"
        reasons = sorted(safety[index] | cautions[index])
        if item.editable and "transcrição incerta" in safety[index] and not safety[index] - {"transcrição incerta"}:
            action = "revisar"
        elif index in repairs and safety[index] <= {"quantidade ou número"} and item.editable:
            action = "revisar"
            reasons.append("possível quantidade substituída por correção explícita")
        elif not safety[index] and item.editable:
            filler = any(act.kind == "hesitacao" for act in graph.acts[index])
            if filler and any(act.kind in {"pergunta", "pedido_confirmacao"} for act in graph.acts[index - 1]):
                filler = False
            repeated = exact and len(words[index]) >= 4 and not phrase.endswith(("!", "?"))
            if filler or repeated or (similar >= threshold and len(words[index]) >= 4):
                action = "revisar"
                reasons.append("hesitação isolada" if filler else "repetição literal" if repeated else "possível redundância")
                if (filler or repeated) and item.visual_clear and not cautions[index]:
                    if (items[index - 1].end_ms <= item.start_ms
                            and item.end_ms <= items[index + 1].start_ms
                            and decisions[index - 1].action != "cortar"
                            and items[index - 1].text.rstrip().endswith((".", "?", "!"))
                            and not links[index + 1]
                            and not safety[index + 1].intersection({"ato de fala: condicao", "ato de fala: correcao"})
                            and (filler or similar >= .99)):
                        action = "cortar"
                if not item.visual_clear:
                    reasons.append("evento visual não verificado")
        if not item.editable:
            reasons.append("fora da seleção")
        decisions.append(Decision(item, topics[index], score, action, tuple(reasons), tuple(sorted(links[index]))))
        recent.append(index)
    check_cancel()
    return Analysis(tuple(decisions), graph, memory, pragmatics, joke_timing_windows(items, pragmatic_edges),
                    protected_units, review_units)
