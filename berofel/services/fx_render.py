"""Compilação de efeitos autorizados para o compositor FFmpeg existente."""
from functools import lru_cache
from math import floor
from pathlib import Path
import re
import subprocess

from berofel.core.fx import active_effects, intensity_expression, phase
from berofel.core.motion import _extended_expression
from .ffmpeg import ffmpeg_path, supports_filter


@lru_cache(maxsize=4)
def _xfade_choices(binary, size, mtime):
    try:
        proc = subprocess.run(
            [binary, '-hide_banner', '-h', 'filter=xfade'],
            capture_output=True, text=True, errors='replace', timeout=15,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    return frozenset(re.findall(r'^\s{4,}([a-z][a-z0-9]+)\s+\d+\s+\.\.', proc.stdout, re.M))


def transition_available(token):
    if token == 'cut':
        return True
    binary = ffmpeg_path()
    stat = Path(binary).stat()
    return supports_filter('tpad') and token in _xfade_choices(binary, stat.st_size, stat.st_mtime_ns)


def unavailable(preset):
    if preset.category == 'transition':
        return () if transition_available(preset.operation) else (f'xfade/{preset.operation}',)
    return tuple(name for name in preset.filters if not supports_filter(name))


def require_filters(preset):
    missing = unavailable(preset)
    if missing:
        raise ValueError(f'{preset.name}: recurso FFmpeg indisponível ({", ".join(missing)}).')


def graph_preroll(project, transitions, include_audio):
    """Keep transition phase and bounded filter history while seeking."""
    window=getattr(project,'_fx_window',None)
    if not window:
        return project, transitions, 0
    from .preview_pipeline import crop_project
    root,start,end,width=window
    from berofel.core.transition_placement import native_transitions
    fps=project.fps
    earliest=start
    if include_audio and any(preset.category=='audio' and preset.operation in (
            'compress','room','echo','radio','bass','treble','mids','highpass','lowpass')
            for clip in project.clips if clip.timeline_start<=1e-6 and clip.include_audio
            for preset,_,params in active_effects(clip) if params['intensity']>0):
        earliest=max(0.,start-.6)
    if transitions:
        for _,_,cut,span in sorted(native_transitions(root).values(),key=lambda item:-item[2]):
            if cut<=earliest<cut+span:
                earliest=max(0.,cut-1/fps)
    if earliest>=start-1e-7:
        return project, transitions, 0
    frames=floor((start-earliest)*fps+1.000001)
    begin=max(0.,start-frames/fps)
    frames=round((start-begin)*fps)
    expanded,_=crop_project(root,begin,end-begin,width)
    expanded.fps=fps
    if getattr(project,'_fx_use_proxies',False):
        from .proxies import find_proxy
        for clip in expanded.clips:
            if clip.kind=='video' and not clip.chroma_enabled:
                clip.source=find_proxy(clip.source) or clip.source
    active=expanded._fx_transitions if transitions else {}
    return expanded,active,frames


def transition_graph(filters, previous, incoming, output, idx, preset, cut, duration, fps):
    require_filters(preset)
    frame=max(1,round(cut*fps))
    frames=max(2,round(duration*fps))
    fmt=f'format=yuv444p,fps={fps},settb=1/{fps}'
    filters.extend((
        f'[{previous}]{fmt},trim=end_frame={frame},setpts=N,'
        f'tpad=stop={frames}:stop_mode=clone[fxbefore{idx}]',
        f'[{incoming}]{fmt},trim=start_frame={frame},setpts=N[fxafter{idx}]',
        f'[fxbefore{idx}][fxafter{idx}]xfade=transition={preset.operation}:'
        f'duration={frames/fps:.8f}:offset={frame/fps:.8f},format=rgba[{output}]',
    ))


def order_transition_pairs(ordered, transitions):
    by_id={clip.id:clip for clip in ordered}
    emitted=set()
    result=[]
    for clip in ordered:
        pending=[]
        current=clip
        while current is not None and current.id not in emitted:
            pending.append(current)
            emitted.add(current.id)
            transition=transitions.get(current.id)
            current=by_id.get(transition[1]) if transition else None
        result.extend(reversed(pending))
    return result


def ease_expression(curve, u):
    if curve == 'linear':
        return u
    if curve == 'in':
        return f'pow({u},2)'
    if curve == 'out':
        return f'(1-pow(1-({u}),2))'
    if curve == 'smooth':
        return f'(pow({u},2)*(3-2*({u})))'
    if curve in ('smoother','back','elastic','bounce'):
        return _extended_expression(curve,u)
    if curve == 'pulse':
        return f'(.5-.5*cos(2*PI*({u})))'
    if curve == 'shake':
        return f'(.72*sin(2*PI*({u}))+.28*sin(6*PI*({u})))'
    return f'sin(2*PI*({u}))'


def motion(clip, effects, field, var, dimension=1):
    result = []
    for preset, record, params in effects:
        intensity = params['intensity']/100
        if preset.category == 'video' and preset.operation == 'geometry':
            prop, amount = preset.values
            values = {'pip': {'scale':-amount,'x':.27,'y':-.26}, 'pan': {'x':amount},
                      'scale': {'scale':amount}, 'rotation': {'rotation':amount}}
            if prop=='scale' and field in ('x','y'):
                amount *= .5-params[f'anchor_{field}']/100
            else:
                amount = values[prop].get(field, 0)
            if amount and intensity:
                result.append(f'{amount*intensity*dimension:.8f}')
            continue
        if preset.category != 'animation' or not intensity:
            continue
        prop, amount, easing = preset.values
        offset=(amount*(.5-params[f'anchor_{field}']/100)
                if prop in ('scale','kenburns') and field in ('x','y') else 0.)
        if prop == 'kenburns':
            amount *= .48 if field == 'x' else -.24 if field == 'y' else 1
            match = field in ('x','y','scale')
        elif prop=='scale' and field in ('x','y'):
            amount=0.
            match=bool(offset)
        else:
            match = field == prop
        if not match:
            continue
        elapsed, total = phase(clip, record)
        t = f'(({var})+({elapsed:.8f}))'
        limit = min(params['duration'], total)
        if preset.operation == 'out':
            progress = f'clip(({t}-{total-limit:.8f})/{limit:.8f},0,1)'
        elif preset.operation.startswith('full'):
            progress = f'clip({t}/{total:.8f},0,1)'
        elif record.get('trigger')=='autofx':
            progress = f'clip({t}/{total:.8f},0,1)'
        else:
            progress = (f'({t}/{limit:.8f})' if preset.operation == 'loop'
                        else f'clip({t}/{limit:.8f},0,1)')
        curve = ease_expression(easing, progress)
        if record.get('trigger')=='autofx':
            envelope=f'pow(sin(PI*({progress})),2)'
            curve=(f'({envelope})*({ease_expression(easing,f"3*({progress})")})'
                   if preset.operation=='loop' else envelope)
            maximum={'x':.045,'y':.045,'rotation':8.}.get(field,1.)
            amount=max(-maximum,min(maximum,amount+offset))
            offset=0.
        elif preset.operation in ('in','full-reverse'):
            curve = f'(1-({curve}))'
        result.append(f'({(amount+offset)*intensity*dimension:.8f}*({curve}))')
    return '+'.join(result)


def _grade(clip, preset, record, intensity, body, filters, prefix):
    b, c, s, gamma, r, g, blue = preset.values
    # colorbalance has no per-frame expression for the gains. On animated
    # grades blend the entire graded image against the original in linear steps.
    color = (f'colorbalance=rs={r*.48*intensity:.6f}:gs={g*.48*intensity:.6f}:'
             f'bs={blue*.48*intensity:.6f}:rh={r*intensity:.6f}:'
             f'gh={g*intensity:.6f}:bh={blue*intensity:.6f}:pl=1,'
             f'eq=brightness={b*intensity:.6f}:contrast={1+(c-1)*intensity:.6f}:'
             f'saturation={1+(s-1)*intensity:.6f}:gamma={1+(gamma-1)*intensity:.6f}')
    if not record.get('intensity_keyframes'):
        return body+color+','
    elapsed,_ = phase(clip, record)
    weight=intensity_expression(preset, record, f'(T+({elapsed:.8f}))')
    filters.extend((
        f'{body}format=gbrp,split=2[{prefix}clean][{prefix}input]',
        f'[{prefix}input]{color},format=gbrp[{prefix}grade]',
        f"[{prefix}clean][{prefix}grade]blend=all_expr='A+(B-A)*({weight})'[{prefix}color]",
    ))
    return f'[{prefix}color]'


def _visual_filter(op, values, scale, i):
    match op:
        case 'gblur': return f'gblur=sigma={values[0]*i*scale:.5f}'
        case 'boxblur': return f"boxblur=luma_radius='min(min(w,h)/8,{max(1,round(values[0]*i*scale))})':luma_power=2"
        case 'unsharp': return f'unsharp=luma_msize_x=5:luma_msize_y=5:luma_amount={values[0]*i:.5f}'
        case 'vignette':
            return f'vignette=angle={abs(values[0])*i:.6f}:mode={"backward" if values[0]<0 else "forward"}'
        case 'noise': return f'noise=all_seed=5317:all_strength={round(values[0]*i)}:all_flags=u'
        case 'rgbashift':
            red, blue, *vertical = values
            rv = round((vertical[0] if vertical else 0)*i*scale)
            return f'rgbashift=rh={round(red*i*scale)}:bh={round(blue*i*scale)}:rv={rv}:bv={-rv}:edge=smear'
        case 'negate':
            expr = f'val*(1-{i})+(maxval-val)*{i}'
            return f"lutrgb=r='{expr}':g='{expr}':b='{expr}'"
        case 'posterize' | 'solarize':
            target = 'floor(val/48)*48' if op == 'posterize' else 'if(lt(val,128),val,255-val)'
            expr = f'val+(({target})-val)*{i:.6f}'
            return f"lutrgb=r='{expr}':g='{expr}':b='{expr}'"
        case 'scanlines' | 'glitch':
            factor = f'(1-{i*.24:.6f}*eq(mod(Y,4),1))'
            prefix = f'rgbashift=rh={max(1,round(i*5*scale))}:bh={-max(1,round(i*5*scale))}:edge=smear,' if op=='glitch' else ''
            return prefix+(
                f"geq=r='r(X,Y)*{factor}':g='g(X,Y)*{factor}':b='b(X,Y)*{factor}'")
        case 'pixelize':
            return f'pixelize=w={max(2,round(values[0]*i*scale))}:h={max(2,round(values[0]*i*scale))}'
        case 'border': return f"drawbox=t='max(1,ih*{values[1]*i:.6f})':color={values[0]}"
        case 'letterbox':
            bar = .114*i
            return f'drawbox=h=ih*{bar:.6f}:t=fill:color=black,drawbox=y=ih*{1-bar:.6f}:h=ih*{bar:.6f}:t=fill:color=black'
        case 'lenscorrection': return f'lenscorrection=k1={values[0]*i:.6f}:k2={values[0]*i*.35:.6f}'
        case 'vhs': return (f'rgbashift=rh={round(i*3*scale)}:bh={-round(i*2*scale)}:edge=smear,'
                            f'noise=all_seed=4389:all_strength={round(7*i)}:all_flags=u,gblur=sigma={.45*i:.6f}')
        case 'edge':
            v = round(i*2,5)
            matrix = f'0 {-v} 0 {-v} {1+4*v} {-v} 0 {-v} 0'
            return 'convolution='+':'.join(f"{k}m='{matrix}'" for k in range(3))
    raise ValueError(f'Operação visual desconhecida: {op}')


def _alpha_mask(which, intensity):
    if which == 'circle':
        d = 'hypot((X-W/2)/min(W,H),(Y-H/2)/min(W,H))'
        factor = f'lt({d},.46)'
    elif which == 'rect':
        factor = 'lt(max(abs(X/W-.5),abs(Y/H-.5)),.39)'
    elif which == 'soft':
        d = 'hypot(X/W-.5,Y/H-.5)'
        factor = f'clip((.49-({d}))/.13,0,1)'
    else:
        factor = 'clip(((.2126*r(X,Y)+.7152*g(X,Y)+.0722*b(X,Y))/255-.12)/.44,0,1)'
    return f'1+(({factor})-1)*{intensity:.8f}'


def _set_alpha(body, factor):
    return (f"{body}format=gbrap,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':"
            f"a='alpha(X,Y)*clip({factor},0,1)',")


def video_chain(clip, entries, chain, filters, idx, preview_scale, tempdir, gpu_filters, canvas):
    """Preserve source alpha when a color filter only handles RGB/YUV."""
    gpu_run=[]
    alpha_group=''
    if preview_scale<1 and any(preset.category in ('video','color')
                              and (params['intensity'] or record.get('intensity_keyframes'))
                              for preset,record,params in entries):
        width,height=canvas
        chain+=(f"scale=w='min(iw,{width})':h='min(ih,{height})':"
                'force_original_aspect_ratio=decrease:flags=bilinear,')
    for slot, (preset, record, params) in enumerate(entries):
        i = params['intensity']/100
        op = preset.operation
        if preset.category == 'audio' or not (i or record.get('intensity_keyframes')):
            continue
        require_filters(preset)
        if preset.category == 'animation' or op == 'geometry':
            continue
        alpha_changing=op in ('hflip','vflip','opacity','mask','lenscorrection')
        if alpha_changing and alpha_group:
            chain=_restore_alpha(chain,alpha_group,filters)
            alpha_group=''
        if op in gpu_filters:
            gpu_run.append(op+'_vulkan')
            continue
        if gpu_run:
            chain=_gpu_chain(chain,gpu_run)
            gpu_run.clear()
        if op in ('hflip','vflip'):
            chain+=op+','
            continue
        if op == 'mask':
            chain=_set_alpha(chain, _alpha_mask(preset.values[0], i))
            continue
        if op == 'opacity':
            chain+=f'format=rgba,colorchannelmixer=aa={1-i*(1-preset.values[0]):.6f},'
            continue
        prefix=f'fx{idx}_{slot}'
        if op == 'lenscorrection':
            correction = _visual_filter(op, preset.values, preview_scale, i)
            chain+=f'format=gbrap,{correction}:fc=black@0,'
            continue
        if not alpha_group:
            alpha_group=prefix
            filters.extend((f'{chain}format=rgba,split=2[{prefix}pixels][{prefix}matte]',
                            f'[{prefix}matte]alphaextract[{prefix}alpha]'))
            chain=f'[{prefix}pixels]'
        body=chain
        if op=='lut':
            from .fx_lut import parse_cube
            data=parse_cube(record.get('lut_path',''))
            file=Path(tempdir).resolve()/f'{prefix}.cube'
            file.parent.mkdir(parents=True,exist_ok=True)
            file.write_text(data,encoding='ascii')
            escaped=file.as_posix().replace(':',r'\:').replace("'",r"'\''")
            elapsed,_=phase(clip,record)
            strength=intensity_expression(preset,record,f'(T+({elapsed:.8f}))')
            filters.extend((
                f'{body}format=gbrp,split=2[{prefix}clean][{prefix}input]',
                f"[{prefix}input]lut3d=file='{escaped}':interp=tetrahedral,format=gbrp[{prefix}grade]",
                f"[{prefix}clean][{prefix}grade]blend=all_expr='A+(B-A)*({strength})'[{prefix}color]",
            ))
            body=f'[{prefix}color]'
        elif preset.category == 'color':
            body=_grade(clip, preset, record, 1 if record.get('intensity_keyframes') else i,
                        body, filters, prefix)
        elif op in ('glow','bloom'):
            highlights = ("lutrgb=r='max(0,val-115)*1.8':g='max(0,val-115)*1.8':"
                          "b='max(0,val-115)*1.8',") if op == 'bloom' else ''
            filters.extend((
                f'{body}format=gbrp,split=2[{prefix}dry][{prefix}light]',
                f'[{prefix}light]{highlights}gblur=sigma={6*preview_scale:.6f}[{prefix}blur]',
                f'[{prefix}dry][{prefix}blur]blend=all_mode=screen:all_opacity={i*.42:.6f}[{prefix}mix]',
            ))
            body=f'[{prefix}mix]'
        else:
            body+=_visual_filter(op,preset.values,preview_scale,i)+','
        chain=body
    if alpha_group:
        chain=_restore_alpha(chain,alpha_group,filters)
    if gpu_run:
        chain=_gpu_chain(chain,gpu_run)
    opacity = motion(clip, entries, 'opacity', 'T')
    return _set_alpha(chain, f'1+({opacity})') if opacity else chain


def _gpu_chain(chain,operations):
    return chain+'format=rgba,hwupload,'+','.join(operations)+',hwdownload,format=rgba,'


def _restore_alpha(chain,prefix,filters):
    filters.append(f'{chain}format=rgb24[{prefix}rgb]')
    filters.append(f'[{prefix}rgb][{prefix}alpha]alphamerge[{prefix}out]')
    return f'[{prefix}out]'


def audio_chain(clip, entries):
    result = []
    for preset, record, params in entries:
        i=params['intensity']/100
        if preset.category!='audio' or not i:
            continue
        require_filters(preset)
        op=preset.operation
        v=preset.values
        match op:
            case 'fadein' | 'fadeout' | 'crossin' | 'crossout':
                elapsed,total=phase(clip,record)
                span=min(params['duration'],total)
                incoming=op in ('fadein','crossin')
                start=0. if incoming else total-span
                curve='qsin' if op.startswith('cross') else 'tri'
                result.extend((
                    f'asetpts=PTS+({elapsed:.8f})/TB',
                    f"afade=t={'in' if incoming else 'out'}:st={start:.8f}:d={span:.8f}:curve={curve}:silence={1-i:.8f}",
                    'asetpts=PTS-STARTPTS',
                ))
            case 'echo':
                result.append(f'aecho=0.8:0.9:{v[0]}:{v[1]*i:.8f}')
            case 'room':
                result.append(f'aecho=0.8:0.9:31|57|89|113:{.2*i:.7f}|{.16*i:.7f}|{.12*i:.7f}|{.08*i:.7f}')
            case 'compress':
                result.append(f'acompressor=threshold={v[0]}:ratio={1+(v[1]-1)*i:.7f}:attack=12:release=150')
            case 'limit':
                result.append(f'alimiter=limit={1-.15*i:.8f}:level=disabled:latency=1')
            case 'bass' | 'treble':
                result.append(f'{op}=g={v[0]*i:.8f}')
            case 'mids':
                result.append(f'equalizer=f=1050:t=q:w=1.1:g={v[0]*i:.8f}')
            case 'highpass' | 'lowpass' | 'telephone' | 'radio':
                freq=params['frequency']
                # At zero the entire effect bypasses. Moving toward zero
                # also relaxes each cutoff toward the audible-band edge.
                high=20+(freq-20)*i
                low=18000-(18000-freq)*i
                if op=='lowpass':
                    result.append(f'lowpass=f={low:.6f}')
                else:
                    result.append(f'highpass=f={high:.6f}')
                if op in ('telephone','radio'):
                    ceiling=3400 if op=='telephone' else 2600
                    result.append(f'lowpass=f={18000-(18000-ceiling)*i:.6f}')
                if op=='radio':
                    result.append(f'acompressor=threshold=.12:ratio={1+3*i:.7f}')
            case 'mono':
                a,b=1-i*.5,i*.5
                result.append(f'pan=stereo|c0={a:.7f}*FL+{b:.7f}*FR|c1={b:.7f}*FL+{a:.7f}*FR')
    if result:
        result.append(f'atrim=duration={clip.duration:.6f}')
    return ','.join(result)+',' if result else ''
