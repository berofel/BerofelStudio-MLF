"""Geração segura do filtro Chroma Key no grafo FFmpeg compartilhado."""
from __future__ import annotations

import math
import re
from berofel.core.motion import ff_expr

COLOR_RE=re.compile(r'^#[0-9a-fA-F]{6}$')


def chroma_backend(color: str) -> str:
    channels=bytes.fromhex(color[1:])
    return 'colorkey' if max(channels)-min(channels)<16 else 'chromakey'


def chroma_filter(color: str, similarity: float, softness: float, *, spill=0.,
                  filter_available=None) -> str:
    if not COLOR_RE.fullmatch(str(color or '')):
        raise ValueError('A cor do Chroma Key deve estar no formato #RRGGBB.')
    similarity=float(similarity);softness=float(softness);spill=float(spill)
    if not all(0.<=value<=1. for value in (similarity,softness,spill)):
        raise ValueError('Os parâmetros do Chroma Key devem estar entre 0 e 1.')
    rgb=color[1:].upper()
    backend=chroma_backend(color)
    if filter_available and not filter_available(backend):
        raise RuntimeError(f'O filtro FFmpeg {backend} não está disponível nesta instalação.')
    pixel_format='yuva444p' if backend=='chromakey' else 'rgba'
    minimum=.01 if backend=='colorkey' else .00001
    chain=(f'format={pixel_format},{backend}=0x{rgb}:'
           f'similarity={max(minimum,similarity):.5f}:blend={softness:.5f}')
    despill=despill_filter(color,spill,filter_available)
    return f'{chain},{despill}' if despill else chain


def despill_filter(color, spill, filter_available):
    spill=float(spill)
    if not 0.<=spill<=1.:
        raise ValueError('A redução de reflexo deve estar entre 0 e 1.')
    red,green,blue=bytes.fromhex(color[1:])
    if spill and filter_available and filter_available('despill') and max(green,blue)>red+16:
        tint='green' if green>=blue else 'blue'
        return f'format=rgba,despill=type={tint}:{tint}={-spill:.5f}:alpha=0'
    return ''


def available_chroma_filters(filter_available) -> dict[str,bool]:
    return {name:bool(filter_available(name)) for name in
            ('chromakey','colorkey','despill')}


def shadow_matte(color, similarity, softness):
    """Return a UV lookup expression for green/blue keys with uneven lighting."""
    r,g,b=bytes.fromhex(color[1:])
    if max(g,b)-max(r,min(g,b))<32:
        return ''
    # BT.601 limited-range coordinates match the explicit scale conversion.
    u=(-.168736*r-.331264*g+.5*b)*224/255
    v=(.5*r-.418688*g-.081312*b)*224/255
    magnitude=math.hypot(u,v)
    u,v=u/magnitude,v/magnitude
    along=f'(({u:.8f})*(x-128)+({v:.8f})*(y-128))'
    across=f'abs(({v:.8f})*(x-128)-({u:.8f})*(y-128))'
    slope=math.tan(math.radians(75*similarity))
    edge=math.tan(math.radians(75*softness))
    # Stay opaque near neutral (low chroma), including black and gray subjects.
    floor=min(18.,magnitude*.60)
    hue=f'({across}-{along}*{slope:.8f})/max(1,{along}*{edge:.8f})'
    neutral=f'({floor:.8f}-{along})/{max(1.,128*softness):.8f}'
    return f'255*clip(max({neutral},{hue}),0,1)'


def validate_region(area):
    if len(area)!=4:
        raise ValueError('Marque um retângulo no clipe.')
    left,top,right,bottom=map(float,area)
    if not (0<=left<right<=1 and 0<=top<bottom<=1):
        raise ValueError('A área do Chroma Key precisa ficar dentro do quadro.')
    return left,top,right,bottom


def supports_contour(filter_available):
    return all(filter_available(name) for name in ('sobel','floodfill','dilation','erosion'))


def _region_geometry(area):
    left,top,right,bottom=validate_region(area)
    x=f'floor(iw*{left:.8f})'
    y=f'floor(ih*{top:.8f})'
    w=f'ceil(iw*{right:.8f})-{x}'
    h=f'ceil(ih*{bottom:.8f})-{y}'
    crop=f"crop=w='{w}':h='{h}':x='{x}':y='{y}':exact=1"
    xy=f"x='floor(W*{left:.8f})':y='floor(H*{top:.8f})'"
    return crop,xy


def _contour_graph(n, source, output, level, feather):
    threshold=round(6+max(1,min(100,float(level)))*.65)
    # Reuse each color channel to find outlines even in equal-luma regions.
    # Flood from a padded exterior to turn closed outlines into solid masks.
    return [
        f'[{source}]split=2[edgesrc{n}][edgeref{n}]',
        f"[edgesrc{n}]scale=w='min(iw,960)':h='min(ih,720)':"
        f'force_original_aspect_ratio=decrease,format=gbrp,sobel,'
        f'extractplanes=r+g+b[edger{n}][edgeg{n}][edgeb{n}]',
        f'[edger{n}][edgeg{n}]blend=all_mode=lighten[edgerg{n}]',
        f"[edgerg{n}][edgeb{n}]blend=all_mode=lighten,format=gray,"
        f"lut=c0='255*gte(val,{threshold})',dilation,pad=iw+2:ih+2:1:1:black,"
        f"floodfill=x=0:y=0:s0=-1:d0=128,crop=iw-2:ih-2:1:1:exact=1,"
        f"lut=c0='255*not(eq(val,128))',erosion[edgeshape{n}]",
        f'[edgeshape{n}][edgeref{n}]scale=w=rw:h=rh:flags=bilinear,format=gray{feather}[{output}]',
    ]


def _color_matte_graph(n, source, output, key, shadow):
    if shadow:
        return [
            f'[{source}]scale=out_color_matrix=bt601:out_range=tv,format=yuv444p,'
            f'extractplanes=u+v[keyu{n}][keyv{n}]',
            f"[keyu{n}][keyv{n}]lut2=c0='{shadow}'[{output}]",
        ]
    return [f'[{source}]{key},alphaextract[{output}]']


def key_graph(n, video_chain, grade, color, similarity, softness, spill,
              filter_available, *, shadows=True, with_fill=False,
              region=(), region_method='color_edges', edge_level=30):
    key=chroma_filter(color,similarity,softness,filter_available=filter_available)
    split=[f'keyin{n}',f'originalin{n}',f'foreground{n}']
    if with_fill:split.append(f'fillsize{n}')
    if region:split.append(f'keycanvas{n}')
    filters=[
        f'{video_chain}format=rgba,split={len(split)}'+''.join(f'[{part}]' for part in split),
        f'[originalin{n}]alphaextract[originalalpha{n}]',
    ]
    shadow=(shadow_matte(color,float(similarity),float(softness))
            if shadows and filter_available('lut2') else '')
    despill=despill_filter(color,spill,filter_available)
    if region:
        crop,xy=_region_geometry(region)
        edges=region_method in ('edges','color_edges') and supports_contour(filter_available)
        feather=(f',gblur=sigma={min(4.,12.*float(softness)):.3f}'
                 if edges and float(softness)>0 and filter_available('gblur') else '')
        if edges and region_method=='color_edges':
            filters.append(f'[keyin{n}]{crop},split=2[keyarea{n}][edgearea{n}]')
            filters.extend(_contour_graph(n,f'edgearea{n}',f'protected{n}',edge_level,feather))
            filters.extend(_color_matte_graph(n,f'keyarea{n}',f'keycolor{n}',key,shadow))
            filters.append(f'[keycolor{n}][protected{n}]blend=all_mode=lighten[areamatte{n}]')
        else:
            filters.append(f'[keyin{n}]{crop}[keyarea{n}]')
            if edges:
                filters.extend(_contour_graph(n,f'keyarea{n}',f'areamatte{n}',edge_level,feather))
            else:
                filters.extend(_color_matte_graph(n,f'keyarea{n}',f'areamatte{n}',key,shadow))
        filters.extend((
            f'[keycanvas{n}]alphaextract,lut=c0=255,format=rgb24[keywhite{n}]',
            f'[areamatte{n}]format=rgb24[keypatch{n}]',
            f'[keywhite{n}][keypatch{n}]overlay={xy}:format=rgb,format=gbrp,'
            f'extractplanes=r[keymatte{n}]',
        ))
    else:
        filters.extend(_color_matte_graph(n,f'keyin{n}',f'keymatte{n}',key,shadow))
    if region and despill:
        filters.extend((
            f'[foreground{n}]{grade}format=rgb24,split=2[fgbase{n}][fgarea{n}]',
            f'[fgarea{n}]{crop},{despill},format=rgb24[fgadjusted{n}]',
            f'[fgbase{n}][fgadjusted{n}]overlay={xy}:format=rgb,format=rgba[rgb{n}]',
        ))
    else:
        filters.append(f'[foreground{n}]{grade}{despill+"," if despill else ""}format=rgba[rgb{n}]')
    if with_fill:
        filters.append(f'[rgb{n}][keymatte{n}]alphamerge[keyfront{n}]')
    else:
        filters.append(f'[originalalpha{n}][keymatte{n}]blend=all_mode=multiply[finalalpha{n}]')
        filters.append(f'[rgb{n}][finalalpha{n}]alphamerge[keyed{n}]')
    return filters


def fill_graph(index, fill_index, duration, speed, fps,
               *, clip=None, elapsed=0., lead=0., canvas=None):
    """Compose the fill behind this clip's own matte and preserve its incoming alpha."""
    n=index
    if clip is None:
        fit='scale=w=rw:h=rh:force_original_aspect_ratio=increase'
        placements='x=(W-w)/2:y=(H-h)/2'
        boundary=''
    else:
        scale=ff_expr(clip,'scale',time_offset=-elapsed)
        width=f'trunc(max(2,rw*({scale}))/2)*2'
        height=f'trunc(max(2,rh*({scale}))/2)*2'
        fit=f"scale=w='{width}':h='{height}':eval=frame:force_original_aspect_ratio=increase"
        x=ff_expr(clip,'pos_x',time_offset=lead-elapsed,value_factor=1/canvas[0])
        y=ff_expr(clip,'pos_y',time_offset=lead-elapsed,value_factor=1/canvas[1])
        placements=f"x='(W-w)/2+W*({x})':y='(H-h)/2+H*({y})'"
        boundary='eof_action=pass:repeatlast=0:'
    return [
        f'[fillsize{n}]colorchannelmixer=aa=0,split=2[fillref{n}][fillbase{n}]',
        f'[{fill_index}:v]trim=duration={duration:.6f},'
        f'setpts=(PTS-STARTPTS)/{speed:.8f},fps={fps},format=rgba[fillin{n}]',
        f'[fillin{n}][fillref{n}]{fit},setsar=1,format=rgba,'
        f'setpts=PTS+{lead:.6f}/TB[fillscaled{n}]',
        f'[fillbase{n}][fillscaled{n}]overlay={placements}:format=rgb:'
        f'{boundary}alpha=straight,format=rgba[fillframe{n}]',
        f'[fillframe{n}][keyfront{n}]overlay=format=rgb:alpha=straight:shortest=1,'
        f'format=rgba,split=2[keyrgb{n}][keyalpha{n}]',
        f'[keyalpha{n}]alphaextract[matte{n}]',
        f'[originalalpha{n}][matte{n}]blend=all_mode=multiply[finalalpha{n}]',
        f'[keyrgb{n}][finalalpha{n}]alphamerge[keyed{n}]',
    ]
