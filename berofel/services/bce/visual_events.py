"""Análise visual offline. Coordenadas em ms de mídia, fim exclusivo."""

from collections import deque
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
import re
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic


_HEADER = re.compile(r"\bpts_time:\s*(\S+)")
_KEYS = {
    "lavfi.signalstats.YAVG": "brightness",
    "lavfi.signalstats.YDIF": "difference",
    "lavfi.scd.score": "scene",
    "lavfi.freezedetect.freeze_start": "freeze_start",
    "lavfi.freezedetect.freeze_end": "freeze_end",
}
_VISUAL_CUE = re.compile(
    r"\b(?:vou (?:te )?mostrar|vou abrir|vou apertar|vou clicar|olha (?:a tela|o resultado|isso|só o que acontece)"
    r"|veja (?:a tela|o resultado|isso|o que acontece)|repar[ea] n[oa] (?:tela|resultado|detalhe)"
    r"|presta atenção n[oa] (?:tela|resultado|detalhe))\b", re.IGNORECASE)
_NEGATED = re.compile(r"\b(?:não|nunca)\s+(?:\w+\s+){0,2}$", re.IGNORECASE)
_REPORTED = re.compile(r"\b(?:disse|falou|escreveu|citou|se)\b|[“”\"«»]", re.IGNORECASE)


@dataclass(frozen=True, order=True)
class Span:
    start_ms: int
    end_ms: int

    def __post_init__(self):
        if type(self.start_ms) is not int or type(self.end_ms) is not int or not 0 <= self.start_ms < self.end_ms:
            raise ValueError("Intervalo inválido em milissegundos.")

    def overlaps(self, other):
        return self.start_ms < other.end_ms and other.start_ms < self.end_ms


@dataclass(frozen=True)
class Region:
    """Região escolhida no editor, em frações da largura e altura do quadro."""

    x: float
    y: float
    width: float
    height: float

    def __post_init__(self):
        if not (0 <= self.x < 1 and 0 <= self.y < 1 and .05 <= self.width <= 1 - self.x + 1e-9
                and .05 <= self.height <= 1 - self.y + 1e-9):
            raise ValueError("Região visual fora do quadro ou menor que 5%.")


@dataclass(frozen=True)
class Options:
    fps: int = 4
    width: int = 256
    scene_threshold: float = 10.0
    region: Region | None = None
    threads: int = 2
    timeout_s: float = 120.0

    def __post_init__(self):
        if type(self.fps) is not int or not 2 <= self.fps <= 12:
            raise ValueError("Amostragem deve estar entre 2 e 12 fps.")
        if type(self.width) is not int or not 96 <= self.width <= 640 or self.width % 2:
            raise ValueError("Largura de análise deve ser par e estar entre 96 e 640.")
        if not isfinite(self.scene_threshold) or not 1 <= self.scene_threshold <= 100:
            raise ValueError("Limiar de cena inválido.")
        if type(self.threads) is not int or not 1 <= self.threads <= 4:
            raise ValueError("Número de threads de decodificação inválido.")
        if not isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("Limite de tempo inválido.")


@dataclass(frozen=True)
class Sample:
    time_ms: int
    brightness: float | None = None
    difference: float | None = None
    scene: float | None = None
    freeze_start: float | None = None
    freeze_end: float | None = None


@dataclass(frozen=True)
class VisualEvent:
    span: Span
    kind: str
    score: float = 0.0


@dataclass(frozen=True)
class Scan:
    coverage: tuple[Span, ...] = ()
    events: tuple[VisualEvent, ...] = ()
    warnings: tuple[str, ...] = ()
    sample_step_ms: int = 250


@dataclass(frozen=True)
class VisualAdvice:
    span: Span
    action: str
    reasons: tuple[str, ...]
    protected: tuple[Span, ...] = ()


class _FFmpegError(Exception):
    pass


def _merge(spans, gap=0):
    merged = []
    for span in sorted(spans):
        if merged and span.start_ms <= merged[-1].end_ms + gap:
            merged[-1] = Span(merged[-1].start_ms, max(merged[-1].end_ms, span.end_ms))
        else:
            merged.append(span)
    return tuple(merged)


def _parse(lines, origin_ms):
    time_ms, values = None, {}
    for line in lines:
        match = _HEADER.search(line)
        if match:
            if time_ms is not None and values:
                yield Sample(time_ms, **values)
            try:
                pts = float(match[1])
            except ValueError:
                pts = float("nan")
            time_ms = origin_ms + round(pts * 1000) if isfinite(pts) and pts >= 0 else None
            values = {}
        elif time_ms is not None:
            key, _, value = line.strip().partition("=")
            if key in _KEYS:
                try:
                    number = float(value)
                except ValueError:
                    continue
                if isfinite(number):
                    values[_KEYS[key]] = number
    if time_ms is not None and values:
        yield Sample(time_ms, **values)


def _seconds(ms):
    return f"{ms / 1000:.3f}"


def _filters(options):
    sample = f"[0:V:0]fps={options.fps}:start_time=0,scale={options.width}:-2,format=yuv420p"
    full = (f"signalstats,scdet=threshold={options.scene_threshold},freezedetect=n=-48dB:d=0.75,"
            "metadata=mode=print:file=visual.txt[full]")
    roi = options.region
    if roi is None:
        return f"{sample},{full}", ("-map", "[full]")
    crop = f"crop=w=iw*{roi.width}:h=ih*{roi.height}:x=iw*{roi.x}:y=ih*{roi.y}"
    graph = f"{sample},split[base][region];[base]{full};[region]{crop},signalstats,metadata=mode=print:file=region.txt[roi]"
    return graph, ("-map", "[full]", "-map", "[roi]")


def _run(ffmpeg, source, span, options, check_cancel):
    filters, mappings = _filters(options)
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", str(options.threads),
               "-ss", _seconds(span.start_ms), "-t", _seconds(span.end_ms - span.start_ms),
               "-i", str(source), "-filter_complex_threads", "1", "-filter_complex", filters,
               *mappings, "-an", "-sn", "-dn", "-f", "null", "-"]
    with TemporaryDirectory(prefix="bce-visual-") as temp:
        try:
            process = subprocess.Popen(
                command, cwd=temp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError as error:
            raise _FFmpegError("Executável FFmpeg indisponível.") from error
        except OSError as error:
            raise _FFmpegError("Não foi possível iniciar a análise local de vídeo.") from error
        with process:
            try:
                deadline = monotonic() + options.timeout_s
                while True:
                    check_cancel()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise _FFmpegError("O FFmpeg excedeu o tempo da análise visual.")
                    try:
                        if process.wait(timeout=min(.15, remaining)):
                            raise _FFmpegError("O FFmpeg não completou a análise visual.")
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        check_cancel()
        main_file = Path(temp, "visual.txt")
        if not main_file.is_file():
            return [], {}
        with main_file.open(encoding="utf-8") as handle:
            full = list(_parse(handle, span.start_ms))
        regional_file = Path(temp, "region.txt")
        region = {}
        if options.region and regional_file.is_file():
            with regional_file.open(encoding="utf-8") as handle:
                region = {sample.time_ms: sample.difference for sample in _parse(handle, span.start_ms)}
        return full, region


def _contrast_pulse(frames, index, step):
    if not 0 < index < len(frames) - 1:
        return False
    before, peak, after = frames[index - 1:index + 2]
    left, middle, right = before.brightness, peak.brightness, after.brightness
    return (None not in (left, middle, right) and after.time_ms - before.time_ms <= step * 2 + 2
            and abs(left - right) <= 7 and abs(middle - left) >= 24
            and abs(middle - right) >= 24)


def _events(frames, region, span, options, check_cancel):
    step = round(1000 / options.fps)
    pulses = {frames[index].time_ms for index in range(1, len(frames) - 1)
              if _contrast_pulse(frames, index, step)}
    history = deque(maxlen=options.fps * 2)
    regional_history = deque(maxlen=options.fps * 2)
    freeze, last = None, None
    for index, sample in enumerate(frames):
        if index % 128 == 0:
            check_cancel()
        at = sample.time_ms
        if not span.start_ms <= at < span.end_ms:
            continue
        last = at
        if sample.freeze_start is not None:
            freeze = max(span.start_ms, span.start_ms + round(sample.freeze_start * 1000))
        if sample.freeze_end is not None and freeze is not None:
            stop = min(span.end_ms, span.start_ms + round(sample.freeze_end * 1000))
            if stop > freeze:
                yield VisualEvent(Span(freeze, stop), "imagem_estavel")
            freeze = None
        diff, local = sample.difference, region.get(at)
        broad_limit = max(7, 2.3 * median(history)) if history else 7
        regional_limit = max(6, 2.4 * median(regional_history)) if regional_history else 6
        window = Span(max(span.start_ms, at - step), min(span.end_ms, at + step))
        # A subida e a recuperação do mesmo pulso não contam como duas cenas.
        if at in pulses:
            yield VisualEvent(window, "pulso_de_luz", abs(diff or 0))
        elif not any(at - delta in pulses for delta in range(step - 1, step + 2)):
            if sample.scene is not None and sample.scene >= options.scene_threshold:
                yield VisualEvent(window, "mudanca_brusca", sample.scene)
            elif local is not None and local >= regional_limit and local >= 2 * (diff or 0):
                yield VisualEvent(window, "mudanca_na_regiao", local)
            elif diff is not None and index >= options.fps // 2 and diff >= broad_limit:
                yield VisualEvent(window, "movimento_atipico", diff)
        if diff is not None:
            history.append(diff)
        if local is not None:
            regional_history.append(local)
    if freeze is not None and last is not None and last > freeze:
        yield VisualEvent(Span(freeze, last), "imagem_estavel")


def scan_video(path, windows, *, ffmpeg="ffmpeg", options=Options(), check_cancel=lambda: None):
    """Extrai metadados em janelas selecionadas. Falhas deixam cobertura em aberto."""
    windows = _merge(windows)
    step = round(1000 / options.fps)
    if not windows:
        return Scan(sample_step_ms=step)
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        return Scan(warnings=("Arquivo de vídeo indisponível.",), sample_step_ms=step)
    executable = str(ffmpeg)
    if isinstance(ffmpeg, Path) or "/" in executable or "\\" in executable:
        executable = str(Path(executable).expanduser().resolve())
    coverage, events, warnings = [], [], []
    # Pequena margem para reconhecer o estado anterior e a recuperação de um flash.
    padded = _merge((Span(max(0, span.start_ms - 750), span.end_ms + 750) for span in windows), gap=350)
    for span in padded:
        check_cancel()
        try:
            frames, regional = _run(executable, source, span, options, check_cancel)
        except _FFmpegError as error:
            warnings.append(str(error))
            continue
        frames = [frame for frame in frames if span.start_ms <= frame.time_ms < span.end_ms
                  and frame.difference is not None and frame.scene is not None]
        if not frames:
            warnings.append("Janela sem amostras visuais válidas.")
            continue
        if options.region and not regional:
            warnings.append("Região visual sem amostras válidas.")
            continue
        start = previous = frames[0].time_ms
        for frame in frames[1:]:
            if frame.time_ms - previous > step + 2:
                coverage.append(Span(start, min(span.end_ms, previous + step)))
                start = frame.time_ms
            previous = frame.time_ms
        # Sem um quadro posterior, o fim fica no último instante observado.
        if previous > start:
            coverage.append(Span(start, previous))
        events.extend(_events(frames, regional, span, options, check_cancel))
    return Scan(_merge(coverage), tuple(events), tuple(dict.fromkeys(warnings)), step)


def visual_promises(segments):
    """Janelas após pedidos explícitos para observar algo na imagem."""
    pending = []
    for segment in segments:
        if segment.uncertain or _REPORTED.search(segment.text):
            continue
        if any(not _NEGATED.search(segment.text[:match.start()]) for match in _VISUAL_CUE.finditer(segment.text)):
            pending.append(Span(segment.end_ms, segment.end_ms + 2500))
    return _merge(pending)


def advise_visual(proposals, scan, *, promises=(), timing=(), pinned=()):
    """Avalia os intervalos finais de corte/aceleração. A ação fica com o editor."""
    promises, timing, pinned = tuple(promises), tuple(timing), tuple(pinned)
    decisions = []
    for span in proposals:
        matching = [event for event in scan.events if span.overlaps(event.span)]
        tags = {event.kind for event in matching}
        protected = []
        reasons = []
        action = "sem_objecao"
        if not any(part.start_ms <= span.start_ms and part.end_ms >= span.end_ms for part in scan.coverage):
            action = "revisar"
            reasons.append("cobertura visual parcial ou ausente")
        focus = [part for part in promises if span.overlaps(part)]
        if focus:
            action = "revisar"
            reasons.append("a fala anterior pede atenção à imagem")
        if tags.intersection({"mudanca_brusca", "mudanca_na_regiao", "movimento_atipico", "pulso_de_luz"}):
            action = "revisar"
            reasons.extend(sorted(tags - {"imagem_estavel"}))
        for event in matching:
            if (event.kind in {"mudanca_brusca", "mudanca_na_regiao"}
                    and any(event.span.overlaps(part) for part in focus)):
                protected.append(Span(max(span.start_ms, event.span.start_ms - 350),
                                      min(span.end_ms, event.span.end_ms + 800)))
                action = "manter"
        if any(span.overlaps(part) for part in timing):
            action = "revisar" if action == "sem_objecao" else action
            reasons.append("pausa de preparação para o desfecho")
        pins = [Span(max(span.start_ms, part.start_ms), min(span.end_ms, part.end_ms))
                for part in pinned if span.overlaps(part)]
        if pins:
            action = "manter"
            reasons.append("intervalo protegido pelo projeto")
            protected.extend(pins)
        if "imagem_estavel" in tags:
            reasons.append("imagem com baixa variação")
        decisions.append(VisualAdvice(span, action, tuple(reasons), _merge(protected)))
    return tuple(decisions)
