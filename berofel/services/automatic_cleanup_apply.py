"""Apply an explicitly requested cleanup to a private copy of the project."""
from collections import Counter, defaultdict
from math import ceil, floor
from time import perf_counter

from .action_scope import local_to_original_proposal
from .batch_editing import apply_reviewed_cuts, apply_reviewed_speedups, retained_speedup_ranges
from .bce.duration import _subtract
from .bce.visual_events import Span, _merge
from .context_review import frame_checked_context_choices, validate_bce_choices, validated_review_subset
from .director_timeline import protection_for_clips, reanchor_director_assets
from .silence_policy import apply_policy_to_finding


TICKS_PER_SECOND = 100_000


def _span(a, b):
    return Span(round(a * TICKS_PER_SECOND), round(b * TICKS_PER_SECOND))


def _ranges(clip_id, spans, kind, **fields):
    return [dict(clip_id=clip_id, a=span.start_ms / TICKS_PER_SECOND,
                 b=span.end_ms / TICKS_PER_SECOND, type=kind, **fields)
            for span in spans]


def _source_guards(intervals, source_start):
    return _merge(
        Span(max(0, floor((left / 1000 - source_start) * TICKS_PER_SECOND)),
             ceil((right / 1000 - source_start) * TICKS_PER_SECOND))
        for left, right in intervals if left < right and right / 1000 > source_start
    )


def _preserve_short_fragments(spans, clip):
    """Keep out-of-scope slivers that the native cutter would otherwise drop."""
    minimum = round(max(.03, .03 * clip.speed) * TICKS_PER_SECOND) + 1
    margin = round(.04 * clip.speed * TICKS_PER_SECOND) + 1
    limit = round((clip.end - clip.start) * TICKS_PER_SECOND)
    kept = []
    for span in spans:
        start, end = span.start_ms, span.end_ms
        if kept:
            start = max(start, kept[-1].end_ms + margin)
        elif start:
            start = max(start, margin)
        if end < limit:
            end = min(end, limit - margin)
        if end - start >= minimum:
            kept.append(Span(start, end))
    return kept


def apply_automatic_cleanup_plan(baseline, working, targets, plan, settings, control=None):
    """Resolve policies and edit once. The caller alone publishes the result."""
    started = perf_counter()
    check = control.checkpoint if control is not None else lambda: None
    originals = {target.original_id: baseline.clip(target.original_id) for target in targets}
    by_id = {target.original_id: target for target in targets}
    editable = {key for key, clip in originals.items() if clip and baseline.can_edit_linked_av(key)}
    guards = plan.stats.get('bce_review', {})
    words = {report['clip_id']: report.get('words', ()) for report in plan.reports}
    director = protection_for_clips(baseline, [clip for clip in originals.values() if clip])
    rejected = Counter()
    metrics = defaultdict(lambda: {'proposals': 0, 'candidate_seconds': 0.})
    cuts_by_clip, speeds_by_clip = defaultdict(list), defaultdict(list)
    barriers_by_clip, speech_by_clip = {}, {}

    for candidate in plan.candidates:
        check()
        module = metrics[candidate.source_module]
        module['proposals'] += 1
        clip_id = candidate.clip_id
        original = originals.get(clip_id)
        if clip_id not in editable:
            rejected['Bloco ou vínculo indisponível ou bloqueado'] += 1
            continue
        target = by_id[clip_id]
        finding = local_to_original_proposal(candidate.as_finding(original.title), target, original)
        finding = apply_policy_to_finding(finding, settings)
        if finding is None:
            rejected['Política de silêncio preservou o trecho'] += 1
            continue
        finding['a'] = max(finding['a'], target.source_start - original.start)
        finding['b'] = min(finding['b'], target.source_end - original.start)
        if finding['b'] - finding['a'] < .03:
            rejected['Intervalo curto ou fora do alcance'] += 1
            continue
        module['candidate_seconds'] += (finding['b'] - finding['a']) / original.speed
        try:
            finding, = frame_checked_context_choices(baseline, [finding], lambda _: words.get(clip_id, ()))
        except ValueError as exc:
            rejected[str(exc)] += 1
            continue
        a = max(finding['a'], target.source_start - original.start)
        b = min(finding['b'], target.source_end - original.start)
        if b - a < .03:
            rejected['Intervalo curto após ajuste de frames'] += 1
            continue
        if clip_id not in barriers_by_clip:
            guard = guards.get(clip_id, {})
            protected = set(guard.get('protected', ()))
            intervals = [(left, right) for index, (left, right, editable) in
                         enumerate(guard.get('units', ())) if not editable or index in protected]
            intervals.extend(guard.get('pinned', ()))
            intervals.extend((span.start_ms, span.end_ms) for span in director.get(clip_id, ()))
            barriers_by_clip[clip_id] = _source_guards(intervals, original.start)
            covered = [(left, right) for left, right, _ in guard.get('units', ())]
            speech_by_clip[clip_id] = _source_guards(covered, original.start)
        span = _span(a, b)
        parts = tuple(_subtract((span,), barriers_by_clip[clip_id]))
        if parts != (span,):
            rejected['Proteção obrigatória do Contexto, Diretor ou imagem'] += 1
            if finding['type'] not in ('silencio', 'speedup'):
                continue
        if finding['type'] == 'speedup':
            speeds_by_clip[clip_id].extend(_subtract(parts, speech_by_clip[clip_id]))
        else:
            cuts_by_clip[clip_id].extend(parts)

    cuts = []
    speedups = []
    for clip_id in dict.fromkeys((*cuts_by_clip, *speeds_by_clip)):
        check()
        clip = originals[clip_id]
        merged = _merge(cuts_by_clip[clip_id])
        spans = _preserve_short_fragments(merged, clip)
        if len(spans) < len(merged):
            rejected['Trecho curto demais para preservar as bordas do corte'] += len(merged) - len(spans)
        guards_for_clip = [{'clip_id': clip_id, '_bce_review': guards.get(clip_id)}]

        def validate(batch):
            validate_bce_choices(baseline, batch, guards_for_clip, authorize_review=True)
            return batch

        approved, blocked = validated_review_subset(_ranges(clip_id, spans, 'silencio'), validate)
        rejected.update(reason for _, reason in blocked)
        cuts.extend(approved)
        speedups.extend(_ranges(clip_id, _merge(speeds_by_clip[clip_id]), 'speedup', speed=2.))

    speedups = retained_speedup_ranges(speedups, cuts)

    targets_after = apply_reviewed_cuts(working, targets, cuts, control=control)
    cut_seconds = sum(target.playback_seconds for target in targets) - sum(
        target.playback_seconds for target in targets_after)
    speed_result = apply_reviewed_speedups(working, originals, targets_after, speedups, control=control)
    if cuts or speed_result['applied']:
        reanchor_director_assets(baseline, working)
    check()
    after = working.duration
    result = {
        'modules': dict(metrics), 'cuts': len(cuts), 'cut_playback_sum_seconds': cut_seconds,
        'speedups': len(speed_result['applied']), 'speedups_skipped': dict(Counter(speed_result['skipped'])),
        'speedup_saved_seconds': sum(item['saved_seconds'] for item in speed_result['applied']),
        'rejected': dict(rejected), 'before_seconds': baseline.duration, 'after_seconds': after,
        'tail_clips': [{'kind': clip.kind, 'start_seconds': clip.timeline_start, 'end_seconds': clip.timeline_end}
                       for clip in working.clips if abs(clip.timeline_end - after) < .001],
        'apply_seconds': perf_counter() - started,
    }
    return targets_after, cuts + speedups, result
