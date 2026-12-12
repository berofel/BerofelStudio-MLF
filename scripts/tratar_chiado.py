"""Diagnóstico e tratamento local de chiado em uma tomada já gerada."""

from __future__ import annotations

import argparse
import json
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from berofel.services.voice_intelligence.hiss import (
    estimate,
    interval_levels,
    reduce_wav,
    tonal_peaks,
)


def measure(path, pause, speech):
    result = {}
    if pause:
        result["pausa"] = interval_levels(path, pause)
        result["linhas_na_pausa"] = tonal_peaks(path, pause)
    if speech:
        result["fala"] = interval_levels(path, speech)
    if pause and speech:
        result["agudos_da_pausa_relativos_a_fala_db"] = [
            round(hf - level, 2) if hf is not None and level is not None else None
            for hf, level in zip(
                result["pausa"]["agudos_dbfs"], result["fala"]["rms_dbfs"], strict=True
            )
        ]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("diagnosticar", "tratar", "residuo"):
        group = commands.add_parser(name)
        group.add_argument("entrada", type=Path)
        if name != "diagnosticar":
            group.add_argument("saida", type=Path, help="Novo WAV PCM16")
            group.add_argument(
                "--modo", choices=("moderado", "forte"), default="moderado"
            )
        group.add_argument(
            "--pausa",
            nargs=2,
            type=float,
            metavar=("INICIO", "FIM"),
            help="Trecho só de fundo desta tomada, em segundos",
        )
        group.add_argument(
            "--fala",
            nargs=2,
            type=float,
            metavar=("INICIO", "FIM"),
            help="Trecho com fala para comparar os níveis",
        )
    compare = commands.add_parser(
        "comparar", help="Compare a mesma pausa e fala entre etapas da mesma tomada."
    )
    compare.add_argument(
        "--etapa",
        action="append",
        required=True,
        nargs=6,
        metavar=("NOME", "WAV", "PAUSA_I", "PAUSA_F", "FALA_I", "FALA_F"),
    )
    args = parser.parse_args(argv)
    try:
        if args.action == "comparar":
            if len(args.etapa) < 2:
                raise ValueError("Informe pelo menos duas etapas da mesma tomada.")
            result = []
            for label, path, a, b, c, d in args.etapa:
                result.append(
                    {
                        "etapa": label,
                        **measure(path, (float(a), float(b)), (float(c), float(d))),
                    }
                )
        elif args.action == "diagnosticar":
            with wave.open(str(args.entrada)) as src:
                result = estimate(src, args.pausa).report()
            result.update(measure(args.entrada, args.pausa, args.fala))
        else:
            before = measure(args.entrada, args.pausa, args.fala)
            residue = args.action == "residuo"
            result = reduce_wav(
                args.entrada, args.saida, args.modo, pause=args.pausa, residue=residue
            )
            if before:
                result["original"] = before
                result["residuo" if residue else "tratado"] = measure(
                    args.saida, args.pausa, args.fala
                )
    except (OSError, ValueError, wave.Error, EOFError) as exc:
        parser.exit(1, f"Áudio: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
