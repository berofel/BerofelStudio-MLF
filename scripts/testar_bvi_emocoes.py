#!/usr/bin/env python3
"""Generate a local, side-by-side BVI 2.1 emotion listening set.

No reference audio or profile data is copied into the repository. Run this
script only for a voice you own or are explicitly authorized to use.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from berofel.services.narration_service import NarrationRequest, generate_narration

TEXT = "Eu não acredito que isso finalmente aconteceu. Depois de tanto tempo, conseguimos terminar."
STYLES = ("neutral", "joy", "euphoria", "sadness", "suspense")
ENGINES = ("qwen3-tts-purec-int8", "qwen3-tts-purec-mixed")
LABELS = {
    "neutral": "neutro", "joy": "alegria", "euphoria": "euforia",
    "sadness": "tristeza", "suspense": "suspense",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voice", required=True, help="Perfil de voz local autorizado")
    parser.add_argument("--output", type=Path, required=True,
                        help="Pasta local para os WAVs e o relatório JSON")
    parser.add_argument("--engine", choices=("both", *ENGINES), default="both")
    parser.add_argument("--intensity", type=int, default=65)
    parser.add_argument("--fidelity", type=int, default=100)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--authorized", action="store_true",
                        help="Confirma que possui autorização para sintetizar com esta voz")
    args = parser.parse_args()
    if not 0 <= args.intensity <= 100 or not 0 <= args.fidelity <= 100:
        parser.error("--intensity e --fidelity precisam ficar entre 0 e 100.")
    voice = Path(args.voice).expanduser().resolve()
    if not args.authorized:
        parser.error("Confirme a autorização da voz adicionando --authorized.")
    if not voice.is_file():
        parser.error("O perfil de voz local não foi encontrado.")
    output = args.output.expanduser().resolve()
    engines = ENGINES if args.engine == "both" else (args.engine,)
    output.mkdir(parents=True, exist_ok=True)
    report = {"schema_version": 1, "text": TEXT, "results": []}
    for engine in engines:
        folder_name = "equilibrado" if engine.endswith("int8") else "turbo"
        target_dir = output / folder_name
        target_dir.mkdir(parents=True, exist_ok=True)
        for style in STYLES:
            started = time.perf_counter()
            request = NarrationRequest(
                text=TEXT, voice=str(voice), language="portuguese", consent=True,
                title=f"BVI_{LABELS[style]}", engine=engine,
                project_path=str(output / "BVI_Evaluation.bfs"), seed=args.seed,
                interpretation_mode="manual", style=style,
                emotion_intensity=args.intensity,
                fidelity_priority=args.fidelity)
            result = generate_narration(request)
            elapsed = time.perf_counter() - started
            duration = float(result.get("duration") or 0.0)
            filename = f"{style}.wav"
            shutil.copy2(result["path"], target_dir / filename)
            conditioning = result.get("emotion_conditioning") or {}
            report["results"].append({
                "engine": engine, "style": style,
                "wav": f"{folder_name}/{filename}",
                "duration_seconds": duration,
                "wall_seconds": elapsed,
                "generation_seconds": result.get("generation_seconds"),
                "rtf_wall": elapsed / duration if duration > 0 else None,
                "conditioning_mode": conditioning.get("mode",
                    result.get("conditioning_mode", "unknown")),
                "requested_intensity": args.intensity,
                "applied_intensity": conditioning.get("applied_intensity"),
                "applied_strength": conditioning.get("applied_strength"),
                "conditioning_cosine": conditioning.get("conditioning_cosine"),
                "prosody": result.get("bvi_prosody"),
                "warnings": [value for value in (
                    result.get("bvi_postprocessing_warning"),
                    conditioning.get("reason")) if value],
            })
            (output / "relatorio.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                encoding="utf-8")
            print(f"{engine} · {style}: {duration:.2f}s de áudio em {elapsed:.2f}s")
    print(f"Relatório: {output / 'relatorio.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
