"""Planeja uma versão por duração-alvo no relógio original da mídia."""

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from heapq import heapify, heappop, heappush

from .relevance import metrics
from .discourse import PAIRED
from .visual_events import Span, visual_promises


@dataclass(frozen=True)
class UnitRank:
    unit: int
    relevance: float
    lexrank: float
    lsa: float


@dataclass(frozen=True)
class DurationPlan:
    target_ms: int
    original_ms: int
    estimated_ms: int
    protected_minimum_ms: int
    status: str
    kept: tuple[Span, ...]
    cuts: tuple[Span, ...]
    removed_units: tuple[int, ...]
    ranking: tuple[UnitRank, ...]
    lsa_rank: int


def _merge(spans):
    result = []
    for span in sorted(spans):
        if result and span.start_ms <= result[-1].end_ms:
            result[-1] = Span(result[-1].start_ms, max(span.end_ms, result[-1].end_ms))
        else:
            result.append(span)
    return tuple(result)


def _subtract(spans, barriers):
    """Subtração linear de intervalos ordenados e disjuntos."""
    blocker = 0
    for span in spans:
        cursor = span.start_ms
        while blocker < len(barriers) and barriers[blocker].start_ms < span.end_ms:
            bar = barriers[blocker]
            if cursor < bar.start_ms:
                yield Span(cursor, bar.start_ms)
            cursor = max(cursor, bar.end_ms)
            if bar.end_ms >= span.end_ms:
                break
            blocker += 1
        if cursor < span.end_ms:
            yield Span(cursor, span.end_ms)


def _speech_blocks(decisions):
    spans, members = [], []
    for index, decision in enumerate(decisions):
        segment = decision.segment
        if spans and segment.start_ms < spans[-1].end_ms:
            spans[-1] = Span(spans[-1].start_ms, max(segment.end_ms, spans[-1].end_ms))
            members[-1].append(index)
        else:
            spans.append(Span(segment.start_ms, segment.end_ms))
            members.append([index])
    return spans, members


def _check_spans(values, total_ms):
    for span in values:
        if not isinstance(span, Span) or span.end_ms > total_ms:
            raise ValueError("O intervalo precisa estar dentro da mídia, no relógio comum.")
    return _merge(values)


def _eligible_groups(analysis, spans, members, approved, scan, reviews, promises, check_cancel):
    starts = [window.start_ms for window in approved]
    protected = set(analysis.protected_units)
    review_units = set(analysis.review_units)

    def covered(span):
        index = bisect_right(starts, span.start_ms) - 1
        return index >= 0 and approved[index].end_ms >= span.end_ms

    groups = []
    for index, (window, units) in enumerate(zip(spans, members)):
        if index % 128 == 0:
            check_cancel()
        if (covered(window)
                and all(unit not in protected and analysis.decisions[unit].segment.editable
                        and not analysis.decisions[unit].segment.uncertain
                        and ((unit not in review_units and analysis.decisions[unit].action != "revisar")
                             or unit in reviews) for unit in units)):
            groups.append(((window,), tuple(units)))
    gaps = tuple(_subtract(approved, _merge(spans)))
    if scan is not None:
        windows = [window for group, _ in groups for window in group]
        allowed = {advice.span for advice in analysis.review_visual(windows, scan) if advice.action == "sem_objecao"}
        groups = [(group, units) for group, units in groups if all(window in allowed for window in group)]
        gaps = visual_gap_parts(analysis,gaps,scan,promises)
    groups.extend(((gap,), ()) for gap in gaps)
    return groups


def visual_gap_parts(analysis,gaps,scan,promises):
    flagged=[event.span for event in scan.events if event.kind!="imagem_estavel"]
    padded=(Span(max(0,promise.start_ms-350),promise.end_ms+800) for promise in promises)
    for promise,advice in zip(promises,analysis.review_visual(padded,scan)):
        flagged.extend(advice.protected or (promise,))
    covered=[]
    coverage=_merge(scan.coverage)
    starts=[span.start_ms for span in coverage]
    for gap in gaps:
        index=max(0,bisect_right(starts,gap.start_ms)-1)
        while index<len(coverage) and coverage[index].start_ms<gap.end_ms:
            start=max(gap.start_ms,coverage[index].start_ms)
            end=min(gap.end_ms,coverage[index].end_ms)
            if start<end:
                covered.append(Span(start,end))
            index+=1
    return tuple(_subtract(covered,_merge(flagged)))


def _required_groups(groups, graph, reviews):
    by_unit = {unit: index for index, (_, units) in enumerate(groups) for unit in units}
    requirements = defaultdict(set)
    for edge in graph.edges:
        directions = [(edge.dependent, edge.antecedent)]
        if edge.relation in PAIRED:
            directions.append((edge.antecedent, edge.dependent))
        for kept, required in directions:
            left, right = by_unit.get(kept), by_unit.get(required)
            if right is not None and left != right and (edge.strength == "forte" or required not in reviews):
                requirements[left].add(right)
    fixed = _required_closure(requirements.get(None, ()), requirements, set())
    remaining = [index for index in range(len(groups)) if index not in fixed]
    positions = {old: new for new, old in enumerate(remaining)}
    return ([groups[index] for index in remaining],
            {positions[index]: tuple(sorted(positions[other] for other in requirements.get(index, ())
                                           if other in positions)) for index in remaining})


def _required_closure(seeds, requirements, selected):
    pending = list(seeds)
    bundle = set()
    while pending:
        index = pending.pop()
        if index not in selected and index not in bundle:
            bundle.add(index)
            pending.extend(requirements.get(index, ()))
    return bundle


def _select(groups, ranks, links, documents, topics, budget, fixed_units, diversity, requirements, check_cancel):
    costs = [sum(span.end_ms - span.start_ms for span in spans) for spans, _ in groups]
    utility = [max((ranks[unit].relevance for unit in units), default=.04) for _, units in groups]
    by_unit = {unit: index for index, (_, units) in enumerate(groups) for unit in units}
    redundancy = [0.0] * len(groups)
    topic_counts = Counter(topics[unit] for unit in fixed_units)
    known_text = {documents[unit] for unit in fixed_units if documents[unit]}
    group_topics = [frozenset(topics[unit] for unit in units) for _, units in groups]

    def priority(index):
        if not groups[index][1]:
            return 1e6 - min(1000, costs[index] / 1000)
        unique = any(topic_counts[topic] == 0 for topic in group_topics[index])
        repeated = any(documents[unit] and documents[unit] in known_text for unit in groups[index][1])
        penalty = max(redundancy[index], 1.0 if repeated else 0.0)
        score = diversity * utility[index] - (1 - diversity) * penalty
        return -(score + (.15 if unique else 0)) / (costs[index] / 1000) ** .35

    def record(unit):
        for other, similarity in links[unit].items():
            group = by_unit.get(other)
            if group is not None:
                redundancy[group] = max(redundancy[group], similarity)

    for unit in fixed_units:
        record(unit)
    selected = set()
    queue = [(priority(index), index) for index in range(len(groups))]
    heapify(queue)
    while queue:
        check_cancel()
        previous, index = heappop(queue)
        if index in selected:
            continue
        bundle = sorted(_required_closure((index,), requirements, selected))
        cost = sum(costs[member] for member in bundle)
        if cost > budget:
            continue
        current = priority(index)
        if current != previous:
            heappush(queue, (current, index))
            continue
        selected.update(bundle)
        budget -= cost
        for member in bundle:
            for unit in groups[member][1]:
                topic_counts[topics[unit]] += 1
                if documents[unit]:
                    known_text.add(documents[unit])
                record(unit)
    return selected


def plan_duration(analysis, target_ms, total_ms, *, removable=None, pinned=(), scan=None,
                  approved_review_units=(), lsa_rank=6, diversity=.58, check_cancel=lambda: None,
                  visually_checked_windows=False):
    """Gera prévia de resumo extrativo respeitando o teto e a proteção existente."""
    from .engine import STOP, terms

    if type(target_ms) is not int or type(total_ms) is not int or min(target_ms, total_ms) <= 0:
        raise ValueError("A duração da mídia e a duração-alvo devem ser inteiros positivos em ms.")
    if type(lsa_rank) is not int or not 0 <= lsa_rank <= 12 or not .5 <= diversity <= 1:
        raise ValueError("Use posto LSA de 0 a 12 e peso de relevância MMR entre 0,5 e 1.")
    check_cancel()
    decisions = analysis.decisions
    reviews = frozenset(approved_review_units)
    if any(type(index) is not int or not 0 <= index < len(decisions) for index in reviews):
        raise ValueError("Aceite precisa referenciar uma unidade da análise atual.")
    if any(decision.segment.end_ms > total_ms for decision in decisions):
        raise ValueError("A transcrição contém unidade fora da duração informada.")
    full = (Span(0, total_ms),)
    pins = _check_spans(tuple(pinned), total_ms)
    timing = tuple(Span(window.start_ms, min(total_ms, window.end_ms))
                   for window in analysis.timing_windows if window.start_ms < total_ms)
    promises = tuple(Span(window.start_ms, min(total_ms, window.end_ms))
                     for window in visual_promises(d.segment for d in decisions) if window.start_ms < total_ms)
    if removable is None:
        removable = (Span(d.segment.start_ms, d.segment.end_ms) for d in decisions if d.action == "cortar")
    approved = _check_spans(tuple(removable), total_ms)
    barriers = (*pins, *timing, *promises) if scan is None and not visually_checked_windows else (*pins, *timing)
    approved = tuple(_subtract(approved, _merge(barriers)))
    speech, members = _speech_blocks(decisions)
    groups = _eligible_groups(analysis, speech, members, approved, scan, reviews, promises, check_cancel)
    groups, requirements = _required_groups(groups, analysis.graph, reviews)
    optional_duration = sum(window.end_ms - window.start_ms for spans, _ in groups for window in spans)
    minimum = total_ms - optional_duration

    documents = [tuple(word for word in terms(decision.segment.text) if word not in STOP)
                 if not decision.segment.uncertain else () for decision in decisions]
    lexical, latent, links, achieved_rank = metrics(documents, lsa_rank, check_cancel)
    effective_weights = (.60, .25, .15) if achieved_rank else (.70, .30, 0)
    base_weight, lexical_weight, latent_weight = effective_weights
    ranks = tuple(UnitRank(index, base_weight * decision.score / 100 + lexical_weight * lexical[index]
                           + latent_weight * latent[index], lexical[index], latent[index])
                  for index, decision in enumerate(decisions))
    optional_units = {unit for _, units in groups for unit in units}
    fixed_units = sorted(set(range(len(decisions))) - optional_units)
    if target_ms >= total_ms:
        selected = set(range(len(groups)))
    else:
        selected = _select(groups, ranks, links, documents, [d.topic for d in decisions],
                           max(0, target_ms - minimum), fixed_units, diversity, requirements, check_cancel)
    removed = sorted(unit for index, (_, units) in enumerate(groups) if index not in selected for unit in units)
    if any(issue.action == "bloquear" or issue.removed not in reviews
           for issue in analysis.graph.validate_removals(removed)):
        raise RuntimeError("O plano rompeu uma dependência discursiva.")
    cuts = _merge(span for index, (spans, _) in enumerate(groups) if index not in selected for span in spans)
    kept = tuple(_subtract(full, cuts))
    estimated = sum(span.end_ms - span.start_ms for span in kept)
    if not kept:
        status, kept, cuts, removed, estimated = "sem_plano_util", full, (), [], total_ms
    elif minimum > target_ms:
        status = "inviavel"
    elif target_ms - estimated > max(1000, target_ms // 50):
        status = "abaixo_da_meta"
    else:
        status = "dentro_da_meta"
    return DurationPlan(target_ms, total_ms, estimated, minimum, status, kept, cuts, tuple(removed),
                        ranks, achieved_rank)
