"""Mede a prévia do BCE em um projeto local, sem aplicar ou salvar edições."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from berofel.core.project import Project
from berofel.services.action_scope import ScopeSpec, resolve_scope
from berofel.services.ai_cache import CacheStore
from berofel.services.ai_pipeline import AIOptions, Pipeline, transcript_model_identity
from berofel.services.automatic_cleanup import (
    EditOptions, _ProcessMemorySampler, analyze_automatic_cleanup,
)
from berofel.services.automatic_cleanup_apply import apply_automatic_cleanup_plan
from berofel.services.bce.duration import _subtract
from berofel.services.bce.visual_events import Span, _merge
from berofel.services.context_groups import continuous_context
from berofel.services.director_timeline import protection_for_clips
from berofel.services.sequence_duration import duration_review_units, plan_sequence_duration
from berofel.services.silence_policy import SilenceSettings
from berofel.services.transcript_coverage import has_coverage, words_in_clip


def reference_cuts(original, reference):
    source_clips,_=resolve_scope(original,ScopeSpec(mode='project'))
    reference_clips,_=resolve_scope(reference,ScopeSpec(mode='project'))
    groups=defaultdict(list)
    for clip in source_clips:
        groups[Path(clip.source).resolve()].append(clip)
    kept=[]
    ignored=0
    matched=0
    for clip in reference_clips:
        source=groups.get(Path(clip.source).resolve())
        if not source:
            ignored+=1
            continue
        root=clip.director_source_id or clip.id
        identified=[item for item in source
                    if item.id==clip.id or (item.director_source_id or item.id)==root]
        compatible=[item for item in (identified or source)
                    if item.start<clip.end and clip.start<item.end]
        if not identified and len({item.director_source_id or item.id for item in compatible})>1:
            raise ValueError('A referência reutiliza uma mídia sem identificar a instância original.')
        for item in compatible:
            first=max(item.start,clip.start)
            last=min(item.end,clip.end)
            a=round(1000*(item.timeline_start+(first-item.start)/item.speed))
            b=round(1000*(item.timeline_start+(last-item.start)/item.speed))
            if a<b:
                kept.append(Span(a,b))
                matched+=1
    if not kept:
        raise ValueError('A referência precisa compartilhar pelo menos um trecho de mídia com o projeto.')
    original_ranges=_merge(Span(round(item.timeline_start*1000),round(item.timeline_end*1000))
                           for item in source_clips)
    return tuple(_subtract(original_ranges,_merge(kept))),matched,ignored


def compare_cut_coverage(expected, operations):
    # Time Lapse retains the source and therefore isn't a removal.
    proposed=_merge(Span(item['start_ms'],item['end_ms']) for item in operations
                    if item['source_module']!='speedup')
    extra=tuple(_subtract(proposed,expected))
    missed=tuple(_subtract(expected,proposed))
    def width(spans):
        return sum(part.end_ms-part.start_ms for part in spans)
    correct=width(proposed)-width(extra)
    return dict(overlap_ms=correct,extra_proposed_ms=width(extra),reference_only_ms=width(missed),
                precision_by_time=correct/width(proposed) if proposed else None,
                recall_by_time=correct/width(expected) if expected else None)


def measure(project, target, cache, *, repetitions=1, remove_silence=True,
            fillers=False, timelapse=False, reference=None):
    selected,_=resolve_scope(project,ScopeSpec(mode='project'))
    if not selected:
        raise ValueError('O projeto precisa de áudio ou vídeo na timeline.')
    offline=sum(not Path(clip.source).is_file() for clip in selected)
    if offline:
        raise ValueError(f'{offline} bloco(s) selecionado(s) estão sem acesso à mídia.')
    options=AIOptions(enable_qwen=False)
    model=transcript_model_identity(options)
    known={clip.id:words_in_clip(project,clip) for clip in selected
           if has_coverage(project,clip,model,options.language)}
    neighbours=continuous_context(selected,project.clips,lambda clip:words_in_clip(project,clip)
        if has_coverage(project,clip,model,options.language) else ())
    pins=protection_for_clips(project,selected)
    edit=EditOptions(remove_silences=remove_silence,remove_fillers=fillers,analyze_context=True)
    policy=SilenceSettings(remove_silence=remove_silence,timelapse_enabled=timelapse)
    reference_data=reference_cuts(project,reference) if reference is not None else None

    def analyze(clips,mode,options,*,control=None,stage=None,**kwargs):
        return Pipeline(cache=cache,control=control,stage_callback=stage).analyze(
            clips,mode=mode,options=options,**kwargs)

    runs=[]
    for number in range(1,repetitions+1):
        start=perf_counter()
        draft=analyze_automatic_cleanup(selected,edit,known_words=known,ai_options=options,
            analyze=analyze,context_neighbors=neighbours,director_pins=pins,sequence_duration=True)
        elapsed=perf_counter()-start
        comparisons=[]
        for rank in (6,0):
            start=perf_counter()
            result=plan_sequence_duration(project,selected,deepcopy(draft),target,
                                          silence_settings=policy,lsa_rank=rank)
            duration=result.stats['duration_preview']
            operations=duration['actions']
            gain={}
            for operation in operations:
                module=operation['source_module']
                gain[module]=gain.get(module,0)+operation['saved_ms']
            comparison=dict(lsa_requested=rank,lsa_effective=duration['lsa_rank'],
                seconds=round(perf_counter()-start,4),estimated_ms=duration['estimated_ms'],
                protected_minimum_ms=duration['protected_minimum_ms'],status=duration['status'],
                operations=operations,savings_ms_by_module=gain)
            if reference_data is not None:
                comparison['reference_agreement']=compare_cut_coverage(reference_data[0],operations)
            comparisons.append(comparison)
        metrics={name:value for name,value in draft.metrics.items() if name!='stages'}
        stages=Counter((stage,state) for stage,state in draft.metrics.get('stages',()))
        runs.append(dict(run=number,analysis_seconds=round(elapsed,4),metrics=metrics,
                         visual_sources_checked=draft.stats.get('visual_sources_checked',0),
                         transcript_requested=draft.stats.get('transcription_calls',0),
                         pipeline_blocks=[dict(stage=stage,state=state,count=count)
                                         for (stage,state),count in sorted(stages.items())],
                         individual_reviews=len(duration_review_units(draft)),plans=comparisons))
    report=dict(schema_version=1,original_duration_ms=round(project.duration*1000),
                target_ms=round(target*1000),fps=project.fps,blocks=len(selected),
                cached_project_transcripts=len(known),runs=runs)
    if reference_data is not None:
        intervals,matched,ignored=reference_data
        report['reference']=dict(overlapping_source_ranges=matched,additional_blocks=ignored,
            removed_ranges=[dict(start_ms=span.start_ms,end_ms=span.end_ms) for span in intervals])
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('projeto',type=Path)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--alvo',type=float,help='Duração desejada em segundos.')
    mode.add_argument('--limpeza-direta',action='store_true',
                      help='Compara silêncios e edição completa em cópias descartáveis.')
    parser.add_argument('--relatorio',type=Path,required=True,help='Novo arquivo JSON.')
    parser.add_argument('--repetir',action='store_true',help='Mede nova prévia reaproveitando os caches.')
    parser.add_argument('--sem-silencios',action='store_true')
    parser.add_argument('--vicios',action='store_true')
    parser.add_argument('--time-lapse',action='store_true')
    parser.add_argument('--referencia',type=Path,help='Projeto de referência com as mesmas fontes.')
    parser.add_argument('--in-out',type=float,nargs=2,metavar=('ENTRADA','SAÍDA'),
                        help='Restringe a medição de limpeza direta, em segundos da timeline.')
    args=parser.parse_args(argv)
    if args.alvo is not None and (not math.isfinite(args.alvo) or args.alvo<=0):
        parser.error('Forneça uma duração-alvo positiva e finita.')
    if args.in_out and (not args.limpeza_direta or not all(map(math.isfinite,args.in_out))
                        or not 0<=args.in_out[0]<args.in_out[1]):
        parser.error('In/Out exige limpeza direta e uma saída maior que a entrada.')
    if args.relatorio.exists():
        parser.error('Escolha um caminho novo para o relatório.')
    if not args.relatorio.parent.is_dir():
        parser.error('A pasta de destino do relatório precisa existir.')
    original=sha256(args.projeto.read_bytes()).hexdigest()
    project=Project.load(args.projeto)
    reference_hash=sha256(args.referencia.read_bytes()).hexdigest() if args.referencia else None
    reference=Project.load(args.referencia) if args.referencia else None
    with TemporaryDirectory(prefix='bfs_bce_benchmark_') as directory, _ProcessMemorySampler() as memory:
        if args.limpeza_direta:
            report=measure_direct(project,Path(directory),timelapse=args.time_lapse,
                                  in_out=args.in_out)
            if reference is not None:
                report['reference']={'duration_seconds':reference.duration}
        else:
            report=measure(project,args.alvo,CacheStore(Path(directory)),
                           repetitions=2 if args.repetir else 1,remove_silence=not args.sem_silencios,
                           fillers=args.vicios,timelapse=args.time_lapse,reference=reference)
    report['sampled_process_tree_peak_rss_mib'] = (
        round(memory.peak_mib, 2) if memory.peak_mib is not None else None
    )
    if original!=sha256(args.projeto.read_bytes()).hexdigest():
        raise RuntimeError('O projeto mudou durante a medição. Gere o relatório com uma revisão estável.')
    report['project_sha256']=original
    if reference_hash:
        if reference_hash!=sha256(args.referencia.read_bytes()).hexdigest():
            raise RuntimeError('O projeto de referência mudou durante a medição.')
        report['reference']['project_sha256']=reference_hash
    with args.relatorio.open('x',encoding='utf-8') as stream:
        json.dump(report,stream,ensure_ascii=False,indent=2)
    return 0


def measure_direct(project, root, *, timelapse=False, in_out=None):
    scope=ScopeSpec(mode='interval',in_time=in_out[0],out_time=in_out[1]) if in_out else ScopeSpec(mode='project')
    selected,targets=resolve_scope(project,scope)
    if not selected or any(not Path(clip.source).is_file() for clip in selected):
        raise ValueError('A medição exige clipes com mídias acessíveis no alcance.')
    options=AIOptions(enable_qwen=False)
    model=transcript_model_identity(options)
    known={clip.id:words_in_clip(project,clip) for clip in selected
           if has_coverage(project,clip,model,options.language)}
    pins=protection_for_clips(project,selected)
    neighbors=continuous_context(selected,project.clips,lambda clip:words_in_clip(project,clip)
        if has_coverage(project,clip,model,options.language) else ())
    result={}
    for mode in ('silencios','completa'):
        complete=mode=='completa'
        edit=EditOptions(remove_silences=True,remove_fillers=complete,analyze_context=complete)
        cache_dir=root/mode
        cache_dir.mkdir()
        cache=CacheStore(cache_dir)

        def analyze(clips, mode, options, *, control=None, stage=None, **kwargs):
            return Pipeline(cache=cache,control=control,stage_callback=stage).analyze(
                clips,mode=mode,options=options,**kwargs)

        runs=[]
        for cache_state in ('frio','quente'):
            plan=analyze_automatic_cleanup(selected,edit,known_words=known,ai_options=options,
                analyze=analyze,context_neighbors=neighbors if complete else {},director_pins=pins)
            _,_,metrics=apply_automatic_cleanup_plan(
                project,deepcopy(project),targets,plan,SilenceSettings(True,timelapse))
            analysis={key:value for key,value in plan.metrics.items() if key!='stages'}
            runs.append(dict(cache=cache_state,analysis=analysis,application=metrics))
        result[mode]=runs
    return dict(schema_version=1,mode='limpeza_direta',duration_seconds=project.duration,
                director_protected_blocks=len(pins),persisted_transcripts=len(known),runs=result)


if __name__=='__main__':
    raise SystemExit(main())
