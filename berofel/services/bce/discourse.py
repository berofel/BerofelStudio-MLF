"""Atos de fala e relações discursivas locais em português brasileiro."""

from dataclasses import dataclass
import re
import unicodedata


MAX_UNITS = 8
MAX_GAP_MS = 12_000

HESITATION = re.compile(r"^(?:é+|ahn+|hã+)(?:[\s,.…]+(?:é+|ahn+|hã+))*$")
BACKCHANNEL = re.compile(r"^(?:aham|uhum|hum|hmm|sei|entendi)$")
TOPIC_SWITCH = re.compile(r"^(?:mudando de assunto|agora outro assunto|voltando ao assunto)\b")
QUESTION_WORD = re.compile(r"^(?:onde|cadê|por que|quando|como|qual|quais|quem|quant[oa]s?|o que)\b")
YES_NO = re.compile(r"^(?:sim|não|claro que sim|claro que não|com certeza)(?:$|[,!.;])")
REFERENCE = re.compile(r"^(?:isso|isto|esse|essa|esses|essas|ele|ela|eles|elas|antes disso)\b")
INLINE_CONDITION = re.compile(r"\b(?:desde que|só se|só funciona se|a menos que)\b")
REFLEXIVE = re.compile(r"^se (?:chama|trata de|encontra|parece|refere)\b")
FEEDBACK = re.compile(r"\b(?:né|não é|tá certo)\?$")
TOPIC_WORD = re.compile(r"[^\W_]+")
STOP_WORDS = set("o a os as um uma uns umas de da do dos das e que em no na nos nas para pra por com se é tem eu ele ela eles elas isso isto esse essa onde como quando qual quem está fica".split())

# O marcador indica uma hipótese. O vínculo exige um antecedente compatível.
MARKERS = {
    "causa": r"porque|pois|por causa disso",
    "resultado": r"por isso|portanto|consequentemente|então foi assim que",
    "contraste": r"mas|porém|contudo|entretanto|ainda assim|por outro lado",
    "condicao": r"se|caso|desde que|a menos que|só funciona se",
    "reformulacao": r"ou seja|em outras palavras|isso significa que",
    "exemplo": r"por exemplo|como exemplo",
    "conclusao": r"em resumo|resumindo|para concluir|a conclusão é",
    "sequencia": r"depois disso|em seguida|aí (?:eu|você|a gente)",
    "correcao": r"(?:não[, ]+)?(?:na verdade|quer dizer|corrigindo|melhor dizendo)",
}
MARKER_PATTERNS = {name: re.compile(r"^(?:" + pattern + r")\b") for name, pattern in MARKERS.items()}
ACT_PATTERNS = {
    "instrucao": re.compile(r"^(?:faça|abra|clique|selecione|escolha|coloque|pressione|pegue|segure|digite)\b"),
    "pedido": re.compile(r"^(?:por favor\b|você pode\b|poderia\b|me ajuda\b)"),
    "explicacao": re.compile(r"^(?:o motivo é|a razão é|isso acontece porque|funciona assim)\b"),
    "acordo": re.compile(r"^(?:concordo|faz sentido|é isso mesmo|exatamente)\b"),
    "discordancia": re.compile(r"^(?:discordo|não concordo|não é bem assim|isso não procede)\b"),
    "objetivo_declarado": re.compile(r"^(?:hoje vamos|meu objetivo|preciso|vamos começar)\b"),
    "transicao": TOPIC_SWITCH,
    "inicio_turno": re.compile(r"^(?:bom|bem|ah),"),
}
INTERPRETATION = {"causa": "explicacao", "resultado": "consequencia"}
PAIRED = frozenset({"resposta", "contraste", "condicao", "discordancia", "preparacao_piadas", "retracao_humor"})
OPTIONAL = frozenset({"exemplo", "conclusao", "reformulacao", "acordo", "sequencia"})
NON_CONTENT = frozenset({"hesitacao", "escuta", "indeterminado"})


def _markers(phrase):
    for name, pattern in MARKER_PATTERNS.items():
        if name != "condicao" or not REFLEXIVE.match(phrase):
            match = pattern.match(phrase)
            if match:
                yield name, match[0]


@dataclass(frozen=True)
class SpeechAct:
    kind: str
    evidence: str


@dataclass(frozen=True)
class Dependency:
    dependent: int
    antecedent: int
    relation: str
    strength: str
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class RemovalIssue:
    action: str
    edge: Dependency
    removed: int
    retained: int


@dataclass(frozen=True)
class DiscourseGraph:
    acts: tuple[tuple[SpeechAct, ...], ...]
    edges: tuple[Dependency, ...]

    def validate_removals(self, removed_indices):
        """Verifica o conjunto final de unidades removidas, em qualquer ordem."""
        removed = set()
        for index in removed_indices:
            if type(index) is not int or not 0 <= index < len(self.acts):
                raise ValueError("Índice de unidade inválido.")
            removed.add(index)
        issues = []
        for edge in self.edges:
            antecedent_gone = edge.antecedent in removed
            dependent_gone = edge.dependent in removed
            if antecedent_gone == dependent_gone:
                continue
            if dependent_gone and edge.relation not in PAIRED:
                continue
            gone, retained = ((edge.antecedent, edge.dependent) if antecedent_gone
                              else (edge.dependent, edge.antecedent))
            action = "bloquear" if edge.strength == "forte" else "revisar"
            issues.append(RemovalIssue(action, edge, gone, retained))
        return tuple(issues)


def _classify(text):
    plain = text.strip(" .!?,…“”\"")
    if plain == "é" and text in {"é", "é.", "é!"}:
        return (SpeechAct("escuta", plain),)
    if HESITATION.fullmatch(plain):
        return (SpeechAct("hesitacao", plain),) if "?" not in text else (SpeechAct("pergunta", "?"),)
    if BACKCHANNEL.fullmatch(plain) and "?" not in text:
        return (SpeechAct("escuta", plain),)
    if not TOPIC_WORD.search(plain):
        return (SpeechAct("indeterminado", ""),)
    acts = []
    question = QUESTION_WORD.match(plain)
    feedback = FEEDBACK.search(text)
    if feedback:
        acts.append(SpeechAct("pedido_confirmacao", feedback[0]))
    elif "?" in text or (question and " " in plain and not re.match(r"^como (?:sempre|vimos|disse|prometido)\b", plain)):
        acts.append(SpeechAct("pergunta", "?" if "?" in text else question[0]))
    for name, pattern in ACT_PATTERNS.items():
        match = pattern.match(plain)
        if match:
            acts.append(SpeechAct(name, match[0]))
    for name, marker in _markers(plain):
        acts.append(SpeechAct(INTERPRETATION.get(name, name), marker))
    inline = INLINE_CONDITION.search(plain)
    if inline and all(act.kind != "condicao" for act in acts):
        acts.append(SpeechAct("condicao", inline[0]))
    return tuple(acts) or (SpeechAct("declaracao", ""),)


def _previous(items, text, kinds, index):
    for prior in range(index - 1, max(-1, index - MAX_UNITS - 1), -1):
        gap = items[index].start_ms - items[prior].end_ms
        if items[prior + 1].start_ms - items[prior].end_ms > MAX_GAP_MS:
            break
        if TOPIC_SWITCH.match(text[prior]):
            break
        if not 0 <= gap <= MAX_GAP_MS or items[prior].uncertain:
            continue
        if kinds[prior].isdisjoint(NON_CONTENT):
            yield prior


def _answer_evidence(question, response, shared):
    marker = QUESTION_WORD.match(question)
    if not marker:
        return "resposta sim/não" if YES_NO.match(response.rstrip(".!?")) else ""
    word = marker[0]
    patterns = {
        "onde": r"^(?:(?:fica|está|tá)\s+(?:na|no|em|perto|aqui|ali|lá)|perto|aqui|ali|lá)\b|^(?:na|no|em)\b[^.!?,]{1,32}[.!]?$",
        "cadê": r"^(?:(?:fica|está|tá)\s+(?:na|no|em|perto|aqui|ali|lá)|perto|aqui|ali|lá)\b|^(?:na|no|em)\b[^.!?,]{1,32}[.!]?$",
        "quando": r"\b(?:hoje|ontem|amanhã|depois|antes|às|na hora|segunda|terça)\b",
        "por que": r"^(?:porque|pois|por causa)\b",
        "como": r"^(?:primeiro|basta|é só|você precisa)\b",
    }
    if word.startswith("quant"):
        return "quantidade em resposta" if re.search(r"\b(?:\d+|dois|três|quatro|cinco|dez)\b", response) else ""
    pattern = patterns.get(word)
    if word in {"onde", "cadê"} and not shared and re.search(r"\b(?:tem|há|existe|acontece|funciona)\b", response):
        return ""
    if pattern and re.search(pattern, response):
        return "formato compatível com a pergunta"
    return "vocabulário em comum" if shared else ""


def build_graph(items, check_cancel):
    text = [unicodedata.normalize("NFC", item.text).casefold().strip() for item in items]
    acts = [_classify(phrase) if not item.uncertain else (SpeechAct("indeterminado", "transcrição incerta"),)
            for item, phrase in zip(items, text)]
    kinds = [{act.kind for act in unit} for unit in acts]
    content = [set(TOPIC_WORD.findall(phrase)) - STOP_WORDS for phrase in text]
    edges = []
    answered = set()
    for index, item in enumerate(items):
        if index % 128 == 0:
            check_cancel()
        if not kinds[index].isdisjoint(NON_CONTENT) or "transicao" in kinds[index]:
            continue
        candidates = list(_previous(items, text, kinds, index))
        if not candidates:
            continue
        phrase = text[index]
        # Perguntas abertas em sequência competem pelo vínculo. A pergunta mais
        # próxima encerra a busca, mesmo quando faltam pistas para ligá-la.
        answer_to = None
        for rank, prior in enumerate(candidates):
            if "pergunta" not in kinds[prior]:
                continue
            if prior in answered or rank > 1 or "pergunta" in kinds[index]:
                break
            shared = content[index] & content[prior]
            evidence = _answer_evidence(text[prior], phrase, shared)
            if evidence:
                other = items[prior].speaker
                turn = bool(item.speaker and other and item.speaker != other)
                question_word = QUESTION_WORD.match(text[prior])
                explicit_location = (question_word and question_word[0] in {"onde", "cadê"}
                                     and re.match(r"^(?:fica|está|tá)\s+(?:na|no|em|perto|aqui|ali|lá)\b", phrase))
                strong = bool(shared or explicit_location or
                              (turn and rank == 0 and evidence == "formato compatível com a pergunta")
                              or (evidence == "resposta sim/não" and rank == 0))
                edges.append(Dependency(index, prior, "resposta", "forte" if strong else "possivel", (evidence,)))
                acts[index] = (*acts[index], SpeechAct("resposta", evidence))
                if strong:
                    answered.add(prior)
                answer_to = prior
            break
        relation_edges = [(relation, marker) for relation, marker in _markers(phrase) if relation != "correcao"]
        for relation, mark in (("referencia", REFERENCE.match(phrase)), ("discordancia", ACT_PATTERNS["discordancia"].match(phrase)),
                               ("acordo", ACT_PATTERNS["acordo"].match(phrase))):
            if mark:
                relation_edges.append((relation, mark[0]))
        for relation, marker in relation_edges:
            if relation == "condicao" and marker in {"se", "caso"} and "," in phrase:
                continue
            # Marcadores relacionam o trecho ao antecedente imediato em termos
            # discursivos. Saltos por similaridade exigem outro tipo de evidência.
            prior = answer_to if relation in {"causa", "referencia"} and answer_to is not None else candidates[0]
            if relation == "causa" and answer_to is not None:
                continue
            shared = content[index] & content[prior]
            close = item.start_ms - items[prior].end_ms <= 3500
            clear = close and relation not in OPTIONAL and (bool(shared) or relation != "referencia")
            if relation == "condicao" and marker in {"se", "caso"}:
                clear = False
            strength = "forte" if clear else "possivel"
            evidence = (marker, "vocabulário em comum") if shared else (marker,)
            edges.append(Dependency(index, prior, relation, strength, evidence))
    return DiscourseGraph(tuple(acts), tuple(edges))
