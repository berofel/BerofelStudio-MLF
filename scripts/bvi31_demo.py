"""Generate a local BVI 3.1 A/B/C audition set from the supplied demo plan.

No autoplay, cloud calls, model downloads, profile overwrites, or asset
fabrication. B is refused unless all reviewed vectors are already local.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import wave
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from berofel.services.narration_service import NarrationRequest, generate_narration
from berofel.services.voice_intelligence.bvi31.adapter import plan_script
from berofel.services.voice_intelligence.bvi31.emotion_assets import BLOBS, inspect
from berofel.services.voice_intelligence.bvi31.performance import Directive


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_plan(path: Path) -> tuple[str, list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    units = data.get("segments") or []
    if not units or any(not str(item.get("text") or "").strip() for item in units):
        raise ValueError("demo_plan.json não contém segmentos de texto válidos.")
    # The attachment's JSON contains two literal U+FFFD replacement chars in
    # otherwise obvious PT-BR words. Correct only these known fixture strings
    # in memory; the user-provided ZIP/JSON is never modified.
    repaired = []
    for item in units:
        clone = dict(item)
        clone["text"] = str(clone["text"]).replace("Voc�", "Você").replace(
            "not�cia", "notícia")
        repaired.append(clone)
    text = " ".join(item["text"].strip() for item in repaired)
    cursor = 0
    directives = []
    for item in repaired:
        value = item.get("control") or {}
        start, end = cursor, cursor + len(item["text"])
        cursor = end + 1
        directives.append(Directive(start, end,
            str(value.get("style") or item.get("style") or "neutral"),
            float(value.get("intensity", 1.0)),
            act=str(item.get("act") or value.get("act") or "") or None,
            pitch_st=float(value.get("pitch_st", 0.0)),
            gain_db=float(value.get("gain_db", 0.0)),
            rate=value.get("rate"), pause_ms=value.get("pause_ms"),
            contour=tuple(tuple(x) for x in value["contour"])
                if value.get("contour") else None,
            focus_offsets=tuple(tuple(x) for x in value.get("focus_offsets") or ()),
            intensity_curve=tuple(tuple(x) for x in value["intensity_curve"])
                if value.get("intensity_curve") else None))
    if len(text) != cursor - 1:
        raise ValueError("Offsets do plano demonstrativo não puderam ser reconstruídos.")
    return text, directives


def wav_info(path: Path) -> dict:
    with wave.open(str(path), "rb") as audio:
        return {"duration_seconds": audio.getnframes() / audio.getframerate(),
                "frames": audio.getnframes(), "sample_rate": audio.getframerate(),
                "channels": audio.getnchannels(), "sample_width_bytes": audio.getsampwidth()}


def inspect_local_assets(asset_dir: Path | None) -> dict:
    result = {}
    root = asset_dir.expanduser().resolve() if asset_dir else None
    for token in BLOBS:
        asset = root / f"dir_{token}.bin" if root else None
        if not asset or not asset.is_file():
            result[token] = {"available": False, "reason": "asset_not_present_locally"}
            continue
        try:
            result[token] = inspect(asset.read_bytes(), token)
            result[token]["available"] = True
        except (OSError, ValueError) as exc:
            result[token] = {"available": False, "reason": str(exc)}
    return result


def copy_unique(source: str | Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"O destino já existe; não será sobrescrito: {destination}")
    shutil.copy2(source, destination)
    return destination


def assemble_raw(paths: list[Path], destination: Path) -> dict:
    if not paths:
        raise ValueError("A versão A não produziu segmentos.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"O destino já existe: {destination}")
    with wave.open(str(paths[0]), "rb") as first:
        params = first.getparams()
    with wave.open(str(destination), "wb") as output:
        output.setparams(params)
        for path in paths:
            with wave.open(str(path), "rb") as part:
                if (part.getnchannels(), part.getsampwidth(), part.getframerate(),
                        part.getcomptype()) != (params.nchannels, params.sampwidth,
                                                params.framerate, params.comptype):
                    raise wave.Error("Os segmentos não têm o mesmo formato PCM.")
                while True:
                    block = part.readframes(65536)
                    if not block:
                        break
                    output.writeframesraw(block)
    return wav_info(destination)


def verify_parakeet(path: Path, expected: str, threads: int) -> dict:
    try:
        from berofel.services.voice_intelligence.quality_inspector import (
            inspect_generated_wav_with_parakeet,
        )
        result = inspect_generated_wav_with_parakeet(path, expected,
            threads=max(1, min(8, threads)))
        return {"status": result.get("status", "completed"),
                "cache_hit": bool(result.get("cache_hit")),
                "wer": result.get("word_error_rate"),
                "cer": result.get("character_error_rate"),
                "segment_quality": result.get("segment_quality")}
    except Exception as exc:
        return {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voice", required=True, help="Áudio de referência autorizado local")
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--engine", choices=("qwen3-tts-purec-int8",
        "qwen3-tts-purec-mixed"), default="qwen3-tts-purec-int8")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument("--assets", type=Path,
        help="Pasta local privada com os vetores revisados; sem download")
    parser.add_argument("--verify-parakeet", action="store_true")
    args = parser.parse_args()
    voice = Path(args.voice).expanduser().resolve()
    if not voice.is_file():
        raise FileNotFoundError("A gravação de voz autorizada não existe.")
    if not args.plan.is_file():
        raise FileNotFoundError("O plano demo não existe.")
    args.out = args.out.expanduser().resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    text, directives = read_plan(args.plan)
    source_plan = plan_script(text, mode="manual", directives=directives)
    seed = int(args.seed)
    if not 0 <= seed <= 2147483647:
        raise ValueError("Seed precisa ficar entre 0 e 2147483647.")
    if args.assets:
        os.environ["BEROFEL_QWEN3_PUREC_EMOTION_DIR"] = str(args.assets.expanduser().resolve())
    private_cache = args.out / ".private_profile_cache"
    private_cache.mkdir(parents=True, exist_ok=False)
    os.environ["BEROFEL_QWEN3_PUREC_PROFILE_CACHE"] = str(private_cache)
    os.environ["BEROFEL_QWEN3_PUREC_LOG"] = str(args.out / "purec_private.log")
    from berofel.services.qwen3_purec_tts import _layout, is_ready
    from berofel.services.voice_intelligence.capabilities import supports_request_seed
    executable, _model, _runtime_paths = _layout()
    if not is_ready():
        raise RuntimeError("O Qwen Pure C local não está pronto; nenhuma amostra foi gerada.")
    if not supports_request_seed(executable):
        raise RuntimeError("A build local não tem seed HTTP validada; não será usada uma seed diferente em silêncio.")
    vector_status = inspect_local_assets(args.assets)
    all_vectors = all(value.get("available") for value in vector_status.values())
    report = {"schema_version": 1, "script_version": "BVI 3.1 demo",
        "source_plan_sha256": sha256(args.plan), "voice_reference_sha256": sha256(voice),
        "engine": args.engine, "seed": seed, "threads": args.threads,
        "text": text, "units": source_plan["units"],
        "assets": vector_status, "variants": {},
        "notice": "Resultados acústicos não comprovam emoção nem fidelidade perceptiva; escuta humana pendente."}

    from berofel.services.narration_service import persistent_folder
    project_a = args.out / "A_neutro.bfsproj"
    unit_paths = []
    a_report = {"status": "generated_unrated", "units": [], "operations": []}
    for unit in source_plan["units"]:
        request = NarrationRequest(text=unit["text"], voice=str(voice),
            language="portuguese", consent=True, engine=args.engine,
            project_path=str(project_a),
            thread_count=args.threads if args.engine == "qwen3-tts-purec-mixed" else None,
            interpretation_mode="off", style="neutral", emotion="neutral",
            emotion_intensity=0, adaptive_mastering=False, auto_correct_errors=False,
            seed=(int.from_bytes(hashlib.sha256(
                f"{seed}:{unit['start']}:{unit['end']}:{unit['index']}".encode()).digest()[:4],
                "little") & 0x7fffffff))
        started = time.perf_counter()
        generated = generate_narration(request, _defer_mastering=True)
        wall = time.perf_counter() - started
        copied = copy_unique(generated["path"], args.out / "A_neutro" /
                             f"unit_{unit['index'] + 1:03d}.wav")
        unit_paths.append(Path(generated["path"]))
        a_report["units"].append({"index": unit["index"], "duration": wav_info(copied),
            "wall_seconds": wall,
            "generation_seconds": generated.get("generation_seconds"),
            "model_load_seconds": generated.get("model_load_seconds"),
            "wav_sha256": sha256(copied), "wav": str(copied.relative_to(args.out))})
    a_report["duration"] = assemble_raw(unit_paths, args.out / "A_neutro" / "narration.wav")
    a_report["wall_seconds"] = sum(float(item["wall_seconds"]) for item in a_report["units"])
    a_report["generation_seconds"] = sum(float(item.get("generation_seconds") or 0)
                                          for item in a_report["units"])
    a_report["model_load_seconds"] = sum(float(item.get("model_load_seconds") or 0)
                                         for item in a_report["units"])
    a_report["wav_sha256"] = sha256(args.out / "A_neutro" / "narration.wav")
    if args.verify_parakeet:
        a_report["parakeet"] = verify_parakeet(args.out / "A_neutro" / "narration.wav",
                                                text, args.threads)
    report["variants"]["A"] = a_report

    if all_vectors:
        from berofel.services.voice_intelligence.bvi31.service import generate_bvi31_narration
        b_request = NarrationRequest(text=text, voice=str(voice), language="portuguese",
            consent=True, engine=args.engine,
            project_path=str(args.out / "B_neural.bfsproj"),
            thread_count=args.threads if args.engine == "qwen3-tts-purec-mixed" else None,
            interpretation_mode="manual", style="neutral", emotion="neutral",
            emotion_intensity=100, fidelity_priority=100, seed=seed,
            adaptive_mastering=False, auto_correct_errors=False,
            bvi31_enabled=True, acting_directives=tuple(directives))
        started = time.perf_counter()
        b_result = generate_bvi31_narration(b_request, apply_acoustic=False)
        b_path = copy_unique(b_result["path"], args.out / "B_neural" / "narration.wav")
        b_units = []
        modes = []
        for item in b_result["bvi31_unit_audio"]:
            unit = int(item["index"]) + 1
            copied = copy_unique(item["raw_path"], args.out / "B_neural" /
                                 f"unit_{unit:03d}.wav")
            b_units.append({"unit": unit, "wav": str(copied.relative_to(args.out)),
                            "sha256": sha256(copied), "metrics": wav_info(copied)})
        modes = [item.get("conditioning", {}).get("effective_mode")
                 for item in b_result["bvi31_interpretation"]["units"]]
        b_report = {"status": "generated_unrated" if all(
            mode != "neutral_fallback" for mode in modes) else "neural_effect_unconfirmed",
            "wall_seconds": time.perf_counter() - started,
            "generation_seconds": b_result.get("generation_seconds"),
            "model_load_seconds": b_result.get("bvi31_timing", {}).get("model_load_seconds"),
            "duration": wav_info(b_path), "wav_sha256": sha256(b_path),
            "conditioning_modes": modes, "units": b_units,
            "operations": "neural profile only; no acoustic DSP or inserted pauses",
            "wav": str(b_path.relative_to(args.out))}
        if args.verify_parakeet:
            b_report["parakeet"] = verify_parakeet(b_path, text, args.threads)
        report["variants"]["B"] = b_report
    else:
        report["variants"]["B"] = {"status": "blocked_missing_local_emotion_assets",
            "reason": "Um ou mais vetores oficiais revisados não estão na pasta local. Nenhuma direção fictícia foi usada.",
            "required_files": [f"dir_{token}.bin" for token in BLOBS]}

    from berofel.services.voice_intelligence.bvi31.service import generate_bvi31_narration
    c_request = NarrationRequest(text=text, voice=str(voice), language="portuguese",
        consent=True, engine=args.engine,
        project_path=str(args.out / "C_atuacao_acustica.bfsproj"),
        thread_count=args.threads if args.engine == "qwen3-tts-purec-mixed" else None,
        interpretation_mode="manual", style="neutral", emotion="neutral",
        emotion_intensity=100, fidelity_priority=100, seed=seed,
        adaptive_mastering=False, auto_correct_errors=False,
        bvi31_enabled=True, acting_directives=tuple(directives))
    started = time.perf_counter()
    c_result = generate_bvi31_narration(c_request, apply_acoustic=True)
    c_path = copy_unique(c_result["path"], args.out / "C_atuacao_acustica" / "narration.wav")
    c_units = []
    for item in c_result["bvi31_unit_audio"]:
        unit = int(item["index"]) + 1
        copied = copy_unique(item["final_path"], args.out / "C_atuacao_acustica" /
                             f"unit_{unit:03d}.wav")
        c_units.append({"unit": unit, "wav": str(copied.relative_to(args.out)),
                        "sha256": sha256(copied), "metrics": wav_info(copied)})
    c_report = {"status": "generated_unrated", "wall_seconds": time.perf_counter() - started,
        "generation_seconds": c_result.get("generation_seconds"),
        "acting_render_seconds": c_result.get("bvi31_timing", {}).get("acting_render_seconds"),
        "model_load_seconds": c_result.get("bvi31_timing", {}).get("model_load_seconds"),
        "duration": wav_info(c_path), "wav_sha256": sha256(c_path),
        "conditioning_modes": [item.get("conditioning", {}).get("effective_mode")
            for item in c_result["bvi31_interpretation"]["units"]],
        "units": c_units, "operations": [item.get("operations")
            for item in c_result["bvi31_interpretation"]["units"]],
        "acoustic_reports": [item.get("processing")
            for item in c_result["bvi31_interpretation"]["units"]],
        "wav": str(c_path.relative_to(args.out)),
        "quality": "pitch/gain reports are acoustic proxies; no emotion or identity approval"}
    if args.verify_parakeet:
        c_report["parakeet"] = verify_parakeet(c_path, text, args.threads)
    report["variants"]["C"] = c_report
    report_path = args.out / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2,
                                      allow_nan=False), encoding="utf-8")
    print(report_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
