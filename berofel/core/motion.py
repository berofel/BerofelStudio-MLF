"""Curvas de movimento por bloco (tempos relativos à timeline do próprio bloco).

As funções aqui não importam Qt nem FFmpeg: são testáveis em projetos offline.
"""
from __future__ import annotations

import math

ANIMATABLE = ('pos_x', 'pos_y', 'scale', 'opacity', 'volume', 'rotation')
INTERNAL_CURVES = (*ANIMATABLE,'director_mute')
EASE_CURVES=('linear','ease-in','ease-out','smooth','bezier','smoother','ease-in-out',
             'cubic','exponential','back','bounce','elastic')


def _validate(field, points):
    if field not in INTERNAL_CURVES:
        raise ValueError(f'Propriedade não animável: {field}')
    if not isinstance(points, list):
        raise ValueError('Keyframes devem ser uma lista.')
    records = []
    for point in points:
        t = float(point['t']); value = float(point['value'])
        easing = str(point.get('easing', 'linear'))
        if not (math.isfinite(t) and math.isfinite(value)) or t < 0:
            raise ValueError('Keyframe inválido.')
        if easing not in EASE_CURVES:
            raise ValueError(f'Curva desconhecida: {easing}')
        record={'t': t, 'value': value, 'easing': easing}
        if easing=='bezier':
            c1=float(point.get('bezier_c1',.1));c2=float(point.get('bezier_c2',.9))
            if not (math.isfinite(c1) and math.isfinite(c2) and 0<=c1<=1 and 0<=c2<=1):
                raise ValueError('Controles Bézier devem estar entre 0 e 1.')
            record.update(bezier_c1=c1,bezier_c2=c2)
        if 'curve_span' in point:
            start,end,u0,u1=map(float,point['curve_span'])
            if not all(map(math.isfinite,(start,end,u0,u1))) or not 0<=u0<u1<=1:
                raise ValueError('Intervalo da curva inválido.')
            record['curve_span']=[start,end,u0,u1]
        records.append(record)
    records.sort(key=lambda p: p['t'])
    if any(b['t']-a['t'] < 1e-5 for a,b in zip(records, records[1:])):
        raise ValueError('Dois keyframes não podem ocupar o mesmo instante.')
    return records


def interpolate(points, at, default):
    """Interpolação com valor nos extremos e ease após o ponto inicial."""
    if not points: return float(default)
    points = sorted(points, key=lambda p: p['t'])
    t=float(at)
    if t <= points[0]['t']: return float(points[0]['value'])
    for a,b in zip(points, points[1:]):
        if t <= b['t']:
            fraction = max(0.0, min(1.0,(t-a['t'])/max(1e-8, b['t']-a['t'])))
            start,end,u0,u1=a.get('curve_span',(a['value'],b['value'],0.,1.))
            fraction=u0+(u1-u0)*fraction
            mode=a.get('easing','linear')
            if mode == 'ease-in': fraction *= fraction
            elif mode == 'ease-out': fraction = 1-(1-fraction)**2
            elif mode == 'smooth': fraction = fraction*fraction*(3-2*fraction)
            elif mode in EASE_CURVES[5:]:
                fraction=_extended_ease(mode,fraction)
            elif mode == 'bezier':
                u=fraction
                c1=float(a.get('bezier_c1',.1));c2=float(a.get('bezier_c2',.9))
                fraction=3*(1-u)*(1-u)*u*c1+3*(1-u)*u*u*c2+u*u*u
            return float(start)+(float(end)-float(start))*fraction
    return float(points[-1]['value'])


def _extended_ease(mode,u):
    if mode=='smoother':
        return u**3*(10-15*u+6*u*u)
    if mode=='ease-in-out':
        return 2*u*u if u<.5 else 1-2*(1-u)**2
    if mode=='cubic':
        return u**3
    if mode=='exponential':
        return (2**(10*u)-1)/1023
    if mode=='back':
        return 1+2.70158*(u-1)**3+1.70158*(u-1)**2
    if mode=='elastic':
        return 1 if u==1 else 1+math.exp(-7*u)*math.sin((u*3-.25)*2*math.pi)
    if u<4/11:
        return 7.5625*u*u
    if u<8/11:
        return .75+7.5625*(u-6/11)**2
    if u<10/11:
        return .9375+7.5625*(u-9/11)**2
    return .984375+7.5625*(u-10.5/11)**2


def _extended_expression(mode,u):
    if mode=='smoother':
        return f'(pow({u},3)*(10-15*({u})+6*pow({u},2)))'
    if mode=='ease-in-out':
        return f'if(lt({u},.5),2*pow({u},2),1-2*pow(1-({u}),2))'
    if mode=='cubic':
        return f'pow({u},3)'
    if mode=='exponential':
        return f'((pow(2,10*({u}))-1)/1023)'
    if mode=='back':
        return f'(1+2.70158*pow(({u})-1,3)+1.70158*pow(({u})-1,2))'
    if mode=='elastic':
        return f'if(gte({u},1),1,1+exp(-7*({u}))*sin((({u})*3-.25)*2*PI))'
    return (f'if(lt({u},4/11),7.5625*pow({u},2),'
            f'if(lt({u},8/11),.75+7.5625*pow(({u})-6/11,2),'
            f'if(lt({u},10/11),.9375+7.5625*pow(({u})-9/11,2),'
            f'.984375+7.5625*pow(({u})-10.5/11,2))))')


def value_at(clip, field, at):
    return interpolate(clip.keyframes.get(field, []), at, getattr(clip,field))


def put_keyframe(clip, field, at, value=None, easing='linear',
                 bezier_c1=.1,bezier_c2=.9):
    old=_validate(field, clip.keyframes.get(field, []))
    at=max(0.0,min(float(clip.duration),float(at)))
    if value is None: value = interpolate(old, at, getattr(clip,field))
    record={'t': round(at,5), 'value': float(value), 'easing': easing}
    if easing=='bezier':
        record.update(bezier_c1=float(bezier_c1),bezier_c2=float(bezier_c2))
    _validate(field,[record])
    new=[p for p in old if abs(p['t']-at)>1e-4]
    previous=next((point for point in reversed(new) if point['t']<at),None)
    if previous is not None:
        previous.pop('curve_span',None)
    new.append(record)
    clip.keyframes[field]=_validate(field,new)
    return record


def delete_keyframe(clip, field, at, tolerance=.035):
    pts=clip.keyframes.get(field, [])
    new=[p for p in pts if abs(float(p['t'])-at)>tolerance]
    if len(new)==len(pts):return False
    last=next((p for p in reversed(new) if float(p['t'])<at),None)
    if last is not None:
        new=[{k:v for k,v in p.items() if k!='curve_span'} if p is last else p for p in new]
    clip.keyframes[field]=new
    return True


def slice_keyframes(keyframes, start, end):
    """Corta uma curva em [start,end], incluindo valor calculado nas bordas."""
    result={}
    for field, points in keyframes.items():
        if field not in INTERNAL_CURVES or not points: continue
        pts=_validate(field, points)
        times=[start,*(point['t'] for point in pts if start+1e-5<point['t']<end-1e-5)]
        if end-start>1e-5:
            times.append(end)
        segment=[{'t':round(time-start,5),'value':interpolate(pts,time,pts[0]['value']),
                  'easing':'linear'} for time in times]
        from bisect import bisect_right
        original_times=[point['t'] for point in pts]
        for index,(left,right) in enumerate(zip(times,times[1:])):
            edge=bisect_right(original_times,left+1e-5)-1
            if not 0<=edge<len(pts)-1:
                continue
            a,b=pts[edge:edge+2]
            if a['easing']=='linear' and 'curve_span' not in a:
                continue
            width=b['t']-a['t']
            lo,hi=(max(0.,(left-a['t'])/width),min(1.,(right-a['t'])/width))
            if hi<=lo:
                continue
            source_lo,source_hi,u0,u1=a.get('curve_span',(a['value'],b['value'],0.,1.))
            segment[index].update({key:value for key,value in a.items()
                                   if key in ('easing','bezier_c1','bezier_c2')})
            segment[index]['curve_span']=[source_lo,source_hi,
                                          u0+(u1-u0)*lo,u0+(u1-u0)*hi]
        result[field]=_validate(field,segment)
    return result


def retime_keyframes(keyframes, ratio):
    return {field:[{**p,'t':round(float(p['t'])*ratio,5)} for p in pts]
            for field,pts in keyframes.items()}


def ff_expr(clip, field, var='t', time_offset=0.0, value_factor=1.0):
    """Expressão FFmpeg com interpolação por trechos e curvas sem scripts pesados.

    time_offset aplica a janela local de prévia sobre os keyframes originais.
    """
    points=clip.keyframes.get(field, [])
    if not points:return f'{float(getattr(clip,field))*value_factor:.8f}'
    points=_validate(field,points)
    v=lambda p: f'{float(p["value"])*value_factor:.8f}'
    t=lambda p: f'{float(p["t"])-time_offset:.8f}'
    def segment(a,b):
        u=f'max(0,min(1,({var}-{t(a)})/{max(1e-6,b["t"]-a["t"]):.8f}))'
        start,end,u0,u1=a.get('curve_span',(a['value'],b['value'],0.,1.))
        if u0!=0 or u1!=1:
            u=f'({u0:.10f}+{u1-u0:.10f}*({u}))'
        ease=a.get('easing','linear')
        if ease=='ease-in': f=f'({u})*({u})'
        elif ease=='ease-out':f=f'(1-(1-({u}))*(1-({u})))'
        elif ease=='smooth':f=f'({u})*({u})*(3-2*({u}))'
        elif ease in EASE_CURVES[5:]:f=_extended_expression(ease,u)
        elif ease=='bezier':
            c1=float(a.get('bezier_c1',.1));c2=float(a.get('bezier_c2',.9))
            f=f'(3*(1-({u}))*(1-({u}))*({u})*{c1:.8f}+' \
              f'3*(1-({u}))*({u})*({u})*{c2:.8f}+({u})*({u})*({u}))'
        else:f=u
        return f'({start*value_factor:.9f}+({(end-start)*value_factor:.9f})*({f}))'

    def tree(first,last):
        if first==last:
            return segment(points[first],points[first+1])
        middle=(first+last)//2
        return f'if(lt({var},{t(points[middle+1])}),{tree(first,middle)},{tree(middle+1,last)})'

    if len(points)==1:
        return v(points[0])
    body=tree(0,len(points)-2)
    return (f'if(lt({var},{t(points[0])}),{v(points[0])},'
            f'if(lt({var},{t(points[-1])}),{body},{v(points[-1])}))')
