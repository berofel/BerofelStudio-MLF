"""Isolated Qwen3-TTS Base worker with a warm model and safe voice prompts."""
from __future__ import annotations

import hashlib
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import sys
import time

import numpy as np
from scipy.io import wavfile

from .audio_reference import prepare_audio_prompt
from .qwen3_audio_compat import install_librosa_compat
from .narration_service import qwen_output_token_budget
from .qwen_hybrid_icl import (MODE as HYBRID_ICL_MODE, SCHEMA_VERSION as HYBRID_ICL_SCHEMA,
    compose_hybrid_prompt, hybrid_prompt_key, sha256_file)
from .voice_intelligence.sampling import get_sampling_profile, NATURAL

PROMPT_SCHEMA=5  # Preserve the current standard prompt-cache schema.
_MAX_PROMPTS=64


def _load_model(model_path: str | Path, progress=None):
    model_path=Path(model_path)
    if not (model_path/'config.json').is_file():
        raise FileNotFoundError(f'Modelo Qwen3 local incompleto: {model_path}')
    if progress: progress('Importando PyTorch para CPU…')
    import torch
    if progress: progress('Importando Qwen3-TTS…')
    install_librosa_compat()
    from qwen_tts import Qwen3TTSModel
    cpu_total=os.cpu_count() or 4
    configured=os.environ.get('BEROFEL_QWEN3_CPU_THREADS','')
    try:threads=int(configured) if configured else max(1,min(4,cpu_total-2))
    except ValueError:threads=max(1,min(4,cpu_total-2))
    torch.set_num_threads(max(1,min(cpu_total,threads)))
    # CPU tests on the target Ryzen 7 5700G measured a small regression and
    # higher RSS with 8 intra-op threads; a single inter-op worker avoids
    # oversubscribing the 8 physical cores while keeping inference parallel.
    try:torch.set_num_interop_threads(1)
    except RuntimeError:pass  # Torch may already have started an inter-op pool.
    if progress: progress('Lendo os pesos locais do Qwen3-TTS 0.6B…')
    model=Qwen3TTSModel.from_pretrained(str(model_path),device_map='cpu',
        dtype=torch.float32,attn_implementation='eager',local_files_only=True)
    if progress: progress('Pesos carregados; preparando a sessão de narração…')
    return model


def _reference_identity(request: dict) -> str:
    digest=hashlib.sha256()
    with Path(request['reference']).open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            digest.update(chunk)
    return digest.hexdigest()


def _prompt_key(request: dict) -> str:
    if request.get('hybrid_icl_enabled'):
        return hybrid_prompt_key(
            model_fingerprint=request.get('model_fingerprint',''),
            runtime_revision=str(request.get('runtime_revision','unknown')),
            identity_sha256=_reference_identity(request),
            guide_sha256=sha256_file(request['guide_reference']),
            guide_text=request.get('guide_text',''),
            identity_window=(float(request.get('reference_window_start') or 0.0),
                             float(request.get('reference_window_duration') or 0.0)),
            guide_window=(float(request['guide_window_start']),
                          float(request['guide_window_duration'])))
    identity={
        'schema':PROMPT_SCHEMA,
        'model':str(request.get('model_fingerprint','')),
        'reference_sha256':_reference_identity(request),
        'reference_window_start':request.get('reference_window_start'),
        'reference_window_duration':request.get('reference_window_duration'),
        'reference_text_sha256':hashlib.sha256(
            str(request.get('reference_text','')).strip().encode('utf-8')).hexdigest(),
        'x_vector_only_mode':not bool(str(request.get('reference_text','')).strip()),
    }
    return hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':'))
                          .encode('utf-8')).hexdigest()


def _cache_path(request: dict) -> Path | None:
    value=request.get('prompt_cache_path')
    return Path(value) if value else None


def _load_cached_prompt(model,request: dict,key: str):
    path=_cache_path(request)
    if path is None or not path.is_file() or path.is_symlink():return None
    try:
        from qwen_tts import VoiceClonePromptItem
        with np.load(path,allow_pickle=False) as archive:
            metadata=json.loads(str(archive['metadata'].item()))
            if (metadata.get('schema')!=PROMPT_SCHEMA or metadata.get('key')!=key or
                    metadata.get('model')!=str(request.get('model_fingerprint',''))):
                return None
            ref_code=np.asarray(archive['ref_code'])
            speaker=np.asarray(archive['speaker_embedding'])
            if not speaker.size or not np.isfinite(speaker).all():return None
            import torch
            code=None if ref_code.size==0 else torch.from_numpy(ref_code.copy())
            embedding=torch.from_numpy(speaker.copy())
            return [VoiceClonePromptItem(
                ref_code=code,ref_spk_embedding=embedding,
                x_vector_only_mode=bool(metadata['x_vector_only_mode']),
                icl_mode=bool(metadata['icl_mode']),
                ref_text=str(metadata.get('ref_text') or
                             request.get('reference_text','')).strip() or None)]
    except (OSError,ValueError,KeyError,TypeError,ImportError):
        return None


def _save_cached_prompt(items,request: dict,key: str):
    path=_cache_path(request)
    if path is None or not items:return
    try:
        import torch
        item=items[0]
        ref_code=(np.empty((0,),dtype=np.int64) if item.ref_code is None else
                  item.ref_code.detach().cpu().numpy())
        speaker=item.ref_spk_embedding.detach().cpu().numpy()
        metadata=json.dumps({'schema':PROMPT_SCHEMA,'key':key,
            'model':str(request.get('model_fingerprint','')),
            'x_vector_only_mode':bool(item.x_vector_only_mode),
            'icl_mode':bool(item.icl_mode),
            'ref_text':str(getattr(item,'ref_text',None) or '')},separators=(',',':'))
        path.parent.mkdir(parents=True,exist_ok=True)
        pending=path.with_name(path.name+'.part')
        with pending.open('wb') as stream:
            np.savez_compressed(stream,metadata=np.asarray(metadata),
                ref_code=ref_code,speaker_embedding=speaker)
            stream.flush();os.fsync(stream.fileno())
        os.replace(pending,path)
    except (OSError,ValueError,AttributeError,TypeError):
        try:path.with_name(path.name+'.part').unlink(missing_ok=True)
        except OSError:pass


def _voice_prompt(model,request: dict,memory_cache: dict):
    started=time.perf_counter()
    if request.get('hybrid_icl_enabled'):
        return _hybrid_voice_prompt(model, request, memory_cache, started)
    reference_text=str(request.get('reference_text','')).strip()
    if reference_text:
        from .audio_reference import validate_reference_transcript
        validate_reference_transcript(reference_text,
            float(request.get('reference_window_duration',30.0)))
    key=_prompt_key(request)
    prompt=memory_cache.get(key)
    if prompt is not None:return prompt,True,time.perf_counter()-started
    prompt=_load_cached_prompt(model,request,key)
    if prompt is not None:
        memory_cache[key]=prompt
        return prompt,True,time.perf_counter()-started
    output=Path(request['output'])
    reference_path=output.with_name('qwen_reference_local.wav')
    reference,prepared=prepare_audio_prompt(request['reference'],reference_path,
        start_seconds=request.get('reference_window_start'),
        duration_seconds=request.get('reference_window_duration'),
        trim_outer_silence=True)
    try:
        prompt=model.create_voice_clone_prompt(ref_audio=reference,
            ref_text=reference_text or None,
            x_vector_only_mode=not bool(reference_text))
    finally:
        if prepared is not None:prepared.unlink(missing_ok=True)
        reference_path.unlink(missing_ok=True)
    memory_cache[key]=prompt
    _save_cached_prompt(prompt,request,key)
    while len(memory_cache)>_MAX_PROMPTS:
        memory_cache.pop(next(iter(memory_cache)))
    return prompt,False,time.perf_counter()-started


def _hybrid_voice_prompt(model, request: dict, memory_cache: dict, started: float):
    """Compose identity x-vector and guide ICL codes using the installed API.

    This cross-recording composition is experimental and is not guaranteed by
    upstream Qwen. It fails closed if the installed prompt contract differs.
    """
    from dataclasses import fields, is_dataclass
    import inspect
    from importlib.metadata import PackageNotFoundError, version
    from qwen_tts import VoiceClonePromptItem
    try:
        installed_revision=version('qwen-tts')
    except PackageNotFoundError as exc:
        raise RuntimeError('Não foi possível identificar a versão instalada de qwen-tts para o ICL híbrido.') from exc
    requested_revision=str(request.get('runtime_revision',''))
    if requested_revision and requested_revision!=installed_revision:
        raise RuntimeError('A versão instalada de qwen-tts mudou desde a preparação do pedido; recarregue o editor e tente novamente.')
    required={'ref_code','ref_spk_embedding','x_vector_only_mode','icl_mode','ref_text'}
    if (not is_dataclass(VoiceClonePromptItem) or
            not required.issubset({field.name for field in fields(VoiceClonePromptItem)}) or
            'voice_clone_prompt' not in inspect.signature(model.generate_voice_clone).parameters):
        raise RuntimeError('A versão local de qwen_tts não oferece o contrato seguro necessário ao ICL híbrido.')
    from .audio_reference import validate_reference_transcript
    guide_text=str(request.get('guide_text','')).strip()
    guide_duration=float(request.get('guide_window_duration') or 0.0)
    validate_reference_transcript(guide_text,guide_duration)
    key=_prompt_key(request)
    prompt=memory_cache.get(key)
    if prompt is not None:return prompt,True,time.perf_counter()-started
    prompt=_load_cached_prompt(model,request,key)
    if prompt is not None:
        memory_cache[key]=prompt
        return prompt,True,time.perf_counter()-started

    identity_file=Path(request['output']).with_name('qwen_identity_prompt.wav')
    guide_file=Path(request['output']).with_name('qwen_guide_prompt.wav')
    prepared=[]
    try:
        identity_audio,identity_prepared=prepare_audio_prompt(
            request['reference'],identity_file,
            start_seconds=request.get('reference_window_start'),
            duration_seconds=request.get('reference_window_duration'),
            trim_outer_silence=True)
        if identity_prepared is not None:prepared.append(identity_prepared)
        identity_prompt=model.create_voice_clone_prompt(ref_audio=identity_audio,
            ref_text=None,x_vector_only_mode=True)

        guide_audio,guide_prepared=prepare_audio_prompt(
            request['guide_reference'],guide_file,
            start_seconds=request.get('guide_window_start'),
            duration_seconds=guide_duration,trim_outer_silence=True)
        if guide_prepared is not None:prepared.append(guide_prepared)
        guide_prompt=model.create_voice_clone_prompt(ref_audio=guide_audio,
            ref_text=guide_text,x_vector_only_mode=False)
        prompt=compose_hybrid_prompt(identity_prompt,guide_prompt,
            prompt_item_type=VoiceClonePromptItem,expected_guide_text=guide_text)
    finally:
        for path in prepared:
            try:path.unlink(missing_ok=True)
            except OSError:pass
        identity_file.unlink(missing_ok=True)
        guide_file.unlink(missing_ok=True)
    memory_cache[key]=prompt
    _save_cached_prompt(prompt,request,key)
    while len(memory_cache)>_MAX_PROMPTS:
        memory_cache.pop(next(iter(memory_cache)))
    return prompt,False,time.perf_counter()-started


def _verify_clone_conditioning(prompt,reference_text: str, *, hybrid=False,
                               guide_text='') -> dict:
    """Fail closed unless the selected reference really reached Qwen Base."""
    if not isinstance(prompt,(list,tuple)) or len(prompt)!=1:
        raise RuntimeError('Qwen3 não preparou exatamente um perfil vocal para esta referência.')
    item=prompt[0]
    embedding=getattr(item,'ref_spk_embedding',None)
    if embedding is None:
        raise RuntimeError('Qwen3 não extraiu o vetor vocal da referência; a clonagem foi cancelada.')
    try:
        if hasattr(embedding,'detach'):
            embedding=embedding.detach().cpu().numpy()
        embedding=np.asarray(embedding)
    except Exception as exc:
        raise RuntimeError('Não foi possível validar o vetor vocal extraído da referência.') from exc
    if not embedding.size or not np.isfinite(embedding).all() or not np.any(embedding):
        raise RuntimeError('O vetor vocal da referência está vazio ou inválido; não será usada voz substituta.')
    if hybrid:
        expected=str(guide_text or '').strip()
        codes=getattr(item,'ref_code',None)
        try:
            if codes is not None and hasattr(codes,'detach'):codes=codes.detach().cpu().numpy()
            code_array=np.asarray(codes) if codes is not None else np.empty((0,))
            code_count=int(code_array.size)
        except Exception as exc:
            raise RuntimeError('Não foi possível validar os códigos ICL da guia.') from exc
        if (not expected or str(getattr(item,'ref_text','') or '').strip()!=expected or
                code_count<=0 or bool(getattr(item,'x_vector_only_mode',True)) or
                not np.isfinite(code_array).all() or not np.any(code_array) or
                not bool(getattr(item,'icl_mode',False))):
            raise RuntimeError('O prompt híbrido não preservou os códigos/texto da guia e o x-vector selecionado. Geração cancelada.')
        return {'mode':HYBRID_ICL_MODE,'icl_mode':True,'x_vector_only_mode':False,
                'reference_audio_code_count':code_count,
                'speaker_embedding_dimensions':list(embedding.shape)}
    expected_text=str(reference_text or '').strip()
    if expected_text:
        codes=getattr(item,'ref_code',None)
        try:
            if codes is not None and hasattr(codes,'detach'):
                codes=codes.detach().cpu().numpy()
            code_count=0 if codes is None else int(np.asarray(codes).size)
        except Exception as exc:
            raise RuntimeError('Não foi possível validar os códigos de áudio da referência.') from exc
        actual_text=str(getattr(item,'ref_text','') or '').strip()
        if (bool(getattr(item,'x_vector_only_mode',True)) or
                not bool(getattr(item,'icl_mode',False)) or code_count==0 or
                actual_text!=expected_text):
            raise RuntimeError(
                'O prompt do Qwen não contém áudio, transcrição e vetor vocal '
                'correspondentes. A clonagem foi cancelada sem fallback de voz.')
        return {'mode':'audio+transcript','icl_mode':True,'x_vector_only_mode':False,
                'reference_audio_code_count':code_count,
                'speaker_embedding_dimensions':list(embedding.shape)}
    if not bool(getattr(item,'x_vector_only_mode',False)):
        raise RuntimeError('O perfil sem transcrição não foi preparado no modo x-vector esperado.')
    return {'mode':'speaker-embedding-only','icl_mode':False,'x_vector_only_mode':True,
            'reference_audio_code_count':0,
            'speaker_embedding_dimensions':list(embedding.shape)}


def _synthesize(model,request: dict,memory_cache: dict) -> dict:
    if not request.get('consent'):
        raise PermissionError('Qwen3-TTS requer autorização expressa para a referência.')
    reference=Path(request['reference'])
    if not reference.is_file():
        raise FileNotFoundError(
            'A gravação de referência não está acessível ao worker local. '
            'Verifique o caminho, os caracteres acentuados e se a unidade está montada.')
    if reference.suffix.lower() not in {'.wav','.mp3','.flac','.ogg','.m4a'}:
        raise ValueError('Use referência WAV, MP3, FLAC, OGG ou M4A.')
    text=str(request['text']).strip()
    if not text:raise ValueError('Digite um texto para narrar.')
    prompt,prompt_cache_hit,profile_prepare_seconds=_voice_prompt(model,request,memory_cache)
    hybrid=bool(request.get('hybrid_icl_enabled'))
    conditioning=_verify_clone_conditioning(prompt,str(request.get('reference_text','')),
        hybrid=hybrid,guide_text=str(request.get('guide_text','')))
    # The official API accepts a caller-supplied output budget. The former
    # 2048-token clamp truncated otherwise valid long Portuguese scripts.
    # Long requests are split at sentence/word boundaries by narration_service;
    # this ceiling is therefore a per-request safety guard, not a UI char cap.
    max_tokens=qwen_output_token_budget(text)
    generation_started=time.perf_counter()
    sampling=get_sampling_profile(request.get('sampling_profile','steady'))
    generation_kwargs={'max_new_tokens':max_tokens}
    if sampling.identifier==NATURAL.identifier:
        generation_kwargs.update(temperature=sampling.python_temperature,
            top_k=sampling.top_k,top_p=sampling.top_p,
            repetition_penalty=sampling.repetition_penalty)
    wavs,rate=model.generate_voice_clone(text=text,language=request['language'],
        voice_clone_prompt=prompt,**generation_kwargs)
    generation_seconds=time.perf_counter()-generation_started
    if not wavs or len(wavs[0])==0:
        raise RuntimeError('Qwen3-TTS retornou áudio vazio.')
    audio=np.asarray(wavs[0],dtype=np.float32).reshape(-1)
    if not np.all(np.isfinite(audio)):
        raise RuntimeError('Qwen3-TTS retornou amostras não finitas.')
    pcm=np.clip(audio,-1.,1.)
    output=Path(request['output']);output.parent.mkdir(parents=True,exist_ok=True)
    pending=output.with_suffix('.part.wav')
    wavfile.write(str(pending),int(rate),(pcm*32767).astype(np.int16))
    os.replace(pending,output)
    window_start=request.get('reference_window_start')
    window_duration=request.get('reference_window_duration')
    reference_window=({'start':float(window_start),'duration':float(window_duration)}
        if window_start is not None and window_duration is not None else None)
    result={'duration':len(pcm)/int(rate),'sample_rate':int(rate),
            'bytes':output.stat().st_size,'prompt_cache_hit':prompt_cache_hit,
            'profile_prepare_seconds':profile_prepare_seconds,
            'generation_seconds':generation_seconds,'max_new_tokens':max_tokens,
            'reference_window':reference_window,
            'conditioning_mode':conditioning['mode'],
            'conditioning_verified':True,
            'sampling_profile':sampling.identifier,
            'icl_mode':conditioning['icl_mode'],
            'x_vector_only_mode':conditioning['x_vector_only_mode'],
            'reference_audio_code_count':conditioning['reference_audio_code_count'],
            'speaker_embedding_dimensions':conditioning['speaker_embedding_dimensions'],
            'reference_sha256_prefix':_reference_identity(request)[:12],
            'reference_text_word_count':len(str(request.get('reference_text','')).split())}
    if hybrid:
        result.update({'hybrid_icl_schema':HYBRID_ICL_SCHEMA,
            'hybrid_identity_sha256_prefix':_reference_identity(request)[:12],
            'hybrid_guide_sha256_prefix':sha256_file(request['guide_reference'])[:12],
            'hybrid_guide_text_sha256':hashlib.sha256(
                str(request.get('guide_text','')).strip().encode('utf-8')).hexdigest(),
            'hybrid_guide_window':{'start':float(request['guide_window_start']),
                'duration':float(request['guide_window_duration'])}})
    return result


def run(request_path: str,result_path: str):
    """One-shot compatibility path used by installer probes and tests."""
    request=json.loads(Path(request_path).read_text(encoding='utf-8'))
    model=_load_model(request['model_path'])
    result=_synthesize(model,request,{})
    Path(result_path).write_text(json.dumps(result,ensure_ascii=False),encoding='utf-8')


def serve(model_path: str):
    """JSON-lines protocol; keep the single CPU model and prompt cache warm."""
    protocol=sys.stdout
    model_started=time.perf_counter()
    def report_progress(message):
        protocol.write(json.dumps({'progress':str(message)},ensure_ascii=False)+'\n')
        protocol.flush()
    with redirect_stdout(sys.stderr):
        try:
            model=_load_model(model_path,progress=report_progress)
        except Exception as exc:
            protocol.write(json.dumps({'startup_error':type(exc).__name__,
                'error':str(exc).replace('\r',' ').replace('\n',' ')[:1200]},
                ensure_ascii=False)+'\n')
            protocol.flush()
            raise
    model_load_seconds=time.perf_counter()-model_started
    prompts={}
    protocol.write(json.dumps({'ready':True,'model':'Qwen3-TTS-12Hz-0.6B-Base',
        'model_load_seconds':model_load_seconds})+'\n')
    protocol.flush()
    for line in sys.stdin:
        try:
            request=json.loads(line)
            if request.get('operation')=='shutdown':
                protocol.write('{"ok":true,"shutdown":true}\n');protocol.flush();return
            with redirect_stdout(sys.stderr):
                if request.get('operation')=='prepare':
                    operation_started=time.perf_counter()
                    prompt,hit,profile_prepare_seconds=_voice_prompt(model,request,prompts)
                    response={'ok':True,'prompt_cache_hit':hit,
                              'profile_prepare_seconds':profile_prepare_seconds,
                              'operation_seconds':time.perf_counter()-operation_started,
                              'worker_pid':os.getpid(),'model_load_count':1}
                else:
                    result=_synthesize(model,request,prompts)
                    result.update({'worker_pid':os.getpid(),'model_load_count':1,
                                   'model_load_seconds':model_load_seconds})
                    response={'ok':True,'result':result}
        except Exception as exc:
            response={'ok':False,'error_type':type(exc).__name__,
                      'error':str(exc).replace('\r',' ').replace('\n',' ')[:1200]}
        protocol.write(json.dumps(response,ensure_ascii=False)+'\n');protocol.flush()


if __name__=='__main__':
    try:sys.stdin.reconfigure(encoding='utf-8',errors='strict')
    except (AttributeError,OSError,ValueError):pass
    for stream in (sys.stdout,sys.stderr):
        try:stream.reconfigure(encoding='utf-8',errors='replace')
        except (AttributeError,OSError,ValueError):pass
    try:
        if len(sys.argv)==3 and sys.argv[1]=='--server':
            serve(sys.argv[2])
        elif len(sys.argv)==3:
            run(sys.argv[1],sys.argv[2])
        else:
            raise ValueError('Uso: python -m berofel.services.qwen3_tts_worker --server MODEL_DIR')
    except Exception as exc:
        print(f'Falha Qwen3-TTS local: {type(exc).__name__}: {exc}',file=sys.stderr,flush=True)
        raise SystemExit(1)
