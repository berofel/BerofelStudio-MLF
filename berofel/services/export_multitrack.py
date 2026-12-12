"""Composição multitrilha FFmpeg compartilhada entre exportação e reprodução ao vivo."""
from __future__ import annotations
from math import isfinite
from pathlib import Path
import tempfile
import subprocess
import os
from uuid import uuid4

from berofel.services.ffmpeg import ffmpeg_path, media_info, filter_complex_file_args, supports_filter
from berofel.services.voice_dsp import (clip_voice_eq, voice_eq_filters,
    voice_pitch_filters, combined_rubberband_filter)
from berofel.core.motion import ff_expr, value_at
from berofel.services.performance import current_profile
from berofel.services.chroma_key import key_graph, fill_graph


def _escape_path(path: str) -> str:
    return str(path)


def _make_title_png(c, filepath, width, height, visible_end=None):
    # Textos exportados como PNG transparente, evitando dependencias do
    # filtro drawtext/fontconfig do FFmpeg em Windows recem formatado.
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new('RGBA',(width,height),(0,0,0,0))
    draw = ImageDraw.Draw(im)
    try:
        font_name=(getattr(c,'font_family','Arial') or 'Arial').casefold()
        weight=str(getattr(c,'font_weight','bold')).casefold()
        family_files={
            'arial':('arial.ttf','arialbd.ttf'),
            'calibri':('calibri.ttf','calibrib.ttf'),
            'segoe ui':('segoeui.ttf','segoeuib.ttf'),
            'verdana':('verdana.ttf','verdanab.ttf'),
            'georgia':('georgia.ttf','georgiab.ttf'),
        }
        font_file=family_files.get(font_name,family_files['arial'])[0 if weight=='normal' else 1]
        fontpath = (f'C:/Windows/Fonts/{font_file}' if os.name=='nt'
                    else '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf')
        font = ImageFont.truetype(fontpath,max(12,int(c.font_size)))
    except OSError:
        font = ImageFont.load_default()
    text = (c.text or c.title or 'Titulo').strip()
    max_width = int(width*.86)
    wrapped=[]
    for paragraph in text.splitlines():
        line=''
        for word in paragraph.split(' '):
            candidate = (line+' '+word).strip()
            if line and draw.textbbox((0,0),candidate,font=font)[2]>max_width:
                wrapped.append(line)
                line=word
            else:
                line=candidate
        wrapped.append(line)
    line_height=int(c.font_size*1.3)
    base_y=(height-line_height*len(wrapped))//2
    def rgba(value,alpha):
        raw=str(value or '#FFFFFF').lstrip('#')
        if len(raw)==3:raw=''.join(ch*2 for ch in raw)
        try:rgb=bytes.fromhex(raw)
        except ValueError:rgb=b'\xff\xff\xff'
        if len(rgb)!=3:rgb=b'\xff\xff\xff'
        return (*rgb,alpha)
    fill=rgba(getattr(c,'font_color','#FFFFFF'),255)
    stroke=rgba(getattr(c,'stroke_color','#000000'),210)
    alignment=str(getattr(c,'text_alignment','center'))
    measured=[draw.textbbox((0,0),line,font=font)[2] for line in wrapped]
    widest=max(measured,default=0)
    paint_lines=wrapped
    if visible_end is not None:
        paint_lines=[]
        remainder=text
        position=0
        for line in wrapped:
            position+=len(remainder)-len(remainder.lstrip())
            remainder=remainder.lstrip()
            paint_lines.append(line[:max(0,visible_end-position)])
            position+=len(line)
            remainder=remainder[len(line):]
    if getattr(c,'background_color','') and float(getattr(c,'background_opacity',0))>0:
        bg=rgba(c.background_color,int(255*max(0.,min(1.,float(c.background_opacity)))))
        pad_x=max(10,int(c.font_size*.28));pad_y=max(6,int(c.font_size*.12))
        bx0=(width-widest)//2-pad_x;bx1=(width+widest)//2+pad_x
        by0=base_y-pad_y;by1=base_y+line_height*len(wrapped)-int(c.font_size*.15)+pad_y
        draw.rounded_rectangle((bx0,by0,bx1,by1),radius=max(3,int(c.font_size*.12)),fill=bg)
    if getattr(c,'shadow_enabled',False):
        for j,line in enumerate(paint_lines):
            anchor={'left':'lt','right':'rt'}.get(alignment,'mt')
            x=width*.07 if alignment=='left' else width*.93 if alignment=='right' else width//2
            if visible_end is not None:
                x-=draw.textlength(wrapped[j],font=font)*({'mt':.5,'rt':1}.get(anchor,0))
                anchor='lt'
            draw.text((x+2,base_y+j*line_height+3),line,font=font,anchor=anchor,
                      fill=(0,0,0,150),stroke_width=0)
    for j,line in enumerate(paint_lines):
        # stroke cria contorno legivel sobre clipes claros
        anchor={'left':'lt','right':'rt'}.get(alignment,'mt')
        x=width*.07 if alignment=='left' else width*.93 if alignment=='right' else width//2
        if visible_end is not None:
            x-=draw.textlength(wrapped[j],font=font)*({'mt':.5,'rt':1}.get(anchor,0))
            anchor='lt'
        draw.text((x,base_y+j*line_height),line,font=font,
                  anchor=anchor,fill=fill,stroke_width=max(0,min(12,int(getattr(c,'stroke_width',3)))),
                  stroke_fill=stroke)
    im.save(filepath)


def _fade_chain(clip,original,offset,rate,*,audio=False):
    incoming=original.audio_fade_in if audio else original.fade_in
    outgoing=original.audio_fade_out if audio else original.fade_out
    incoming=min(incoming,original.duration)
    outgoing=min(outgoing,original.duration)
    outgoing_start=original.duration-outgoing
    name='afade' if audio else 'fade'
    alpha='' if audio else ':alpha=1'
    parts=[]
    if incoming>.001 and offset<incoming:
        parts.append(f'{name}=t=in:st=0:d={incoming:.5f}{alpha}')
    if outgoing>.001 and offset+clip.duration>outgoing_start:
        parts.append(f'{name}=t=out:st={outgoing_start:.5f}:d={outgoing:.5f}{alpha}')
    if not parts:
        return ''
    ticks=round(offset*rate)
    if ticks:
        pts='asetpts' if audio else 'setpts'
        parts=[f'{pts}=PTS+{ticks}',*parts,f'{pts}=PTS-{ticks}']
    return ','+','.join(parts)


def _graph_and_inputs(project, tempdir, include_audio=True, include_video=True,
                      total_duration=None,voice_control_address=None,
                      voice_targets_out=None,voice_initial_out=None,
                      voice_control_clip_ids=None,*,checkerboard=False):
    """Retorna args de entrada e grafo; nao executa FFmpeg aqui.

    Ordem dos tracks armazenados: indice 0 = mais alto na interface.
    Para compor corretamente, processa de baixo para cima.
    """
    from berofel.core.fx import active_effects
    from berofel.core.transition_placement import native_transitions
    from . import fx_render
    from .fx_gpu import INIT_ARGS, active_filters as active_gpu_filters

    duration = max(.1, project.duration if total_duration is None else float(total_duration))
    transitions=getattr(project,'_fx_transitions',None)
    if transitions is None:
        transitions=native_transitions(project) if include_video else {}
    preroll=0
    if include_video or include_audio:
        project,transitions,preroll=fx_render.graph_preroll(
            project,transitions if include_video else {},include_audio)
    width,height,fps=project.width,project.height,project.fps
    graph_duration=duration+preroll/fps
    gpu=active_gpu_filters() if include_video and any(
        item.get('preset') in ('berofel.video.mirror','berofel.video.flip') and item.get('enabled',True)
        for clip in project.clips for item in clip.fx) else frozenset()
    inputs=[]
    filters=[]
    visual=None
    if include_video:
        if checkerboard:
            tiles_w=max(2,2*round(width/64))
            tiles_h=max(2,2*round(height/64))
            background=(f"nullsrc=s={tiles_w}x{tiles_h}:r={fps}:d={graph_duration:.6f},"
                        "geq=lum='if(mod(X+Y,2),155,95)':cb=128:cr=128,"
                        f'scale={width}:{height}:flags=neighbor')
        else:
            background=f'color=c=#0b101a:s={width}x{height}:r={fps}:d={graph_duration:.6f}'
        inputs=[*(INIT_ARGS if gpu else ()),'-f','lavfi','-i',background]
        filters=['[0:v]format=rgba[base0]']
        visual = 'base0'
    audio_labels=[]
    solo_tracks = {t.id for t in project.tracks if t.solo}
    idx=1 if include_video else 0
    fade_windows=getattr(project,'_fade_windows',{})
    links=getattr(project,'_chroma_links',None)
    if links is None:links=project.chroma_fill_links()
    routed_fill_ids={clip.id for clip in links.values()}
    chroma_canvas=getattr(project,'_chroma_canvas',(width,height))
    by_track={}
    for clip in project.clips:
        by_track.setdefault(clip.track_id,[]).append(clip)
    # lista em ordem de fundo -> frente. Na mesma camada, ultimo inserido acima.
    tracks=list(reversed(project.tracks))
    for track in tracks:
        # ordem crescente de Z: os valores maiores sao desenhados por ultimo
        ordered = sorted(by_track.get(track.id,()),key=lambda c:c.stack_order)
        if include_video and transitions:
            ordered=fx_render.order_transition_pairs(ordered,transitions)
        for c in ordered:
            extra_inputs=0
            # Preserve short but valid clips: high-speed captions can be <80 ms.
            if c.duration<=.001:
                continue
            visual_on = (include_video and not track.hidden and c.id not in routed_fill_ids
                         and c.kind in ('video','image','text'))
            audio_on = (include_audio and not track.muted
                        and (not solo_tracks or track.id in solo_tracks)
                        and c.kind in ('audio','video') and c.include_audio)
            if not visual_on and not audio_on:
                continue
            effects=tuple(active_effects(c))
            original,fade_offset=fade_windows.get(c.id,(c,0.))
            if c.kind=='text':
                Path(tempdir).mkdir(parents=True, exist_ok=True)
                if c.caption_reveal in ('word','letter'):
                    from .caption_reveal import caption_images
                    anchor=project.clip(c.caption_anchor_clip_id)
                    title=caption_images(c,Path(tempdir)/f'reveal_{idx}',fps,
                        lambda out,end:_make_title_png(c,out,width,height,visible_end=end),
                        source_speed=anchor.speed if anchor else 1.)
                    inputs += ['-f','concat','-safe','0','-t',f'{c.duration:.6f}','-i',str(title)]
                else:
                    title=Path(tempdir)/f'title_{idx}.png'
                    _make_title_png(c,str(title),width,height)
                    inputs += ['-loop','1','-framerate',str(fps),'-t',f'{c.duration:.6f}','-i',str(title)]
                has_audio=False
            elif c.kind=='image':
                if not Path(c.source).is_file():
                    raise FileNotFoundError(c.source)
                inputs += ['-loop','1','-framerate',str(fps),'-t',f'{c.duration:.6f}','-i',c.source]
                has_audio=False
            else:
                if not Path(c.source).is_file():
                    raise FileNotFoundError(c.source)
                inputs += ['-ss',f'{c.start:.6f}','-t',f'{c.end-c.start:.6f}','-i',c.source]
                file_duration,has_video,has_audio=media_info(c.source)
                if c.kind=='video' and not has_video:
                    raise ValueError(f'Arquivo sem video: {c.source}')
            if c.kind=='video' and not has_video:
                visual_on=False
            if visual_on:
                out=f'v{idx}'
                freeze=c.kind=='video' and c.freeze_at is not None
                freeze_input=idx
                if freeze:
                    source_at=float(c.freeze_at)
                    if (not isfinite(source_at) or source_at<0
                            or file_duration>0 and source_at>=file_duration):
                        raise ValueError('Posição de congelamento fora da fonte do clipe.')
                    freeze_input=idx+1
                    inputs+=['-ss',f'{source_at:.8f}','-i',c.source]
                    extra_inputs=1
                # Curvas interpoladas avaliadas no tempo local do bloco. O FPS
                # e normalizado DEPOIS de alterar o PTS, para incluir 2×-10×.
                scale=ff_expr(original,'scale',var='t',time_offset=fade_offset)
                fx_scale=fx_render.motion(c,effects,'scale','t')
                if fx_scale:
                    scale=f'max(.025,({scale})*(1+({fx_scale})))'
                w=f'trunc(max(16,{width}*({scale}))/2)*2'
                h=f'trunc(max(16,{height}*({scale}))/2)*2'
                opacity=max(0.,min(1.,c.opacity))
                if original.keyframes.get('opacity'):
                    # sendcmd altera o coeficiente de opacidade por intervalo.
                    # Evita filtros por PIXEL (geq/blend), que custariam mais CPU.
                    start=max(0,min(float(p['t']) for p in original.keyframes['opacity'])-fade_offset)
                    stop=min(c.duration,max(float(p['t']) for p in original.keyframes['opacity'])-fade_offset)
                    step=max(1/max(1,fps), (stop-start)/3000)
                    checkpoints=[0.,*([start+i*step for i in range(int((stop-start)/step)+1)]
                                  if stop>start else [start]),stop]
                    times=sorted(set(round(max(0.,min(c.duration,x)),6) for x in checkpoints))
                    commands=';'.join(f'{t:.6f} colorchannelmixer@opacity{idx} aa '
                                      f'{max(0.,min(1.,value_at(original,"opacity",t+fade_offset))):.6f}'
                                      for t in times)
                    alpha_filter=f"format=rgba,sendcmd=c='{commands}'," \
                                 f'colorchannelmixer@opacity{idx}=aa={max(0.,min(1.,value_at(original,"opacity",fade_offset))):.5f}'
                else:
                    alpha_filter=f'format=rgba,colorchannelmixer=aa={opacity:.4f}'
                start_offset=max(0.,c.timeline_start)
                crop=''
                grade=''
                if c.kind in ('image','video'):
                    if any((c.crop_left,c.crop_right,c.crop_top,c.crop_bottom)):
                        left=max(0.,min(.45,c.crop_left))
                        right=max(0.,min(.45,c.crop_right))
                        top=max(0.,min(.45,c.crop_top))
                        bottom=max(0.,min(.45,c.crop_bottom))
                        crop+=f'crop=w=iw*{1-left-right:.6f}:h=ih*{1-top-bottom:.6f}:'
                        crop+=f'x=iw*{left:.6f}:y=ih*{top:.6f},'
                    if (abs(c.brightness)>1e-5 or abs(c.contrast-1)>1e-5 or
                        abs(c.saturation-1)>1e-5):
                        grade+=(f'eq=brightness={max(-1,min(1,c.brightness)):.4f}:'
                                  f'contrast={max(0,min(2,c.contrast)):.4f}:'
                                  f'saturation={max(0,min(3,c.saturation)):.4f},')
                fmt=(f'scale=w=\'{w}\':h=\'{h}\':eval=frame:'
                     f'force_original_aspect_ratio=decrease,')
                fx_rotation=fx_render.motion(c,effects,'rotation','t')
                if abs(c.rotation)>1e-5 or c.keyframes.get('rotation') or fx_rotation:
                    angle=ff_expr(original,'rotation',var='t',time_offset=fade_offset)
                    if fx_rotation:
                        angle=f'({angle})+({fx_rotation})'
                    diagonal='ceil(sqrt(iw*iw+ih*ih)/2)*2'
                    fmt+=(f"format=rgba,rotate=a='({angle})*PI/180':"
                          f"ow='{diagonal}':oh='{diagonal}':c=none,")
                fmt=fmt.rstrip(',')
                fade=_fade_chain(c,original,fade_offset,fps)
                origin_duration=c.end-c.start if c.kind=='video' else c.duration
                speed=c.speed if c.kind=='video' else 1.
                keyed=c.kind in ('image','video') and c.chroma_enabled
                region=c.chroma_region if keyed else ()
                if freeze:
                    video_chain=(f'[{freeze_input}:v]trim=end_frame=1,setpts=PTS-STARTPTS,'
                                 f'tpad=stop_mode=clone:stop_duration={c.duration+1/fps:.8f},'
                                 f'fps={fps},trim=duration={c.duration:.6f},')
                else:
                    video_chain=(f'[{idx}:v]trim=duration={origin_duration:.6f},'
                                 f'setpts=(PTS-STARTPTS)/{speed:.8f},fps={fps},')
                    if c.reverse_time:
                        video_chain+=(f"scale=w='min(iw,{width})':h='min(ih,{height})':"
                                      f'force_original_aspect_ratio=decrease,reverse,setpts=N/({fps}*TB),')
                video_chain+=("" if region else crop)
                if keyed:
                    fill_filters=[]
                    fill=links.get(c.id)
                    lead,elapsed,play_length=c.chroma_fill_span(fill) if fill else (0.,0.,0.)
                    if fill and play_length>=1/fps-1e-7:
                        if not Path(fill.source).is_file():
                            raise FileNotFoundError(f'Bloco vinculado ao Chroma Key ausente: {fill.source}')
                        source_length=play_length*fill.speed if fill.kind=='video' else play_length
                        if fill.kind=='image':
                            inputs+=['-loop','1','-framerate',str(fps)]
                        else:
                            in_point=fill.start+elapsed*fill.speed
                            inputs+=['-ss',f'{in_point:.6f}']
                        inputs+=['-t',f'{source_length:.6f}','-i',fill.source]
                        extra_inputs+=1
                        fill_filters=fill_graph(idx,idx+extra_inputs,source_length,
                                               fill.speed if fill.kind=='video' else 1.,fps,
                                               clip=fill,elapsed=elapsed,lead=lead,canvas=chroma_canvas)
                    elif c.chroma_fill_source and not fill:
                        source=c.chroma_fill_source
                        if not Path(source).is_file():
                            raise FileNotFoundError(f'Preenchimento do Chroma Key ausente: {source}')
                        if c.chroma_fill_kind=='image':
                            inputs+=['-loop','1','-framerate',str(fps),'-t',f'{origin_duration:.6f}','-i',source]
                        else:
                            fill_duration,has_video,_=media_info(source)
                            if not has_video or not isfinite(fill_duration) or fill_duration<=0:
                                raise ValueError('O vídeo de preenchimento do Chroma Key está inválido.')
                            offset=(c.start-c.chroma_fill_anchor)%fill_duration
                            inputs+=['-stream_loop','-1','-ss',f'{offset:.6f}',
                                     '-t',f'{origin_duration:.6f}','-i',source]
                        extra_inputs+=1
                        fill_filters=fill_graph(idx,idx+extra_inputs,origin_duration,speed,fps)
                    filters.extend(key_graph(idx,video_chain,grade,c.chroma_color,
                                             c.chroma_similarity,c.chroma_softness,c.chroma_spill,
                                             supports_filter,shadows=c.chroma_shadows,
                                             with_fill=bool(fill_filters),region=region,
                                             region_method=c.chroma_region_method,
                                             edge_level=c.chroma_edge_level))
                    filters.extend(fill_filters)
                    video_chain=f'[keyed{idx}]'+(crop if region else '')
                else:
                    video_chain+=grade
                video_chain=fx_render.video_chain(c,effects,video_chain,filters,idx,
                                                 width/chroma_canvas[0],tempdir,gpu,(width,height))
                final_format=',format=rgba' if keyed else ''
                filters.append(f'{video_chain}{alpha_filter}{fade},{fmt}{final_format},'
                               f'setpts=PTS+{start_offset:.6f}/TB[{out}]')
                next_base=f'base{idx}'
                local_time=f'(t-{start_offset:.6f})'
                position_ratio=width/chroma_canvas[0] if original is not c else 1.
                px=ff_expr(original,'pos_x',var=local_time,time_offset=fade_offset,value_factor=position_ratio)
                py=ff_expr(original,'pos_y',var=local_time,time_offset=fade_offset,value_factor=position_ratio)
                fx_x=fx_render.motion(c,effects,'x',local_time,width)
                fx_y=fx_render.motion(c,effects,'y',local_time,height)
                if fx_x: px=f'({px})+({fx_x})'
                if fx_y: py=f'({py})+({fx_y})'
                ox=f'(W-w)/2+({px})'
                oy=f'(H-h)/2+({py})'
                overlay_format='format=rgb:alpha=straight:' if keyed else ''
                transition=transitions.get(c.id)
                prior=visual
                combined=next_base
                if transition:
                    prior=f'fxprior{idx}'
                    combined=f'fxcombined{idx}'
                    filters.append(f'[{visual}]split=2[fxoutgoing{idx}][{prior}]')
                filters.append(
                    f'[{prior}][{out}]overlay=x=\'{ox}\':y=\'{oy}\':'
                    f'{overlay_format}eval=frame:eof_action=pass:repeatlast=0:shortest=0:'
                    f"enable='between(t,{c.timeline_start:.6f},{max(c.timeline_start,c.timeline_end-.0005):.6f})'"
                    f'[{combined}]')
                if transition:
                    preset,_,cut,span=transition
                    fx_render.transition_graph(filters,f'fxoutgoing{idx}',combined,next_base,
                                               idx,preset,cut,span,fps)
                visual=next_base
            if audio_on and has_audio:
                al=f'a{idx}'
                delay_ms=max(0,round(c.timeline_start*1000))
                speed=c.speed if c.kind in ('video','audio') else 1.
                # atempo encadeado entre 0,5 e 2 para builds antigos de FFmpeg.
                factors=[];remaining=speed
                while remaining>2.0+1e-8:
                    factors.append(2.0);remaining/=2.0
                while remaining<.5-1e-8:
                    factors.append(.5);remaining/=.5
                factors.append(remaining)
                atempo=','.join(f'atempo={f:.6f}' for f in factors)
                rubberband_available=supports_filter('rubberband')
                volume=ff_expr(original,'volume',var='t',time_offset=fade_offset)
                if c.keyframes.get('director_mute'):
                    volume=f"({volume})*({ff_expr(original,'director_mute',var='t',time_offset=fade_offset)})"
                equalizers=''
                if c.audio_highpass and c.audio_highpass>=20:
                    equalizers+=f'highpass=f={min(20000,int(c.audio_highpass))},'
                if c.audio_lowpass and c.audio_lowpass>=200:
                    equalizers+=f'lowpass=f={min(20000,int(c.audio_lowpass))},'
                if c.audio_denoise:
                    equalizers+='afftdn=nf=-25,'
                voice_filters=voice_eq_filters(clip_voice_eq(c))
                pitch_value=0.0 if c.voice_dsp_bypass else c.voice_pitch_semitones
                live_voice_control=bool(voice_control_address and
                    (voice_control_clip_ids is None or c.id in voice_control_clip_ids))
                pitch_target=(f'rubberband@voice_{idx}_pitch'
                              if live_voice_control and rubberband_available else '')
                if (c.preserve_pitch and rubberband_available and
                        abs(speed-1.)>1e-6 and
                        (abs(pitch_value)>.005 or bool(pitch_target))):
                    # Apply tempo and pitch in one phase-vocoder pass. Naming
                    # the filter also permits low-latency pitch commands while
                    # this preview graph is running.
                    combined=combined_rubberband_filter(speed,pitch_value)
                    time_stretch=(combined.replace('rubberband=',pitch_target+'=',1)
                                  if pitch_target else combined)
                    pitch_filters=[]
                elif pitch_target:
                    ratio=2.0**(pitch_value/12.0)
                    pitch_filters=[
                        f'{pitch_target}=tempo=1.0:pitch={ratio:.8f}:'
                        'formant=preserved:pitchq=quality']
                    time_stretch=atempo
                else:
                    time_stretch=(f'rubberband=tempo={speed:.6f}:pitch=1.0'
                                  if c.preserve_pitch and abs(speed-1.)>1e-6 and
                                  rubberband_available else atempo)
                    pitch_filters=voice_pitch_filters(
                        pitch_value,rubberband_available=rubberband_available)
                voice_limiter=''
                if live_voice_control:
                    voice_eq=clip_voice_eq(c)
                    prefix=f'voice_{idx}'
                    targets={
                        'bass_db':f'bass@{prefix}_bass',
                        'mids_db':f'equalizer@{prefix}_mids',
                        'treble_db':f'treble@{prefix}_treble',
                    }
                    if voice_targets_out is not None:
                        voice_targets_out[str(c.id)]=targets
                    gains=(0.,0.,0.) if voice_eq.bypass else (
                        voice_eq.bass_db,voice_eq.mids_db,voice_eq.treble_db)
                    if voice_initial_out is not None:
                        voice_initial_out[str(c.id)]={
                            'bass_db':gains[0],'mids_db':gains[1],'treble_db':gains[2],
                            'pitch_semitones':pitch_value}
                    if pitch_target and voice_targets_out is not None:
                        voice_targets_out[str(c.id)]['pitch_semitones']=pitch_target
                    voice_filters=[
                        f"bass@{prefix}_bass=f=120:width_type=q:width=0.707:gain={gains[0]:.2f}",
                        f"equalizer@{prefix}_mids=f=1200:t=q:w=1.000:g={gains[1]:.2f}",
                        f"treble@{prefix}_treble=f=5000:width_type=q:width=0.707:gain={gains[2]:.2f}",
                    ]
                    # Dynamic controls may boost bands after the graph starts,
                    # so protect the live signal even if its initial EQ is flat.
                    voice_limiter=',alimiter=limit=0.95:level=disabled'
                elif voice_filters and voice_filters[-1].startswith('alimiter='):
                    voice_limiter=','+voice_filters.pop()
                elif pitch_filters or abs(pitch_value)>.005:
                    # Pitch shift can create inter-sample peaks even with neutral EQ.
                    voice_limiter=',alimiter=limit=0.95:level=disabled'
                if voice_filters:
                    equalizers+=','.join(voice_filters)+','
                track_volume=max(0.,min(4.,float(track.volume)))
                pan=max(-1.,min(1.,float(track.pan)))
                left_gain=track_volume*(1. if pan<=0 else 1.-pan)
                right_gain=track_volume*(1. if pan>=0 else 1.+pan)
                track_mix=(f'pan=stereo|c0={left_gain:.6f}*FL|'
                           f'c1={right_gain:.6f}*FR,')
                afades=_fade_chain(c,original,fade_offset,48000,audio=True)
                audio_fx=fx_render.audio_chain(c,effects)
                reverse_audio='areverse,asetpts=PTS-STARTPTS,' if c.reverse_time else ''
                filters.append(f'[{idx}:a]atrim=duration={c.end-c.start:.6f},'
                               # atempo pode emitir timestamps com deslocamento; zera
                               # novamente antes do delay da camada para manter áudio,
                               # vídeo e timeline na mesma origem temporal.
                               f'asetpts=PTS-STARTPTS,{time_stretch},asetpts=PTS-STARTPTS,'
                               f'atrim=duration={c.duration:.6f},'
                               f'aresample=48000,aformat=channel_layouts=stereo,{reverse_audio}'
                               f'{",".join(pitch_filters)+"," if pitch_filters else ""}'
                               f'{track_mix}{equalizers}{audio_fx}volume=\'{volume}\':eval=frame{afades}'
                               f'{voice_limiter},'
                               f'adelay={delay_ms}:all=1,asetpts=PTS-STARTPTS[{al}]')
                audio_labels.append(al)
            idx+=1+extra_inputs
    if include_video:
        video_trim=f'trim=start_frame={preroll},setpts=PTS-STARTPTS,' if preroll else ''
        filters.append(f'[{visual}]{video_trim}format=yuv420p[vout]')
    if not include_audio:
        return inputs,';\n'.join(filters),duration
    audio_trim=f'atrim=start={preroll/fps:.8f},asetpts=PTS-STARTPTS,' if preroll else ''
    if audio_labels:
        if len(audio_labels)==1:
            filters.append(f'[{audio_labels[0]}]apad=pad_dur={duration:.6f},'
                           f'{audio_trim}atrim=duration={duration:.6f}'
                           + (f",azmq=bind_address='tcp\\://{voice_control_address.removeprefix('tcp://').replace(':','\\:')}'"
                              if voice_control_address else '')+'[aout]')
        else:
            ins=''.join(f'[{n}]' for n in audio_labels)
            filters.append(f'{ins}amix=inputs={len(audio_labels)}:duration=longest:'
                           f'normalize=0:dropout_transition=0,'
                           f'alimiter=limit=0.95,apad=pad_dur={duration:.6f},'
                           f'{audio_trim}atrim=duration={duration:.6f}'
                           + (f",azmq=bind_address='tcp\\://{voice_control_address.removeprefix('tcp://').replace(':','\\:')}'"
                              if voice_control_address else '')+'[aout]')
    else:
        filters.append(f'anullsrc=r=48000:cl=stereo,atrim=duration={duration:.6f}[aout]')
    return inputs,';\n'.join(filters),duration


def _call_ffmpeg(args, control=None):
    cmd=[ffmpeg_path(),'-hide_banner','-nostdin','-y',*args]
    kw=dict(stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,errors='replace',
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    proc=control.run(cmd,**kw) if control else subprocess.run(cmd,**kw)
    if proc.returncode:
        raise RuntimeError('FFmpeg retornou erro:\n'+proc.stderr[-2400:])


def _needs_segmented_export(project) -> bool:
    """Windows CreateProcess possui limite de tamanho da linha de comando.

    Um -i por corte transforma 300 cortes aprovados em um comando enorme.
    Também funciona em Linux para que projetos tenham comportamento portátil.
    """
    usable=[c for c in project.clips if c.duration >= .08]
    links=project.chroma_fill_links()
    fills=[links[c.id].source if c.id in links else c.chroma_fill_source for c in usable
           if c.chroma_enabled and (c.chroma_fill_source or c.id in links)]
    return (any(c.reverse_time for c in usable) or len(usable)+len(fills) > 36 or
            sum(len(str(c.source))*2 + 150 for c in usable) +
            sum(len(path)*2 + 100 for path in fills) > 15000)


def _source_paths(project):
    return {Path(source).resolve() for clip in project.clips
            for source in (clip.source,clip.chroma_fill_source,*(fx.get('lut_path') for fx in clip.fx))
            if source}


def _render_blank_segment(project, path, seconds, control=None):
    """Preserva lacunas reais na timeline quando uma janela não contém clipes."""
    profile=current_profile()
    cmd=[ffmpeg_path(),'-hide_banner','-loglevel','error','-nostdin','-y',
         '-f','lavfi','-i',f'color=c=#0b101a:s={project.width}x{project.height}:r={project.fps}',
         '-f','lavfi','-i','anullsrc=r=48000:cl=stereo',
         '-t',f'{seconds:.6f}','-threads',str(profile.export_threads),
         '-c:v','libx264','-preset','veryfast','-crf','22',
         '-pix_fmt','yuv420p','-r',str(project.fps),'-c:a','aac',
         '-b:a','160k',str(path)]
    kw=dict(stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,errors='replace',
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    result=control.run(cmd,**kw) if control else subprocess.run(cmd,**kw)
    if result.returncode:
        raise RuntimeError('FFmpeg não conseguiu criar intervalo vazio: '+result.stderr[-1200:])


def _export_large_project(project, destination, on_progress=None, control=None, stage=None):
    """Exporta em janelas pequenas e concatena sem recodificar o resultado.

    Cada janela é formada pelos mesmos filtros de composição do editor.
    Não passa a timeline inteira como argumentos ao FFmpeg no Windows.
    """
    from berofel.services.preview_pipeline import crop_project, _window_length
    destination=Path(destination).resolve()
    if destination in _source_paths(project):
        raise ValueError('Exportação bloqueada: não sobrescreva a mídia original.')
    total=project.duration
    if total <= 0:
        raise ValueError('Não há tempo de vídeo para exportar.')
    units=max(1,round(total*100))
    if on_progress:on_progress(0,units)
    output=destination.with_name('.'+destination.stem+'.bfs_'+uuid4().hex+'.mp4')
    try:
        with tempfile.TemporaryDirectory(prefix='bfs_export_cortes_') as folder:
            folder=Path(folder)
            segments=[]
            at=0.0
            while at < total-0.00001:
                if control:control.checkpoint()
                length=_window_length(project,at,min(30.,total-at))
                portion, span=crop_project(project,at,length)
                piece=folder/f'part_{len(segments):05d}.mp4'
                if stage:
                    stage(f'FFmpeg · exportando trechos {len(segments)+1} · '
                          f'{at:.1f}/{total:.1f}s')
                if portion.clips:
                    def child_progress(done,den,at=at,span=span):
                        if on_progress:
                            on_progress(min(units,round((at+span*done/max(1,den))*100)),units)
                    export_project(portion,piece,on_progress=child_progress,
                                   control=control,stage=None,_allow_segments=False)
                else:
                    _render_blank_segment(portion,piece,span,control)
                segments.append(piece)
                at+=span
                if on_progress:on_progress(min(units,round(at*100)),units)
            manifest=folder/'partes.ffconcat'
            def escape(path):
                return path.as_posix().replace("'", "'\\''")
            manifest.write_text('ffconcat version 1.0\n'+''.join(
                "file '"+escape(p)+"'\n" for p in segments),encoding='utf-8')
            if stage:stage('FFmpeg · juntando trechos sem recodificar o vídeo')
            command=[ffmpeg_path(),'-hide_banner','-nostdin','-loglevel','error','-y',
                     '-f','concat','-safe','0','-i',str(manifest),
                     '-c','copy','-movflags','+faststart',str(output)]
            kwargs=dict(stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,errors='replace',
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            proc=control.run(command,**kwargs) if control else subprocess.run(command,**kwargs)
            if proc.returncode:
                raise RuntimeError('Falha juntando trechos da exportação: '+proc.stderr[-2000:])
            if control:control.checkpoint()
            os.replace(output,destination)
            if on_progress:on_progress(units,units)
    finally:
        if output.exists():
            try:output.unlink()
            except OSError:pass


def export_project(project, destination, on_progress=None, control=None, stage=None, _allow_segments=True):
    from .fx_gpu import cpu_fallback, recoverable

    try:
        return _export_project(project,destination,on_progress,control,stage,_allow_segments)
    except RuntimeError as error:
        if not recoverable(error):
            raise
        if stage:stage('Vulkan indisponível nesta operação. Recriando o trecho com CPU.')
        with cpu_fallback():
            return _export_project(project,destination,on_progress,control,stage,_allow_segments)


def _export_project(project, destination, on_progress, control, stage, _allow_segments):
    """Exporta MP4 H.264/AAC, com progresso verdadeiro e camadas arbitrárias.

    A composição é a MESMA fonte de filtros do player. Processamento em
    processo separado pelo Task da UI; usa stderr para ler -progress sem
    bloquear indefinidamente em buffers de output.
    """
    if control:control.checkpoint()
    if stage:stage('FFmpeg • preparando composição das camadas')
    if not project.clips:
        raise ValueError('Nao ha blocos para exportar.')
    if _allow_segments and _needs_segmented_export(project):
        return _export_large_project(project,destination,on_progress,control,stage)
    output=Path(destination).resolve()
    if output in _source_paths(project):
        raise ValueError('Exportação bloqueada: escolha outro nome para preservar o arquivo original.')
    temporary=output.with_name('.'+output.stem+'.bfs_'+uuid4().hex+'.mp4')
    with tempfile.TemporaryDirectory(prefix='bfs_export_') as folder:
        profile=current_profile()
        inputs, graph, duration = _graph_and_inputs(project,folder)
        graphfile=Path(folder)/'filtros.txt'
        graphfile.write_text(graph,encoding='utf-8')
        units=max(1,round(duration*100))
        if on_progress: on_progress(0,units)
        command=[ffmpeg_path(),'-hide_banner','-nostdin','-y','-loglevel','error',
                 '-filter_complex_threads',str(profile.preview_threads),
                 '-progress','pipe:2','-stats_period','0.5',*inputs,
                 *filter_complex_file_args(graphfile),'-map','[vout]',
                 '-map','[aout]','-t',f'{duration:.6f}',
                 '-c:v','libx264','-preset','veryfast','-crf','22',
                 '-threads',str(profile.export_threads),
                 '-pix_fmt','yuv420p','-r',str(project.fps),
                 '-c:a','aac','-b:a','160k','-movflags','+faststart',str(temporary)]
        if len(subprocess.list2cmdline(command)) > 24000:
            if _allow_segments:
                return _export_large_project(project,destination,on_progress,control,stage)
            raise ValueError('Trecho possui entradas simultâneas com caminhos longos demais para o Windows.')
        if stage:stage('FFmpeg • codificando vídeo e mixando áudio')
        launcher=control.popen if control else subprocess.Popen
        proc=launcher(command,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                      stderr=subprocess.PIPE,text=True,errors='replace',
                      creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        errors=[]
        try:
            assert proc.stderr is not None
            for line in proc.stderr:
                if control:control.checkpoint()
                line=line.strip()
                if line.startswith('out_time_ms='):
                    try:
                        seconds=int(line.split('=',1)[1])/1_000_000
                        if on_progress: on_progress(min(units,round(seconds*100)),units)
                    except ValueError: pass
                elif not line.startswith(('frame=','fps=','stream_','bitrate=',
                                          'total_size=','out_time=','dup_frames=',
                                          'drop_frames=','speed=','progress=')):
                    if line: errors.append(line)
                    if len(errors)>30: errors.pop(0)
            code=proc.wait()
            if control:control.checkpoint()
            if code:
                raise RuntimeError('FFmpeg retornou erro (codigo '+str(code)+'):\n'+
                                   '\n'.join(errors)[-3000:])
            if control:control.checkpoint()
            os.replace(temporary, output)
            if on_progress: on_progress(units,units)
        finally:
            if temporary.exists():
                try: temporary.unlink()
                except OSError: pass
            if proc.stderr is not None: proc.stderr.close()
            if proc.poll() is None:
                if control:control._kill(proc)
                else:proc.kill()
                proc.wait()
            if control:control.release(proc)


def export_audio_wav(project, destination, *, sample_rate=48000, pcm='pcm_s24le',
                     control=None, stage=None, _allow_segments=True):
    """Render the timeline mix to lossless WAV through the preview/export audio graph."""
    if control:control.checkpoint()
    if not project.clips:
        raise ValueError('Não há blocos para exportar.')
    if int(sample_rate) not in (44100,48000,96000):
        raise ValueError('Taxa WAV aceita: 44100, 48000 ou 96000 Hz.')
    if pcm not in ('pcm_s16le','pcm_s24le','pcm_s32le','pcm_f32le'):
        raise ValueError('Profundidade PCM não suportada.')
    output=Path(destination).resolve()
    if output in _source_paths(project):
        raise ValueError('Exportação bloqueada: escolha outro nome para preservar o arquivo original.')
    if not output.parent.exists():
        output.parent.mkdir(parents=True,exist_ok=True)
    temporary=output.with_name('.'+output.stem+'.bfs_'+uuid4().hex+'.wav')
    try:
        with tempfile.TemporaryDirectory(prefix='bfs_audio_export_') as folder:
            if _allow_segments and any(c.reverse_time and c.duration>4 for c in project.clips):
                _render_audio_segments(project,folder,temporary,sample_rate,pcm,control,stage)
                if control:control.checkpoint()
                os.replace(temporary,output)
                return str(output)
            if stage:stage('FFmpeg • preparando mixagem WAV')
            inputs,graph,duration=_graph_and_inputs(project,folder,include_video=False)
            graphfile=Path(folder)/'audio-filtros.txt'
            graphfile.write_text(graph,encoding='utf-8')
            command=[*inputs,*filter_complex_file_args(graphfile),'-map','[aout]',
                     '-t',f'{duration:.6f}','-ar',str(int(sample_rate)),'-ac','2',
                     '-c:a',pcm,'-f','wav',str(temporary)]
            if len(subprocess.list2cmdline([ffmpeg_path(),*command]))>24000:
                raise ValueError('Muitos cortes simultâneos para exportar WAV no Windows. Exporte em blocos menores.')
            if stage:stage('FFmpeg • renderizando WAV sem perdas')
            _call_ffmpeg(command,control=control)
        if control:control.checkpoint()
        os.replace(temporary,output)
        return str(output)
    finally:
        if temporary.exists():
            try:temporary.unlink()
            except OSError:pass


def _render_audio_segments(project,folder,destination,sample_rate,pcm,control,stage):
    from .preview_pipeline import crop_project, _window_length

    directory=Path(folder)
    files=[]
    at=0.
    while at<project.duration-.00001:
        if control:control.checkpoint()
        length=_window_length(project,at,min(20.,project.duration-at))
        portion,span=crop_project(project,at,length)
        name=f'block-{len(files):05d}.wav'
        path=directory/name
        if stage:stage(f'FFmpeg · mixagem em sequência · {at:.1f}/{project.duration:.1f}s')
        if portion.clips:
            export_audio_wav(portion,path,sample_rate=sample_rate,pcm=pcm,
                             control=control,_allow_segments=False)
        else:
            _call_ffmpeg(['-f','lavfi','-i',f'anullsrc=r={sample_rate}:cl=stereo',
                          '-t',f'{span:.8f}','-c:a',pcm,str(path)],control)
        files.append(name)
        at+=span
    manifest=directory/'segments.ffconcat'
    manifest.write_text('ffconcat version 1.0\n'+''.join(f"file '{name}'\n" for name in files),
                        encoding='ascii')
    _call_ffmpeg(['-f','concat','-safe','1','-i',str(manifest),'-map','0:a:0',
                  '-c:a','copy','-f','wav',str(destination)],control)


def render_frame(project, second, destination, control=None, *, checkerboard=False):
    from .fx_gpu import cpu_fallback, recoverable

    try:
        return _render_frame(project,second,destination,control,checkerboard=checkerboard)
    except RuntimeError as error:
        if not recoverable(error):
            raise
        with cpu_fallback():
            return _render_frame(project,second,destination,control,checkerboard=checkerboard)


def _render_frame(project, second, destination, control=None, *, checkerboard=False):
    """Frame em tempo absoluto; recorta ANTES de filtrar para scrub eficiente."""
    from berofel.services.preview_pipeline import crop_project
    from .fx_cache import read_entry, window_key, write_entry
    if control:control.checkpoint()
    path=Path(destination)
    if path.exists() and path.resolve() in _source_paths(project):
        raise ValueError('Exportação bloqueada: escolha outro nome para preservar o arquivo original.')
    with tempfile.TemporaryDirectory(prefix='bfs_frame_') as folder:
        duration=max(project.duration, 0.)
        if duration <= 0:
            raise ValueError('Não há conteúdo para gerar quadro.')
        # Um instante antes do final garante um frame existente e evita
        # decodificar todos os minutos anteriores à posição solicitada.
        at=min(max(0.,float(second)),max(0.,duration-1/max(1,project.fps)))
        portion, span=crop_project(project,at,length=max(0.10,2/max(1,project.fps)))
        cached_name=window_key(portion,span,checkerboard) if path.suffix.lower()=='.png' else None
        cached=read_entry(cached_name)
        if cached and cached.startswith(b'\x89PNG\r\n\x1a\n'):
            if control:control.checkpoint()
            path.write_bytes(cached)
            return
        inputs,graph,_=_graph_and_inputs(portion,folder,include_audio=False,
                                         total_duration=span,checkerboard=checkerboard)
        graphfile=Path(folder)/'filtros.txt'
        graphfile.write_text(graph,encoding='utf-8')
        _call_ffmpeg([*inputs,*filter_complex_file_args(graphfile),
                      '-map','[vout]','-frames:v','1','-update','1',
                      '-f','image2',destination],control=control)
        if cached_name and path.is_file():
            write_entry(cached_name,path.read_bytes())


def render_source_frame(clip, second, destination, control=None):
    """Show uncropped media using the same decoded coordinates as the regional key."""
    if Path(destination).resolve()==Path(clip.source).resolve():
        raise ValueError('Escolha um arquivo de saída separado da mídia original.')
    seek=[]
    if clip.kind=='video':
        position=clip.start+max(0.,second-clip.timeline_start)*clip.speed
        seek=['-ss',f'{position:.6f}']
    _call_ffmpeg([*seek,'-i',clip.source,'-map','0:v:0','-frames:v','1',
                  '-vf',"scale=w='min(iw,1280)':h='min(ih,1280)':force_original_aspect_ratio=decrease",
                  '-pix_fmt','rgba','-update','1','-f','image2',str(destination)],control=control)
