"""Núcleo de planejamento do Diretor por Voz. A execução pertence à timeline."""

from collections.abc import Iterable
from collections import defaultdict
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from math import isfinite
from fractions import Fraction
import re
import unicodedata

from .visual_events import Span, _merge


EDIT_KINDS = frozenset({"corte", "remover", "velocidade", "transicao"})
POINT_EDITS = frozenset({"corte", "transicao"})
JUNCTION_KINDS = frozenset({"transicao","marcador","imagem","video","efeito","musica","som","legenda"})
KINDS = EDIT_KINDS | {"efeito", "imagem", "video", "musica", "som", "legenda",
                      "estilo_legenda", "animacao", "marcador", "proteger", "ocultar_comando"}


def _normalized(text):
    return tuple(re.findall(r"[^\W_]+", "".join(
        char for char in unicodedata.normalize("NFKD", text.casefold())
        if not unicodedata.combining(char))))


@dataclass(frozen=True)
class Action:
    id: str
    kind: str
    track_id: str
    asset_id: str = ""
    speed: float | None = None
    clip_template: dict | None = None
    duck_gain: float | None = None
    edit_start_ms: int = 0
    edit_end_ms: int | None = None
    close_gap: bool | None = None
    explicit_track: bool = False

    def __post_init__(self):
        if not self.id or not self.track_id or self.kind not in KINDS:
            raise ValueError("Ação inválida.")
        if self.kind == "velocidade":
            if self.speed is None or not isfinite(self.speed) or self.speed <= 0:
                raise ValueError("Velocidade precisa ser finita e positiva.")
        elif self.speed is not None:
            raise ValueError("Velocidade pertence à ação de velocidade.")
        if self.duck_gain is not None and (self.kind != "musica" or
                not isfinite(self.duck_gain) or not 0 < self.duck_gain < 1):
            raise ValueError("A redução sob a fala exige uma ação de música e ganho entre 0 e 1.")
        if (type(self.edit_start_ms) is not int or self.edit_start_ms < 0 or
                self.edit_end_ms is not None and
                (type(self.edit_end_ms) is not int or self.edit_end_ms <= self.edit_start_ms)):
            raise ValueError("O recorte relativo da ação é inválido.")
        if (self.edit_start_ms or self.edit_end_ms is not None) and self.kind not in EDIT_KINDS:
            raise ValueError("O recorte relativo pertence a uma ação de edição.")
        if self.close_gap is not None and (self.kind!="remover" or type(self.close_gap) is not bool):
            raise ValueError("A política de lacunas pertence a uma remoção de intervalo.")

    def edit_interval(self, interval):
        start=interval.start_ms+self.edit_start_ms
        end=interval.end_ms if self.edit_end_ms is None else interval.start_ms+self.edit_end_ms
        if not start < end <= interval.end_ms:
            raise ValueError("Uma edição ultrapassa o intervalo revisado.")
        return Span(start,end)


@dataclass(frozen=True)
class Preset:
    id: str
    version: int
    phrases: tuple[str, ...]
    actions: tuple[Action, ...]
    prefix: str = ""
    anchor: str = "anterior"
    lookback_ms: int = 8000
    end_phrases: tuple[str, ...] = ()
    end_on_dialogue: bool = False
    max_duration_ms: int = 300_000
    junction_radius_ms: int = 1500
    junction_duration_ms: int = 1000

    def __post_init__(self):
        if not self.id or type(self.version) is not int or self.version < 1 or not self.actions:
            raise ValueError("Preset precisa de ID, versão e ações.")
        if len({action.id for action in self.actions}) != len(self.actions):
            raise ValueError("IDs de ações precisam ser únicos.")
        if self.anchor not in {"anterior","no_comando","apos_comando","cena_atual","juncao"} or not 0 < self.lookback_ms <= 60_000:
            raise ValueError("Configuração de âncora inválida.")
        if self.anchor != "apos_comando" and (self.end_phrases or self.end_on_dialogue):
            raise ValueError("Encerramento por voz ou diálogo exige âncora após o comando.")
        if type(self.max_duration_ms) is not int or self.max_duration_ms <= 0:
            raise ValueError("A duração máxima precisa ser positiva.")
        if not (type(self.junction_radius_ms) is int and 50<=self.junction_radius_ms<=10000
                and type(self.junction_duration_ms) is int and 50<=self.junction_duration_ms<=10000):
            raise ValueError("A busca e a duração na junção precisam estar entre 0,05 e 10 s.")
        if self.anchor=="juncao" and any(action.kind not in JUNCTION_KINDS or
                action.kind=="legenda" and not action.asset_id and not action.clip_template or
                action.duck_gain is not None
                for action in self.actions):
            raise ValueError("A junção aceita transição, marcador, mídia e texto independente.")


@dataclass(frozen=True)
class Cue:
    """Fala de origem confirmada pelo adaptador, com tempo e identidade na análise."""

    id: str
    span: Span
    text: str
    uncertain: bool = False
    standalone: bool = True


@dataclass(frozen=True)
class Anchor:
    clip_id: str
    source_track_id: str
    span: Span
    source_occurrence: str = ""


@dataclass(frozen=True)
class TimelineSlice:
    anchor: Anchor
    first_frame: int
    end_frame: int

    def __post_init__(self):
        if (type(self.first_frame) is not int or type(self.end_frame) is not int
                or not 0 <= self.first_frame < self.end_frame):
            raise ValueError("Fronteiras em frames inválidas.")


def map_interval(anchor, interval, timeline):
    """Mapeia origem para frames finais. Uma lacuna exige nova revisão."""
    parts = sorted((part for part in timeline
                    if part.anchor.clip_id == anchor.clip_id
                    and part.anchor.source_track_id == anchor.source_track_id
                    and part.anchor.span.overlaps(interval)), key=lambda part: part.anchor.span)
    frames = []
    cursor = interval.start_ms
    for part in parts:
        source = part.anchor.span
        start = max(source.start_ms, interval.start_ms)
        end = min(source.end_ms, interval.end_ms)
        if start != cursor:
            raise ValueError("Âncora removida ou ambígua na timeline.")
        rate = Fraction(part.end_frame - part.first_frame, source.end_ms - source.start_ms)
        first = part.first_frame + round((start - source.start_ms) * rate)
        last = part.first_frame + round((end - source.start_ms) * rate)
        if last <= first or (frames and frames[-1][1] != first):
            raise ValueError("Intervalo mapeado sem continuidade de frames.")
        frames.append((first, last))
        cursor = end
    if not frames or cursor != interval.end_ms:
        raise ValueError("Âncora indisponível na timeline.")
    return frames[0][0], frames[-1][1]


@dataclass(frozen=True)
class Junction:
    left_id: str
    right_id: str
    track_id: str
    frame: int
    margin_ms: int

    def __post_init__(self):
        if (not self.left_id or not self.right_id or self.left_id==self.right_id or not self.track_id
                or type(self.frame) is not int or self.frame<0 or type(self.margin_ms) is not int
                or self.margin_ms<50):
            raise ValueError("Junção inválida.")


@dataclass(frozen=True)
class Proposal:
    id: str
    preset_id: str
    preset_version: int
    anchor: Anchor
    interval: Span
    actions: tuple[Action, ...]
    revision: str
    alternatives: tuple[Span, ...] = ()
    note: str = ""
    scope: Span | None = None
    cue_key: str = ""
    isolated_cue: bool = False
    cue_id: str = ""
    junctions: tuple[Junction, ...] = ()
    selected_junction: Junction | None = None
    junction_duration_ms: int | None = None
    junction_radius_ms: int = 1500

    def __post_init__(self):
        if self.scope and not self.scope.start_ms <= self.interval.start_ms < self.interval.end_ms <= self.scope.end_ms:
            raise ValueError("Intervalo está fora da seleção da ocorrência.")
        if self.selected_junction is not None and self.selected_junction not in self.junctions:
            raise ValueError("A junção selecionada não pertence à proposta.")


@dataclass(frozen=True)
class Occurrence:
    proposal: Proposal
    state: str = "em_revisao"
    approved_actions: frozenset[str] = frozenset()
    protection: Span | None = None


def _phrase_index(presets, field):
    index = defaultdict(list)
    for preset in presets:
        lead = _normalized(preset.prefix)
        variants = {_normalized(alias) for alias in getattr(preset, field)}
        for variant in sorted(variants - {()}):
            index[lead + variant].append(preset)
    return index


def _id(clip_id, track, preset_id, cue_id):
    value = "\0".join((clip_id, track, preset_id, cue_id))
    return sha256(value.encode()).hexdigest()


def _previous_candidates(cue, scope, signals, lookback, context=()):
    start = max(scope.start_ms, cue.span.start_ms - lookback)
    end = cue.span.start_ms
    video=[signal for signal in signals if signal.end_ms>start and signal.start_ms<end]
    text=[signal for signal in context if signal.end_ms>start and signal.end_ms<=end]
    ranks={max(start,signal.start_ms):2 for signal in video}
    for item in text:
        point=max(start,item.start_ms)
        together=any(signal.start_ms<item.end_ms+350 and signal.end_ms>item.start_ms-350
                     for signal in video)
        ranks[point]=max(ranks.get(point,0),3 if together else 1)
    if text and len(ranks)<3 and start<end:
        ranks.setdefault(start,0)
    candidates=sorted(ranks,key=lambda point:(ranks[point],point),reverse=True)[:3]
    intervals = tuple(Span(candidate, end) for candidate in candidates if candidate < end)
    if not intervals and start < end:
        return (Span(start, end),)
    return intervals


def current_scene(cue,scope,preset,cuts=()):
    lower=max(scope.start_ms,cue.start_ms-preset.lookback_ms)
    upper=min(scope.end_ms,cue.end_ms+min(preset.max_duration_ms,60_000))
    center=(cue.start_ms+cue.end_ms)//2
    boundaries=sorted({cut for cut in cuts if lower<cut<upper})
    index=bisect_right(boundaries,center)
    points=(lower,*boundaries,upper)
    primary=Span(points[index],points[index+1])
    alternatives=()
    if index and cue.start_ms<primary.start_ms:
        alternatives=(Span(points[index-1],points[index]),)
    if index+2<len(points) and cue.end_ms>primary.end_ms:
        alternatives=(*alternatives,Span(points[index+1],points[index+2]))
    if not boundaries:
        note="Sem mudança de cena confirmada. Revise as bordas da janela ao redor da fala."
    elif index==0 or index+2==len(points):
        note="Mudança visual detectada. Uma borda usa o limite da janela examinada."
    else:
        note="Entre duas mudanças visuais detectadas. Confira os limites de cena."
    return primary,alternatives,note


def propose_voice(presets: Iterable[Preset], cues: Iterable[Cue], *, clip_id, source_track_id,
                  scope, revision, signals=(), dialogue=(), context=(), scene_cuts=(),
                  check_cancel=lambda: None):
    """Planeja ocorrências no relógio da mídia, sem aplicar alterações."""
    presets, cues = tuple(presets), tuple(sorted(cues, key=lambda cue: cue.span))
    signals, dialogue, context = tuple(signals), tuple(dialogue), tuple(context)
    scene_cuts=tuple(scene_cuts)
    if len({preset.id for preset in presets}) != len(presets) or len({cue.id for cue in cues}) != len(cues):
        raise ValueError("IDs de preset e fala precisam ser únicos na análise.")
    start_index = _phrase_index(presets, "phrases")
    end_index = _phrase_index(presets, "end_phrases")
    matches = []
    commands = []
    ends = defaultdict(list)
    tentative_ends = defaultdict(list)
    preceding_end = scope.start_ms
    for index,cue in enumerate(cues):
        check_cancel()
        next_start = cues[index+1].span.start_ms if index+1<len(cues) else scope.end_ms
        isolated = (cue.standalone and cue.span.start_ms >= preceding_end and
                    cue.span.end_ms <= next_start)
        preceding_end = max(preceding_end,cue.span.end_ms)
        if not scope.start_ms <= cue.span.start_ms < cue.span.end_ms <= scope.end_ms:
            continue
        words = _normalized(cue.text)
        matching = start_index.get(words, ())
        ending = end_index.get(words, ())
        if matching:
            matches.append((cue, matching, isolated))
        if matching or ending:
            commands.append(cue.span)
        for preset in ending:
            bucket=tentative_ends if cue.uncertain else ends
            bucket[preset.id].append(cue.span.start_ms)
    command_windows = _merge(commands)
    command_ends = [part.end_ms for part in command_windows]
    speech_starts = []
    for part in sorted(dialogue):
        candidate = bisect_right(command_ends, part.start_ms)
        if candidate == len(command_windows) or not part.overlaps(command_windows[candidate]):
            speech_starts.append(part.start_ms)
    proposals = []
    for cue, matching, isolated in matches:
        check_cancel()
        for preset in matching:
            alternatives = ()
            note = "Frase reconhecida. Conferir aplicação."
            if preset.anchor == "anterior":
                alternatives = _previous_candidates(cue, scope, signals, preset.lookback_ms, context)
                if not alternatives:
                    continue
                interval = alternatives[0]
                note = "Confirme o trecho anterior e os limites sugeridos."
            elif preset.anchor == "apos_comando":
                start = cue.span.end_ms
                end_limit = min(scope.end_ms, start + preset.max_duration_ms)
                sources = (ends[preset.id], speech_starts) if preset.end_on_dialogue else (ends[preset.id],)
                endings = []
                for source in sources:
                    index = bisect_left(source, start)
                    if index < len(source) and source[index] <= end_limit:
                        endings.append(source[index])
                end = min(endings, default=end_limit)
                if start >= end:
                    continue
                interval = Span(start, end)
                tentative=tentative_ends[preset.id]
                index=bisect_right(tentative,start)
                if index<len(tentative) and tentative[index]<end:
                    alternatives=(Span(start,tentative[index]),)
                    note = "Possível frase de término anterior. Confira a alternativa antes de aplicar."
                elif not endings:
                    note = "Encerramento ausente. Revise o limite sugerido."
            elif preset.anchor=="cena_atual":
                interval,alternatives,note=current_scene(cue.span,scope,preset,scene_cuts)
            elif preset.anchor=="juncao":
                interval=cue.span
                note="Escolha uma junção existente para aplicar as ações."
            else:
                interval = cue.span
            if cue.uncertain or len(matching) > 1:
                note = "Gatilho incerto ou associado a mais de um preset. Escolha na prévia. " + note
            proposals.append(Proposal(_id(clip_id, source_track_id, preset.id, cue.id), preset.id,
                                      preset.version, Anchor(clip_id, source_track_id, cue.span),
                                      interval, preset.actions, revision, alternatives, note, scope,
                                      isolated_cue=isolated and not cue.uncertain and len(matching)==1,
                                      cue_id=cue.id,junction_duration_ms=preset.junction_duration_ms
                                      if preset.anchor=="juncao" else None,
                                      junction_radius_ms=preset.junction_radius_ms))
    return tuple(proposals)


def propose_manual(preset, anchor, interval, revision, occurrence_id):
    return Proposal(occurrence_id,preset.id,preset.version,anchor,interval,preset.actions,revision,
                    junction_duration_ms=preset.junction_duration_ms if preset.anchor=="juncao" else None,
                    junction_radius_ms=preset.junction_radius_ms)


def reconcile(previous, fresh):
    """Preserva ocorrências aplicadas, ajustadas ou descartadas pelo ID estável."""
    fresh = tuple(fresh)
    old = {item.proposal.id: item for item in previous}
    if len({item.id for item in fresh}) != len(fresh):
        raise ValueError("IDs duplicados na prévia.")
    result = []
    for proposal in fresh:
        existing = old.pop(proposal.id, None)
        result.append(existing if existing and existing.state != "em_revisao" else Occurrence(proposal))
    result.extend(item for item in old.values() if item.state != "em_revisao")
    return tuple(result)


def approve(occurrence, action_ids, *, interval=None,junction=None):
    ids = frozenset(action_ids)
    if occurrence.state not in {"em_revisao", "aprovado"} or not ids or not ids <= {
            action.id for action in occurrence.proposal.actions}:
        raise ValueError("Aceite precisa indicar ações da ocorrência revisada.")
    proposal = replace(occurrence.proposal, interval=interval) if interval is not None else occurrence.proposal
    if proposal.junction_duration_ms is not None:
        junction=junction or proposal.selected_junction
        if junction is None or junction not in proposal.junctions:
            raise ValueError("Escolha uma junção válida antes de aplicar.")
        proposal=replace(proposal,selected_junction=junction)
    return replace(occurrence,proposal=proposal,state="aprovado",approved_actions=ids)


def mark_manual(occurrence, interval=None, *, discard=False):
    if discard:
        return replace(occurrence, state="descartado", approved_actions=frozenset())
    if occurrence.state not in {"aplicado", "ajustado"} or interval is None:
        raise ValueError("Ajuste uma ocorrência aplicada ou altere o intervalo antes de aprovar.")
    return replace(occurrence, proposal=replace(occurrence.proposal, interval=interval), state="ajustado")


def restore_occurrence(discarded, current_proposal):
    if discarded.state != "descartado" or discarded.proposal.id != current_proposal.id:
        raise ValueError("Restaure um descarte a partir da proposta atual correspondente.")
    return Occurrence(current_proposal)


def occurrence_records(occurrences):
    return {"version": 1, "occurrences": [{**asdict(item), "approved_actions": sorted(item.approved_actions)}
                                         for item in occurrences]}


def load_occurrences(document):
    if document.get("version") != 1:
        raise ValueError("Versão de registro de ocorrências incompatível.")
    items = []
    for raw in document["occurrences"]:
        payload = dict(raw["proposal"])
        anchor = payload["anchor"]
        payload["anchor"] = Anchor(anchor["clip_id"], anchor["source_track_id"], Span(**anchor["span"]),
                                   anchor.get("source_occurrence", ""))
        payload["interval"] = Span(**payload["interval"])
        payload["actions"] = tuple(Action(**action) for action in payload["actions"])
        payload["alternatives"] = tuple(Span(**span) for span in payload.get("alternatives", ()))
        payload["scope"] = Span(**payload["scope"]) if payload.get("scope") else None
        payload["junctions"] = tuple(Junction(**item) for item in payload.get("junctions",()))
        payload["selected_junction"] = (Junction(**payload["selected_junction"])
                                        if payload.get("selected_junction") else None)
        protection=Span(**raw["protection"]) if raw.get("protection") else None
        item = Occurrence(Proposal(**payload), raw["state"], frozenset(raw["approved_actions"]),protection)
        if (item.state not in {"em_revisao", "aprovado", "aplicado", "ajustado", "descartado"}
                or not item.approved_actions <= {action.id for action in item.proposal.actions}
                or (item.state in {"aprovado", "aplicado", "ajustado"} and not item.approved_actions)):
            raise ValueError("Estado de ocorrência inválido.")
        items.append(item)
    if len({item.proposal.id for item in items}) != len(items):
        raise ValueError("IDs duplicados no projeto.")
    return tuple(items)


def protected_by_track(occurrences):
    tracks = {}
    for item in occurrences:
        if item.state in {"aprovado", "aplicado", "ajustado"}:
            tracks.setdefault(item.proposal.anchor.source_track_id, []).append(
                item.protection or item.proposal.interval)
    return {track: _merge(windows) for track, windows in tracks.items()}


def validate_edit_conflicts(groups):
    for edits in groups.values():
        regions=sorted(interval for interval,kind in edits if kind not in POINT_EDITS)
        points=sorted((interval.start_ms,kind) for interval,kind in edits if kind in POINT_EDITS)
        starts=[region.start_ms for region in regions]
        if (any(left.overlaps(right) for left,right in zip(regions,regions[1:])) or
                len(points)!=len(set(points))):
            raise ValueError("Operações de edição sobrepostas na mesma faixa.")
        for at,_ in points:
            region=bisect_left(starts,at)-1
            if region>=0 and at<regions[region].end_ms:
                raise ValueError("Uma edição pontual cruza uma alteração de intervalo.")


def apply_approved(occurrences, backend, *, revision):
    """Execute e grave o estado na mesma transação que gerencia rollback e undo."""
    batch = tuple(occurrences)
    queue = [(item, action) for item in batch if item.state == "aprovado"
             for action in item.proposal.actions if action.id in item.approved_actions]
    if not queue:
        return batch
    if any(item.proposal.revision != revision for item, _ in queue):
        raise ValueError("A prévia foi revisada em outra versão da timeline.")
    conflicts = defaultdict(list)
    for item, action in queue:
        if action.kind in EDIT_KINDS:
            if item.proposal.selected_junction is not None:
                point=item.proposal.selected_junction.frame
                conflicts[action.track_id,"junção"].append((Span(point,point+1),action.kind))
                continue
            interval=action.edit_interval(item.proposal.interval)
            anchor=item.proposal.anchor
            conflicts[action.track_id,anchor.source_occurrence or anchor.clip_id].append((interval,action.kind))
    validate_edit_conflicts(conflicts)
    applied_ids = {item.proposal.id for item, _ in queue}
    updated = tuple(replace(item,state="ajustado" if item.protection else "aplicado")
                    if item.proposal.id in applied_ids else item for item in batch)
    with backend.transaction(revision):
        # O adaptador valida mídia, bordas, bloqueios e âncoras antes de executar o lote.
        backend.validate_batch(tuple(queue))
        backend.apply_batch(tuple(queue))
        backend.save_occurrences(updated)
    return updated
