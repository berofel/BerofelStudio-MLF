"""Offline attenuation of a measured, stationary high-frequency noise floor in PCM16 speech."""

from __future__ import annotations

import math
import os
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

VERSION = 1
LIMITS_DB = {"moderado": 10, "forte": 16}
_EPS = 1e-18


def _db(power):
    return 10 * np.log10(np.maximum(power, _EPS))


def _format(stream):
    rate, channels = stream.getframerate(), stream.getnchannels()
    if (
        stream.getcomptype() != "NONE"
        or stream.getsampwidth() != 2
        or channels not in (1, 2)
        or not 12000 <= rate <= 96000
    ):
        raise ValueError("Use WAV PCM16 mono ou estéreo, entre 12 e 96 kHz.")
    if stream.getnframes() < 1:
        raise ValueError("O WAV está vazio.")
    return rate, channels


def _read(stream, start, count):
    stream.setpos(start)
    samples = np.frombuffer(stream.readframes(count), dtype="<i2")
    if samples.size != count * stream.getnchannels():
        raise ValueError("O WAV termina antes do último frame declarado.")
    return samples.reshape(count, stream.getnchannels())


def _interval(bounds, rate, total, minimum):
    a, b = bounds
    if (
        not all(map(math.isfinite, bounds))
        or a < 0
        or b <= a
        or b > total / rate + 0.5 / rate
    ):
        raise ValueError("O intervalo deve estar inteiro dentro do WAV.")
    start, end = round(a * rate), min(round(b * rate), total)
    if end - start < minimum:
        raise ValueError(f"O intervalo deve ter pelo menos {minimum / rate:.2f} s.")
    return start, end


def _bins(rate):
    size = 2 ** round(math.log2(rate * 0.023))
    freq = np.fft.rfftfreq(size, 1 / rate)
    window = np.sin(np.pi * (np.arange(size) + 0.5) / size)
    return window, freq


@dataclass
class Channel:
    reason: str
    profile: np.ndarray | None = None
    groups: int = 0
    band_dbfs: float | None = None


@dataclass
class Estimate:
    rate: int
    count: int
    channels: list[Channel]
    method: str

    def report(self):
        return {
            "versao": VERSION,
            "taxa_hz": self.rate,
            "frames": self.count,
            "metodo": self.method,
            "canais": [
                {
                    "decisao": c.reason,
                    "grupos_de_ruido": c.groups,
                    "fundo_agudo_dbfs": c.band_dbfs,
                }
                for c in self.channels
            ],
        }


def _channel_profile(power, positions, voice, high, norm, manual):
    # One observation averages six independent FFT windows. Keep digital silence
    # in the population so an isolated /s/ cannot impersonate continuous hiss.
    low_levels = _db(power[:, voice].sum(axis=1) * norm)
    high_levels = _db(power[:, high].sum(axis=1) * norm)
    if manual:
        quiet = np.ones(len(power), dtype=bool)
    else:
        speech_level = np.percentile(low_levels, 90)
        quiet = low_levels <= min(speech_level - 9, np.percentile(low_levels, 20) + 4)
        if quiet.sum() < 3:
            return Channel("pausas_insuficientes")
        # Require room tone on both sides of at least one speech block.
        edges = np.flatnonzero(quiet)
        if not np.any(low_levels[edges[0] : edges[-1] + 1] >= speech_level - 3):
            return Channel("pausas_insuficientes")
    levels = high_levels[quiet]
    if np.percentile(levels, 25) < -67:
        return Channel("sem_fundo_agudo_continuo")
    if np.percentile(levels, 85 if manual else 65) - np.percentile(levels, 15) > 6:
        return Channel("fundo_variavel_ou_fala")
    chosen = quiet & (np.abs(high_levels - np.median(levels)) <= 3)
    idx = np.flatnonzero(chosen)
    if len(idx) < (1 if manual else 3):
        return Channel("amostra_inconclusiva")
    if not manual and (
        not np.any(low_levels[idx[0] : idx[-1] + 1] >= speech_level - 3)
        or positions[idx[-1]] - positions[idx[0]] < 2
    ):
        return Channel("pausas_insuficientes")
    spectrum = np.median(power[chosen], axis=0)
    band = spectrum[high]
    flatness = np.exp(np.log(band + _EPS).mean()) / max(float(band.mean()), _EPS)
    concentration = band.max() / max(float(band.sum()), _EPS)
    if flatness < 0.24 or concentration > 0.16:
        return Channel("agudo_tonal_ou_banda_estreita")
    if manual:
        voice_bins = spectrum[voice]
        tonal_voice = voice_bins.max() / max(voice_bins.sum(), _EPS)
        if tonal_voice > 0.30 and spectrum[voice].sum() > 2 * band.sum():
            return Channel("possivel_voz_na_pausa")
    return Channel(
        "perfil_de_chiado",
        spectrum,
        len(idx),
        round(float(np.median(high_levels[chosen])), 2),
    )


def estimate(stream, pause=None, control=None):
    rate, channels = _format(stream)
    total = stream.getnframes()
    _read(
        stream, total - 1, 1
    )  # Reject truncated inputs even outside sampled intervals.
    window, freq = _bins(rate)
    size = len(window)
    group = 6 * size
    if pause is None:
        start, end = 0, total
    else:
        start, end = _interval(pause, rate, total, 2 * group)
    group_count = (end - start) // group
    if not group_count:
        return Estimate(
            rate,
            total,
            [Channel("trecho_curto") for _ in range(channels)],
            "automatico",
        )
    # Bound memory and distribute probes over the whole recording, including its end.
    positions = np.unique(
        np.linspace(0, group_count - 1, min(120, group_count)).round().astype(int)
    )
    power = []
    for pos in positions:
        if control:
            control.checkpoint()
        raw = _read(stream, start + int(pos) * group, group) / 32768.0
        data = raw.reshape(6, size, channels) * window[None, :, None]
        power.append((np.abs(np.fft.rfft(data, axis=1)) ** 2).mean(axis=0))
    power = np.asarray(power)
    voice = (freq >= 180) & (freq <= 2800)
    high = (freq >= 4000) & (freq < min(10000, rate / 2))
    norm = 2 / (size * (window @ window))
    findings = [
        _channel_profile(
            power[:, :, c], positions, voice, high, norm, pause is not None
        )
        for c in range(channels)
    ]
    return Estimate(
        rate, total, findings, "pausa_indicada" if pause is not None else "automatico"
    )


def _frequency_smooth(values):
    padded = np.pad(values, ((0, 0), (2, 2)), mode="edge")
    return (
        padded[:, :-4]
        + 2 * padded[:, 1:-3]
        + 3 * padded[:, 2:-2]
        + 2 * padded[:, 3:-1]
        + padded[:, 4:]
    ) / 9


def _render_channel(padded, window, freq, noise, floor):
    size = len(window)
    hop = size // 2
    frames = np.lib.stride_tricks.sliding_window_view(padded, size)[::hop]
    spec = np.fft.rfft(frames * window)
    power = _frequency_smooth(np.abs(spec) ** 2)
    extended = np.pad(power, ((1, 1), (0, 0)), mode="edge")
    power = 0.25 * extended[:-2] + 0.5 * extended[1:-1] + 0.25 * extended[2:]
    # Magnitude spectral subtraction with a gain floor. A strong local consonant
    # owns its bin. Low frequencies are bypassed and the transition is gradual.
    gain = np.sqrt(np.maximum(floor**2, 1 - 1.65 * noise / np.maximum(power, _EPS)))
    high = (freq >= 4000) & (freq < min(10000, freq[-1]))
    ratio = power[:, high].sum(axis=1) / max(float(noise[high].sum()), _EPS)
    protect = np.clip((_db(ratio) - 4) / 9, 0, 1)[:, None]
    band_weight = 0.5 - 0.5 * np.cos(np.pi * np.clip((freq - 1500) / 2000, 0, 1))
    gain = 1 - (1 - gain) * band_weight * (1 - protect)
    out_frames = np.fft.irfft(spec * gain, n=size) * window
    # Complementary squared sine windows sum to one with 50% overlap.
    return (out_frames[:-1, hop:] + out_frames[1:, :hop]).reshape(-1)


def _blocks(stream, profile, strength, control):
    rate, channels = _format(stream)
    window, freq = _bins(rate)
    hop = len(window) // 2
    floor = 10 ** (-LIMITS_DB[strength] / 20)
    noises = [
        None if c.profile is None else _frequency_smooth(c.profile[None, :])[0]
        for c in profile.channels
    ]
    for pos in range(0, profile.count, 96 * hop):
        if control:
            control.checkpoint()
        length = min(96 * hop, profile.count - pos)
        rounded = math.ceil(length / hop) * hop
        # Two halo hops cover both overlap-add and the three-frame decision smoother.
        start, end = max(0, pos - 2 * hop), min(profile.count, pos + rounded + 2 * hop)
        raw = _read(stream, start, end - start)
        original = raw[pos - start : pos - start + length]
        out = original.copy()
        for ch in range(channels):
            if noises[ch] is None:
                continue
            padded = np.zeros(rounded + 4 * hop)
            offset = start - pos + 2 * hop
            padded[offset : offset + len(raw)] = raw[:, ch] / 32768.0
            center = _render_channel(padded, window, freq, noises[ch], floor)[
                hop : hop + length
            ]
            out[:, ch] = np.clip(np.rint(center * 32768), -32768, 32767).astype("<i2")
        yield original, out


def interval_levels(path, bounds):
    """Measure one caller-identified pause or voiced passage in native PCM."""
    with wave.open(str(path), "rb") as stream:
        rate, channels = _format(stream)
        window, freq = _bins(rate)
        size = len(window)
        start, end = _interval(bounds, rate, stream.getnframes(), size)
        bins = (freq >= 4000) & (freq < min(10000, rate / 2))
        squares, highsum = np.zeros(channels), np.zeros(channels)
        peak, rails, windows = 0, 0, 0
        for at in range(start, end, 96 * size):
            pcm = _read(stream, at, min(96 * size, end - at)) / 32768.0
            squares += (pcm**2).sum(axis=0)
            peak = max(peak, float(np.abs(pcm).max()))
            rails += int(np.count_nonzero((pcm <= -1) | (pcm >= 32767 / 32768)))
            k = len(pcm) // size
            if k:
                frames = (
                    pcm[: k * size].reshape(k, size, channels) * window[None, :, None]
                )
                highsum += (np.abs(np.fft.rfft(frames, axis=1)[:, bins, :]) ** 2).sum(
                    axis=(0, 1)
                )
                windows += k

        def level(p):
            return round(float(_db(p)), 2) if p > 0 else None

        return {
            "rms_dbfs": [level(v / (end - start)) for v in squares],
            "agudos_dbfs": [
                level(v * 2 / (size * (window @ window) * windows)) for v in highsum
            ],
            "faixa_hz": [4000, min(10000, rate / 2)],
            "pico_dbfs": level(peak**2),
            "amostras_no_limite": rails,
            "frames": end - start,
        }


def tonal_peaks(path, bounds):
    """Flag narrow lines in a specified pause. Frequency alone does not identify their source."""
    with wave.open(str(path), "rb") as stream:
        rate, _ = _format(stream)
        a, b = _interval(bounds, rate, stream.getnframes(), 1)
        n = min(rate, b - a)
        if n < rate / 3:
            return {"resolucao_insuficiente": True}
        pcm = _read(stream, a + (b - a - n) // 2, n) / 32768.0
    window = np.hanning(n)
    power = (np.abs(np.fft.rfft(pcm * window[:, None], axis=0)) ** 2) * (
        2 / (n * (window @ window))
    )
    freq = np.fft.rfftfreq(n, 1 / rate)
    high_bins = np.flatnonzero((freq >= 3500) & (freq < rate * 0.49))
    channels = []

    def narrow(channel, index, radius):
        distance = np.abs(freq - freq[index])
        around = channel[(distance >= max(7.0, 2.5 * rate / n)) & (distance <= radius)]
        return (
            len(around)
            and channel[index] > 10 ** (-68 / 10)
            and channel[index] > max(float(np.median(around)), _EPS) * 40
        )

    for channel in power.T:
        mains = []
        for base in (50, 60):
            for harmonic in (1, 2, 3, 4):
                target = base * harmonic
                near = np.flatnonzero(np.abs(freq - target) <= max(2.0, rate / n))
                index = near[np.argmax(channel[near])]
                if narrow(channel, index, 18):
                    mains.append(round(float(freq[index]), 1))
        index = high_bins[np.argmax(channel[high_bins])]
        channels.append(
            {
                "picos_proximos_de_50_60_e_harmonicas_hz": sorted(set(mains)),
                "pico_agudo_estreito_hz": round(float(freq[index]), 1)
                if narrow(channel, index, 160)
                else None,
            }
        )
    return {"resolucao_hz": round(rate / n, 2), "canais": channels}


def reduce_wav(
    source,
    destination,
    strength="moderado",
    *,
    pause=None,
    control=None,
    residue=False,
    copy_if_bypassed=True,
):
    """Write a new WAV atomically. Refuse overwrites, including the source or its aliases."""
    if strength not in LIMITS_DB:
        raise ValueError("Intensidade de chiado desconhecida.")
    source, dest = Path(source), Path(destination)
    if dest.exists() or dest.is_symlink() or source.resolve() == dest.resolve():
        raise FileExistsError(
            "Escolha um nome de saída livre. O original deve ser preservado."
        )
    pending = None
    try:
        with wave.open(str(source), "rb") as stream:
            profile = estimate(stream, pause, control)
            applied = any(c.profile is not None for c in profile.channels)
            report = profile.report() | {"aplicado": applied, "intensidade": strength}
            if not applied and not copy_if_bypassed:
                return report
            fd, pending = tempfile.mkstemp(dir=dest.parent, suffix=".hiss.tmp")
            os.close(fd)
            if not applied and not residue:
                with source.open("rb") as src, open(pending, "wb") as dst:
                    while block := src.read(256 * 1024):
                        if control:
                            control.checkpoint()
                        dst.write(block)
            else:
                peak = 0
                with wave.open(pending, "wb") as sink:
                    sink.setparams(stream.getparams())
                    for original, cleaned in _blocks(
                        stream, profile, strength, control
                    ):
                        if residue:
                            removed = original.astype(np.int32) - cleaned
                            cleaned = np.clip(removed, -32768, 32767).astype("<i2")
                        peak = max(peak, int(cleaned.max()), -int(cleaned.min()))
                        sink.writeframesraw(cleaned.tobytes())
                report["pico_saida"] = peak / 32768.0
        if control:
            control.checkpoint()
        # Same directory, no replacement even if two jobs choose the same name.
        if os.name == "nt":
            os.rename(pending, dest)  # Windows refuses an existing destination.
        else:
            os.link(pending, dest)
        return report
    finally:
        if pending is not None:
            Path(pending).unlink(missing_ok=True)
