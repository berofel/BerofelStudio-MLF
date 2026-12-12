"""Menções e continuidade de entidades dentro de uma transcrição."""

from collections import defaultdict
from dataclasses import dataclass
import re
import unicodedata

from .discourse import Dependency


TOKEN = re.compile(r"[^\W_]+(?:[\u0300-\u036f]+[^\W_]*)*")
RETURN = re.compile(r"^(?:voltando|retomando|de volta)\b")
CALLBACK = re.compile(r"^que (?:eu |a gente )?(?:mostrei|mostrou|citei|citou|apresentei|apresentou|mencionei|mencionou)(?: (?:antes|no começo|lá atrás|no início))?\b")
ALTERNATIVE = frozenset({"outro", "outra", "outros", "outras", "segundo", "segunda", "terceiro", "terceira"})
QUALIFIERS = frozenset({"novo", "nova", "velho", "velha", "vermelho", "vermelha", "azul", "verde", "antigo", "antiga"})
INTRODUCTION = re.compile(r"^(?:(?:eu |a gente )?(?:apresento|vou apresentar|vou mostrar)|(?:esta|este|essa|esse) é)\b")
NAME_CUE = re.compile(r"(?i:\b(?:a personagem|o personagem|a jogadora|o jogador|a cidade de|o reino de))\s+"
                      r"([A-ZÀ-Þ][a-zà-öø-ÿ]+(?:[ \t]+[A-ZÀ-Þ][a-zà-öø-ÿ]+){0,2})")
PRONOUN = re.compile(r"^\s*(ele|ela)\s+")
HARD_GAP_MS = 30_000


@dataclass(frozen=True)
class EntitySpec:
    id: str
    label: str
    kind: str
    aliases: tuple[str, ...] = ()
    gender: str = ""


BUILTINS = (
    EntitySpec("espada", "espada", "objeto", ("espadas",), "f"),
    EntitySpec("armadura", "armadura", "objeto", ("armaduras",), "f"),
    EntitySpec("escudo", "escudo", "objeto", ("escudos",), "m"),
    EntitySpec("chave", "chave", "objeto", ("chaves",), "f"),
    EntitySpec("picareta", "picareta", "objeto", ("picaretas",), "f"),
    EntitySpec("minério", "minério", "recurso", ("minérios",), "m"),
    EntitySpec("portal", "portal", "objeto", ("portais",), "m"),
    EntitySpec("planilha", "planilha", "objeto", ("planilhas",), "f"),
    EntitySpec("microfone", "microfone", "objeto", ("microfones",), "m"),
    EntitySpec("dungeon", "dungeon", "local", ("masmorra", "masmorras"), "f"),
)


@dataclass(frozen=True)
class EntityMention:
    entity_id: str
    unit: int
    start_char: int
    end_char: int
    form: str
    mode: str


@dataclass(frozen=True)
class EntityTrack:
    entity: EntitySpec
    origin: str
    mentions: tuple[EntityMention, ...]
    episodes: tuple[int, ...]


@dataclass(frozen=True)
class EntityReturn:
    entity_id: str
    previous_unit: int
    current_unit: int
    gap_ms: int


@dataclass(frozen=True)
class EntityMemory:
    tracks: tuple[EntityTrack, ...]
    returns: tuple[EntityReturn, ...]
    unresolved: tuple[tuple[int, str], ...]


def _normalize(value):
    return unicodedata.normalize("NFC", value).casefold()


def _compile(specs):
    entries = {}
    aliases = {}
    for spec in specs:
        if (not isinstance(spec, EntitySpec) or not isinstance(spec.id, str) or not spec.id.strip()
                or spec.id in entries or spec.id.startswith(("lexico:", "nome:"))
                or spec.gender not in {"m", "f", ""}
                or isinstance(spec.aliases, str)):
            raise ValueError("Cadastro inválido ou ID de entidade duplicado.")
        entries[spec.id] = (spec, "catalogo")
        for alias in (spec.label, *spec.aliases):
            tokens = tuple(TOKEN.findall(_normalize(alias)))
            if not 1 <= len(tokens) <= 8:
                raise ValueError("Cada nome ou alias deve conter de 1 a 8 palavras.")
            if tokens in aliases and aliases[tokens] != spec.id:
                aliases[tokens] = None
            else:
                aliases[tokens] = spec.id
    for spec in BUILTINS:
        entity_id = "lexico:" + spec.id
        if entity_id in entries:
            raise ValueError("IDs com prefixo lexico: são reservados.")
        entries[entity_id] = (EntitySpec(entity_id, spec.label, spec.kind, spec.aliases, spec.gender), "lexico")
        for alias in (spec.label, *spec.aliases):
            aliases.setdefault((_normalize(alias),), entity_id)
    lengths = defaultdict(set)
    for alias in aliases:
        lengths[alias[0]].add(len(alias))
    return entries, aliases, {token: sorted(sizes, reverse=True) for token, sizes in lengths.items()}


def _catalog_mentions(text, aliases, lengths):
    tokens = list(TOKEN.finditer(text))
    normalized = [_normalize(token[0]) for token in tokens]
    cursor = 0
    while cursor < len(tokens):
        for size in lengths.get(normalized[cursor], ()):
            end = cursor + size
            alias = tuple(normalized[cursor:end])
            if end > len(tokens) or alias not in aliases:
                continue
            if any(not text[left.end():right.start()].isspace()
                   for left, right in zip(tokens[cursor:end - 1], tokens[cursor + 1:end])):
                continue
            start_char, end_char = tokens[cursor].start(), tokens[end - 1].end()
            entity_id = aliases[alias]
            preceded_by = normalized[max(0, cursor - 2):cursor]
            qualified = end < len(tokens) and normalized[end] in QUALIFIERS
            alternate = bool(ALTERNATIVE.intersection(preceded_by)) or qualified
            yield entity_id, start_char, end_char, alternate
            cursor = end
            break
        else:
            cursor += 1


def _mentions(text, index, entries, aliases, lengths):
    mentions, rejected = [], []
    claims = list(_catalog_mentions(text, aliases, lengths))
    for entity_id, start, end, alternate in claims:
        if entity_id is None or alternate:
            rejected.append((entity_id, text[start:end]))
        else:
            mentions.append(EntityMention(entity_id, index, start, end, text[start:end], "nominal"))
    for match in NAME_CUE.finditer(text):
        start, end = match.span(1)
        if any(left < end and start < right for _, left, right, _ in claims):
            continue
        kind = "local" if re.search(r"\bde\s*$", match[0][:start - match.start()], re.I) else "pessoa"
        entity_id = f"nome:{kind}:" + _normalize(match[1])
        entries.setdefault(entity_id, (EntitySpec(entity_id, match[1], kind), "nome_inferido"))
        mentions.append(EntityMention(entity_id, index, start, end, match[1], "nominal"))
        alias = tuple(TOKEN.findall(_normalize(match[1])))
        if alias not in aliases:
            aliases[alias] = entity_id
            lengths[alias[0]] = sorted({len(alias), *lengths.get(alias[0], ())}, reverse=True)
    mentions.sort(key=lambda mention: mention.start_char)
    return mentions, rejected


def _explicit_callback(text, mention):
    prefix = _normalize(text[:mention.start_char]).strip()
    suffix = _normalize(text[mention.end_char:]).lstrip()
    direct_return = RETURN.match(prefix) and len(TOKEN.findall(prefix)) <= 4 and "," not in prefix
    return bool(re.search(r"\bmesm[oa]s?$", prefix) or direct_return or CALLBACK.match(suffix))


def build_memory(items, topics, specs, check_cancel):
    entries, aliases, lengths = _compile(specs)
    tracks = defaultdict(list)
    episodes = defaultdict(list)
    introductions = {}
    identities_in_doubt = set()
    last_nominal = {}
    previous_names = set()
    returns, unresolved, edges = [], [], []
    for index, item in enumerate(items):
        if index % 128 == 0:
            check_cancel()
        if item.uncertain:
            previous_names.clear()
            continue
        mentions, rejected = _mentions(item.text, index, entries, aliases, lengths)
        for entity_id, form in rejected:
            if entity_id is not None:
                identities_in_doubt.add(entity_id)
            unresolved.append((index, form))
        nominal_ids = {mention.entity_id for mention in mentions}
        pronoun = PRONOUN.match(_normalize(item.text))
        if pronoun and not mentions and not rejected and index:
            previous = items[index - 1]
            # Uma troca de falante ou mais de um nome torna a leitura frágil.
            if (item.speaker and item.speaker == previous.speaker
                    and topics[index] == topics[index - 1]
                    and 0 <= item.start_ms - previous.end_ms <= 2500):
                gender = "f" if pronoun[1] == "ela" else "m"
                if len(previous_names) == 1:
                    candidate = next(iter(previous_names))
                    if entries[candidate][0].gender == gender and candidate not in identities_in_doubt:
                        start = len(item.text) - len(item.text.lstrip())
                        end = start + len(pronoun[1])
                        mentions.append(EntityMention(candidate, index, start, end, item.text[start:end], "pronome"))
            if not mentions:
                unresolved.append((index, pronoun[1]))
        previous_names = nominal_ids if not rejected else set()
        for mention in mentions:
            key = mention.entity_id
            history = tracks[key]
            prior = last_nominal.get(key)
            nominal = mention.mode == "nominal"
            if not history:
                episodes[key].append(index)
            elif nominal and prior != index:
                gap = item.start_ms - items[prior].end_ms
                if gap >= 0 and (gap >= HARD_GAP_MS or topics[prior] != topics[index]):
                    returns.append(EntityReturn(key, prior, index, gap))
                    episodes[key].append(index)
            if mention.mode == "pronome":
                edges.append(Dependency(index, index - 1, "referencia_entidade", "possivel", (key, mention.form)))
            elif _explicit_callback(item.text, mention):
                anchor = introductions.get(key, history[0].unit if history else None)
                if anchor is not None and items[anchor].end_ms <= item.start_ms and key not in identities_in_doubt:
                    strength = "forte" if entries[key][1] == "catalogo" and key in introductions else "possivel"
                    edges.append(Dependency(index, anchor, "retomada_entidade", strength, (key, mention.form)))
                else:
                    unresolved.append((index, mention.form))
            elif (len(nominal_ids) == 1 and not rejected and INTRODUCTION.match(_normalize(item.text))
                  and "?" not in item.text and not re.search(r"\bnão\b", _normalize(item.text))):
                introductions.setdefault(key, index)
            history.append(mention)
            if nominal:
                last_nominal[key] = index
    records = tuple(EntityTrack(*entries[key], tuple(mentions), tuple(episodes[key])) for key, mentions in tracks.items())
    return EntityMemory(records, tuple(returns), tuple(dict.fromkeys(unresolved))), tuple(dict.fromkeys(edges))
