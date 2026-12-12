"""Medições locais de síntese Pure C e de ruído em uma pausa indicada pelo editor."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import replace
from pathlib import Path
from statistics import median

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from berofel.services.ffmpeg import ffmpeg_path, ffprobe_path

TEXTS = {
    "curto": "Você ouviu? Eu achei que era a chuva, mas a janela estava fechada.",
    "medio": ("Quando entrei na cozinha, encontrei a xícara onde tinha deixado. "
              "O café ainda estava quente. Você voltou mais cedo? Ela olhou para mim, "
              "sorriu e apontou para a janela. Foi só então que eu ouvi os passos."),
}
ENGINES = {"turbo": "qwen3-tts-purec-mixed", "equilibrado": "qwen3-tts-purec-int8"}
SCENE = """[001 | V1]
Eu ia sair, mas parei quando ouvi a chave na porta. Você voltou mais cedo?
[002 | V2]
Voltei. A chuva apertou e eu lembrei que a janela do quarto ficou aberta.
[003 | V1]
Então era isso… Pega a toalha que eu vou lá fechar."""


def select_profile(profiles, identity):
    matches = [p for p in profiles if identity in (p["id"], p["name"])]
    if len(matches) != 1 or not matches[0]["authorized"] or matches[0]["language"] != "portuguese":
        raise ValueError("Selecione pelo nome ou ID um perfil autorizado de língua portuguesa.")
    return matches[0]


def require_guides(backend, profiles):
    if not backend.supports_emotion_by_example() or not all(
        p["reference_text_reviewed"] and p["reference_text"].strip() for p in profiles
    ):
        raise ValueError("A guia precisa de suporte do Pure C e de uma transcrição conferida em cada voz.")


def benchmark(args):
    from berofel.services import qwen3_purec_tts as backend
    from berofel.services.ai_cache import file_sha256
    from berofel.services.multivoice_narration import engine_cache_fingerprint
    from berofel.services.narration_service import NarrationRequest, generate_narration
    from berofel.services.voice_intelligence.capabilities import supports_request_seed
    from berofel.services.voice_profiles import VoiceProfileManager
    from scripts.validar_multivoice_ui_cache_real import ProcessTreeResourceSampler

    if not backend.is_ready():
        raise ValueError("Instale ou selecione o runtime Pure C já usado pelo editor.")
    profile = select_profile(VoiceProfileManager().list_profiles(), args.perfil)
    if args.guia:
        require_guides(backend, [profile])
    exe, _, _ = backend._layout()
    seed = 42 if supports_request_seed(exe) else None
    request = NarrationRequest(text=TEXTS[args.texto], voice=profile["sample_path"],
        consent=True, language="portuguese", thread_count=6, seed=seed,
        reference_text=profile["reference_text"] if args.guia else "",
        reference_text_reviewed=bool(args.guia), emotion_by_example=args.guia,
        sampling_profile=args.amostragem, title="ensaio")
    rows = []
    engines = [ENGINES[args.primeiro], next(v for k, v in ENGINES.items() if k != args.primeiro)]
    try:
        # Enroll once so that neither cold process pays a first-ever extraction
        # that the second configuration inherits. Disk/page cache is not reset.
        start = time.perf_counter()
        backend.prepare_voice_profile(request.voice, consent=True, engine=engines[0], thread_count=6)
        enrollment = time.perf_counter() - start
        if args.guia:
            backend._prepare_emotion_reference(request.voice, request.reference_text)
        for engine in engines:
            backend.stop_purec_worker()
            for i in range(args.repeticoes + 1):
                with tempfile.TemporaryDirectory(prefix="bfs-medicao-") as directory:
                    run = replace(request, engine=engine, project_path=str(Path(directory) / "ensaio.bfs"))
                    monitor = ProcessTreeResourceSampler().start()
                    try:
                        start = time.perf_counter()
                        result = generate_narration(run)
                        elapsed = time.perf_counter() - start
                    finally:
                        resources = monitor.stop()
                    if result.get("engine") != engine or result.get("threads") != 6 or result.get("cache_hit"):
                        raise ValueError("A execução diferiu do motor, das threads ou do cache previstos.")
                    audio = float(result["duration"])
                    synth = float(result["generation_seconds"])
                    if audio <= 0 or synth <= 0:
                        raise ValueError("A execução não informou tempos válidos.")
                    rows.append({"motor": engine, "rodada": i, "processo": "frio" if i == 0 else "quente",
                                 "audio_s": audio, "geracao_s": synth, "total_s": elapsed,
                                 "rtf_sintese": synth / audio, "rtf_total": elapsed / audio,
                                 "primeiro_pcm_apos_pedido_s": result.get("first_audio_chunk_seconds"),
                                 "carga_s": result.get("model_load_seconds"),
                                 "preparo_s": result.get("profile_prepare_seconds"),
                                 "perfil_em_cache": result.get("profile_cache_hit"),
                                 "condicionamento": result.get("conditioning_mode"),
                                 "rss_pico_gib": (resources or {}).get("peak_process_tree_rss_gib")})
                    if args.escuta_manual:
                        print(f"WAV temporário no PC: {result['path']}", file=sys.stderr)
                        print("Ouça no seu player, feche o arquivo e pressione Enter.", file=sys.stderr)
                        input()
    finally:
        backend.stop_purec_worker()
    summary = {}
    for engine in engines:
        hot = [r for r in rows if r["motor"] == engine and r["rodada"] > 0]
        summary[engine] = {
            metric: {"mediana": median(values), "minimo": min(values), "maximo": max(values)}
            for metric in ("rtf_sintese", "rtf_total", "total_s")
            if (values := [r[metric] for r in hot])}
    return {"texto_padrao": args.texto, "threads": 6, "seed": seed,
            "amostragem": args.amostragem, "guia": args.guia,
            "executavel_sha256": file_sha256(exe),
            "fingerprints_instalacao": {e: engine_cache_fingerprint(e) for e in engines},
            "preparo_inicial_com_servidor_s": enrollment, "rodadas": rows, "quentes": summary}


def _listen(label, path):
    print(f"Tomada {label} em {path}. Abra no seu player e feche o arquivo ao terminar.",
          file=sys.stderr)
    print("Dê três notas de 1 a 5, na ordem fluidez, fidelidade e finais de palavra. "
          "Separe por espaços ou pressione Enter para pular.", file=sys.stderr)
    while True:
        scores = input().split()
        if not scores:
            return None
        if len(scores) == 3 and all(item in {"1", "2", "3", "4", "5"} for item in scores):
            return dict(zip(("fluidez", "fidelidade", "finais"), map(int, scores), strict=True))
        print("Use três notas de 1 a 5 ou Enter.", file=sys.stderr)


def cadence_ab(args):
    from berofel.services import qwen3_purec_tts as backend
    from berofel.services.multivoice_narration import (
        _merge_wavs,
        create_script,
        generate_script_audio,
    )
    from berofel.services.narration_service import generate_narration
    from berofel.services.voice_intelligence.capabilities import supports_request_seed
    from berofel.services.voice_profiles import VoiceProfileManager

    if not backend.is_ready():
        raise ValueError("O ensaio exige o runtime Pure C do editor.")
    available = VoiceProfileManager().list_profiles()
    first = select_profile(available, args.perfil)
    second = select_profile(available, args.segundo_perfil) if args.segundo_perfil else first
    profiles = {p["id"]: p for p in (first, second)}
    if args.comparar == "guia":
        require_guides(backend, profiles.values())
    assignments = {"V1": {"profile_id": first["id"]}, "V2": {"profile_id": second["id"]}}
    engine = ENGINES[args.motor]
    exe, _, _ = backend._layout()
    seed = 42 if supports_request_seed(exe) else None
    trials = ["classic", "continuous"] if args.comparar == "ritmo" else ["continuous", "guided"]
    secrets.SystemRandom().shuffle(trials)
    artifact_dir = Path(getattr(args, "saida", "") or "").expanduser().resolve() if getattr(args, "saida", "") else None
    if artifact_dir is not None:
        artifact_dir.mkdir(parents=True, exist_ok=True)

    def synthesize(request, **kwargs):
        return generate_narration(replace(request, seed=seed), **kwargs)

    rows = []
    try:
        for label, mode in zip(("A", "B"), trials, strict=True):
            # The previous scene and every private intermediate are gone before starting the next.
            with tempfile.TemporaryDirectory(prefix="bfs-escuta-") as directory:
                root = Path(directory)
                script = create_script(SCENE, assignments, engine)
                script.reading_mode = mode
                generate_script_audio(script, profiles, str(root / "ensaio.bfs"), generator=synthesize)
                ordered = sorted(script.lines, key=lambda line: line.number)
                spacing = script.gaps_after()
                gaps = [spacing[line.id] for line in ordered[:-1]]
                scene = root / "escuta.wav"
                duration = _merge_wavs([Path(line.audio_path) for line in ordered], scene, timeline_gaps=gaps)
                ratings = _listen(label, scene) if args.escuta_manual else None
                output_path = None
                output_sha256 = None
                if artifact_dir is not None:
                    output_path = artifact_dir / f"take_{label}.wav"
                    pending = output_path.with_name(output_path.stem + ".pending.wav")
                    try:
                        shutil.copyfile(scene, pending)
                        with wave.open(str(pending), "rb") as check:
                            if check.getnframes() <= 0 or check.getframerate() <= 0:
                                raise ValueError("O WAV A/B não passou na validação.")
                        os.replace(pending, output_path)
                    finally:
                        pending.unlink(missing_ok=True)
                    output_sha256 = hashlib.sha256(output_path.read_bytes()).hexdigest()
                generated = [line for line in ordered if not line.cache_hit]
                synthesized_s = sum(line.synthesized_seconds for line in generated)
                inference_s = sum(line.generation_seconds for line in generated)
                rows.append({"tomada": label, "modo": mode, "duracao_s": duration,
                             "pausas_inseridas_s": gaps, "notas": ratings,
                             "tempo_fila_s": script.total_seconds,
                             "tempo_sintese_s": inference_s,
                             "rtf_sintese": inference_s / synthesized_s if synthesized_s else None,
                             "carga_modelo_s": script.model_load_seconds,
                             "primeira_fala_disponivel_s": script.first_audio_ready_seconds,
                             "wav_sha256": output_sha256,
                             "wav": str(output_path) if output_path is not None else None})
    finally:
        backend.stop_purec_worker()
    return {"motor": engine, "threads": 6, "seed": seed, "amostragem": "steady",
            "perfis_distintos": len(profiles), "comparacao": args.comparar, "tomadas": rows}


def _db(amplitude):
    return round(20 * math.log10(amplitude), 2) if amplitude > 0 else None


def noise_window(path: Path, start: float, end: float):
    """Analyze a caller-identified nonspeech interval at native sample rate/channels."""
    if not path.is_file() or not all(map(math.isfinite, (start, end))) or start < 0 or not 0.04 <= end - start <= 5:
        raise ValueError("Informe um arquivo e uma pausa de 40 ms a 5 s em cada tomada.")
    probe = ffprobe_path()
    if not probe:
        raise ValueError("O diagnóstico requer o FFprobe usado pelo editor.")
    metadata = subprocess.run([probe, "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=sample_rate,channels", "-of", "json", str(path.resolve())],
        capture_output=True, check=True, timeout=20)
    streams = json.loads(metadata.stdout)["streams"]
    if not streams:
        raise ValueError("O arquivo não contém uma faixa de áudio.")
    rate, channels = int(streams[0]["sample_rate"]), int(streams[0]["channels"])
    decoded = subprocess.run([ffmpeg_path(), "-hide_banner", "-v", "error", "-nostdin",
        "-i", str(path.resolve()), "-map", "0:a:0", "-ss", str(start), "-t", str(end - start),
        "-vn", "-f", "f32le", "-c:a", "pcm_f32le", "pipe:1"],
        capture_output=True, check=True, timeout=60)
    pcm = np.frombuffer(decoded.stdout, dtype="<f4").reshape(-1, channels).astype(np.float64)
    if len(pcm) < round((end - start) * rate) - 1 or not np.isfinite(pcm).all():
        raise ValueError("A pausa solicitada excede o áudio ou contém amostras inválidas.")
    n = max(8, round(0.020 * rate))
    rows = pcm[:(len(pcm) // n) * n].reshape(-1, n, channels)
    window = np.hanning(n)
    spectrum = np.fft.rfft((rows - rows.mean(axis=1, keepdims=True)) * window[None, :, None], axis=1)
    freq = np.fft.rfftfreq(n, 1 / rate)
    band = (freq >= 4000) & (freq < min(10000, rate / 2))
    # One-sided Parseval energy. The selected band excludes DC and Nyquist.
    hf = None
    if np.any(band):
        power = 2 * (np.abs(spectrum[:, band, :]) ** 2).sum(axis=1) / (n * (window @ window))
        hf = _db(float(np.sqrt(power.mean(axis=0)).max()))
    return {"taxa_hz": rate, "canais": channels, "inicio_s": start, "fim_s": end,
            "silencio_digital": not bool(np.any(pcm)),
            "rms_dbfs_canal_mais_forte": _db(float(np.sqrt((pcm * pcm).mean(axis=0)).max())),
            "pico_dbfs": _db(float(np.abs(pcm).max())), "agudos_rms_dbfs_canal_mais_forte": hf,
            "faixa_agudos_hz": [4000, min(10000, rate / 2)] if np.any(band) else None,
            "fracao_amostras_a_plena_escala": float((np.abs(pcm) >= 32767 / 32768).mean())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    performance = commands.add_parser("desempenho")
    performance.add_argument("--perfil", required=True)
    performance.add_argument("--texto", choices=TEXTS, default="curto")
    performance.add_argument("--primeiro", choices=ENGINES, default="turbo")
    performance.add_argument("--repeticoes", type=int, choices=range(1, 9), default=3, help="Rodadas quentes por motor")
    performance.add_argument("--amostragem", choices=("steady", "natural"), default="steady")
    performance.add_argument("--guia", action="store_true")
    performance.add_argument("--escuta-manual", action="store_true")
    listening = commands.add_parser("cadencia", help="Compare A/B na fila real, mantendo uma cena de cada vez.")
    listening.add_argument("--perfil", required=True)
    listening.add_argument("--segundo-perfil", help="Perfil autorizado da segunda personagem")
    listening.add_argument("--motor", choices=ENGINES, default="equilibrado")
    listening.add_argument("--comparar", choices=("ritmo", "guia"), default="ritmo")
    listening.add_argument("--saida", help="Diretório privado para preservar uma cópia A/B por tomada")
    listening.add_argument("--escuta-manual", action="store_true")
    noise = commands.add_parser("ruido", help="Use a mesma pausa sem fala do sinal bruto e do tratado.")
    noise.add_argument("--trecho", action="append", nargs=3, required=True, metavar=("ARQUIVO", "INICIO", "FIM"))
    args = parser.parse_args()
    try:
        if args.command == "cadencia":
            result = cadence_ab(args)
        elif args.command == "desempenho":
            result = benchmark(args)
        else:
            result = [noise_window(Path(path), float(a), float(b)) for path, a, b in args.trecho]
    except (EOFError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Medição interrompida: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
