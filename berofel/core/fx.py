"""Catálogo e estado serializável dos efeitos locais."""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from uuid import uuid4

from .motion import _validate, ff_expr

VERSION = 1


@dataclass(frozen=True)
class Parameter:
    label: str
    default: float
    low: float
    high: float


@dataclass(frozen=True)
class Preset:
    id: str
    name: str
    category: str
    operation: str
    values: tuple
    filters: tuple[str, ...] = ()
    cost: str = 'Baixo'
    description: str = ''
    version: int = VERSION
    backend: str = 'FFmpeg (CPU)'
    preview: str = 'Compositor da timeline'

    @property
    def parameters(self):
        result = {'intensity': Parameter('Intensidade (%)', 100, 0, 100)}
        if self.category == 'animation':
            result.update(duration=Parameter('Duração (s)', .5, .04, 30))
        if self.operation in ('fadein', 'fadeout', 'crossin', 'crossout'):
            result.update(duration=Parameter('Duração (s)', .5, .02, 30))
        if self.operation in ('highpass', 'lowpass', 'telephone', 'radio'):
            low, high = (20, 5000) if self.operation != 'lowpass' else (200, 18000)
            result.update(frequency=Parameter('Frequência (Hz)', self.values[0], low, high))
        if (self.category=='animation' and self.values[0] in ('kenburns','scale')
                or self.operation=='geometry' and self.values[0]=='scale'):
            result.update(anchor_x=Parameter('Âncora X (%)',50,0,100),
                          anchor_y=Parameter('Âncora Y (%)',50,0,100))
        return result

    @property
    def animated(self):
        return self.category in ('animation', 'color')


_TRANSITIONS = {
    'fade':'Dissolvência', 'fadeblack':'Fade para preto', 'fadewhite':'Fade para branco',
    'fadefast':'Dissolvência rápida', 'fadeslow':'Dissolvência lenta',
    'fadegrays':'Fade em cinza', 'dissolve':'Dissolvência granulada',
    'wipeleft':'Varredura à esquerda', 'wiperight':'Varredura à direita',
    'wipeup':'Varredura acima', 'wipedown':'Varredura abaixo',
    'slideleft':'Deslizar à esquerda', 'slideright':'Deslizar à direita',
    'slideup':'Deslizar acima', 'slidedown':'Deslizar abaixo',
    'smoothleft':'Revelar suave à esquerda', 'smoothright':'Revelar suave à direita',
    'smoothup':'Revelar suave acima', 'smoothdown':'Revelar suave abaixo',
    'circleopen':'Íris circular abrir', 'circleclose':'Íris circular fechar',
    'circlecrop':'Círculo sobre preto', 'rectcrop':'Retângulo sobre preto',
    'radial':'Relógio radial', 'pixelize':'Mosaico', 'hblur':'Desfoque horizontal',
    'zoomin':'Aproximação', 'squeezeh':'Compressão horizontal', 'squeezev':'Compressão vertical',
    'coverleft':'Cobrir à esquerda', 'coverright':'Cobrir à direita',
    'coverup':'Cobrir acima', 'coverdown':'Cobrir abaixo',
    'revealleft':'Descobrir à esquerda', 'revealright':'Descobrir à direita',
    'revealup':'Descobrir acima', 'revealdown':'Descobrir abaixo',
    'diagtl':'Diagonal superior esquerda', 'diagtr':'Diagonal superior direita',
    'diagbl':'Diagonal inferior esquerda', 'diagbr':'Diagonal inferior direita',
    'wipetl':'Varredura do canto superior esquerdo', 'wipetr':'Varredura do canto superior direito',
    'wipebl':'Varredura do canto inferior esquerdo', 'wipebr':'Varredura do canto inferior direito',
    'vuwind':'Persiana vertical ascendente', 'vdwind':'Persiana vertical descendente',
    'hlwind':'Persiana horizontal esquerda', 'hrwind':'Persiana horizontal direita',
    'vertopen':'Cortina vertical abrir', 'vertclose':'Cortina vertical fechar',
    'horzopen':'Cortina horizontal abrir', 'horzclose':'Cortina horizontal fechar',
    'distance':'Por diferença de cor', 'cut':'Corte seco',
}

# Valores de autoria do Berofel Studio. Nomes de operação e argumentos fixos
# pertencem ao aplicativo, nunca ao JSON de um projeto ou preset importado.
_VIDEO = (
    ('soft_blur','Desfoque suave','gblur',(2.5,),('gblur',)),
    ('diffusion','Difusão de lente','gblur',(10,),('gblur',)),
    ('box_blur','Desfoque por caixa','boxblur',(9,),('boxblur',)),
    ('detail','Nitidez de detalhe','unsharp',(1.0,),('unsharp',)),
    ('soft_focus','Foco suave','unsharp',(-.6,),('unsharp',)),
    ('vignette','Vinheta escura','vignette',(.48,),('vignette',)),
    ('grain','Grão monocromático','noise',(13,),('noise',)),
    ('rgb_split','Separação RGB','rgbashift',(4, -4),('rgbashift',)),
    ('chromatic','Aberração vertical','rgbashift',(0, 0, 3),('rgbashift',)),
    ('invert','Negativo','negate',(),('negate',)),
    ('solarize','Solarização','solarize',(),('lutrgb',)),
    ('posterize','Posterização','posterize',(),('lutrgb',)),
    ('scanlines','Linhas de varredura','scanlines',(),('geq',)),
    ('mirror','Espelho horizontal','hflip',(),('hflip',)),
    ('flip','Espelho vertical','vflip',(),('vflip',)),
    ('pixelate','Pixelização','pixelize',(32,),('pixelize',)),
    ('frame','Contorno discreto','border',('white',.012),('drawbox',)),
    ('letterbox','Barras cinematográficas','letterbox',(),('drawbox',)),
    ('center_light','Luz central','vignette',(-.45,),('vignette',)),
    ('glow','Brilho difuso','glow',(),('split','gblur','blend')),
    ('bloom','Bloom de altas luzes','bloom',(),('split','gblur','lutrgb','blend')),
    ('lens_barrel','Lente barril','lenscorrection',(.17,),('lenscorrection',)),
    ('lens_pincushion','Lente almofada','lenscorrection',(-.15,),('lenscorrection',)),
    ('digital_glitch','Falha de linhas RGB','glitch',(),('rgbashift','geq')),
    ('rolling_vhs','VHS estático','vhs',(),('rgbashift','noise','gblur')),
    ('punch_hold','Aproximação fixa','geometry',('scale',.15),()),
    ('pip','Janela sobreposta','geometry',('pip',.62),()),
    ('panorama','Enquadramento lateral','geometry',('pan',.12),()),
    ('diagonal','Inclinação de câmera','geometry',('rotation',8),('rotate',)),
    ('ghost','Transparência','opacity',(.5,),()),
    ('circle_mask','Máscara circular','mask',('circle',),('geq',)),
    ('rect_mask','Máscara retangular','mask',('rect',),('geq',)),
    ('soft_mask','Máscara elíptica suave','mask',('soft',),('geq',)),
    ('luma_mask','Máscara por luminância','mask',('luma',),('geq',)),
    ('profile_frame','Moldura de filme','border',('black',.075),('drawbox',)),
    ('edge','Relevo','edge',(),('convolution',)),
)

_ANIMATIONS = (
    ('enter_left','Entrada pela esquerda','in','x',-.9,'smooth'),
    ('enter_right','Entrada pela direita','in','x',.9,'smooth'),
    ('enter_top','Entrada por cima','in','y',-.9,'out'),
    ('enter_bottom','Entrada por baixo','in','y',.9,'out'),
    ('enter_zoom','Zoom de entrada','in','scale',-.45,'back'),
    ('enter_push','Aproximação de impacto','in','scale',.28,'out'),
    ('enter_spin','Giro de entrada','in','rotation',-100,'smooth'),
    ('enter_fade','Aparecer','in','opacity',-1.,'linear'),
    ('enter_bounce','Entrada com rebote','in','y',-.34,'bounce'),
    ('exit_left','Saída à esquerda','out','x',-.9,'smooth'),
    ('exit_right','Saída à direita','out','x',.9,'smooth'),
    ('exit_top','Saída por cima','out','y',-.9,'in'),
    ('exit_bottom','Saída por baixo','out','y',.9,'in'),
    ('exit_zoom','Recolher','out','scale',-.55,'smooth'),
    ('exit_spin','Giro de saída','out','rotation',90,'smooth'),
    ('exit_fade','Desaparecer','out','opacity',-1.,'linear'),
    ('loop_float','Flutuação vertical','loop','y',.035,'sine'),
    ('loop_pan','Balanço horizontal','loop','x',.04,'sine'),
    ('loop_pulse','Pulsação de escala','loop','scale',.075,'pulse'),
    ('loop_sway','Balanço de rotação','loop','rotation',5,'sine'),
    ('loop_shake','Tremor de câmera','loop','x',.017,'shake'),
    ('full_zoom_in','Zoom progressivo','full','scale',.19,'smoother'),
    ('full_zoom_out','Recuo progressivo','full-reverse','scale',.24,'smooth'),
    ('full_pan','Panorâmica lenta','full','x',.17,'linear'),
    ('full_tilt','Inclinação gradual','full','rotation',12,'smooth'),
    ('full_kenburns','Ken Burns','full','kenburns',.22,'smoother'),
    ('hit','Zoom de ênfase','in','scale',.13,'elastic'),
)

# Brilho, contraste, saturação, gamma e sombras/altas luzes RGB.
_COLOR = (
    ('warm','Cinematográfico quente',.018,1.08,.94,1.03,.07,.02,-.07),
    ('cold','Cinematográfico frio',-.014,1.12,.89,1.,-.08,0,.10),
    ('teal','Teal and Orange',.004,1.14,1.10,.96,.11,.027,-.11),
    ('retro','Filme retrô',.025,.89,.76,1.08,.05,.01,-.035),
    ('mono','Preto e branco',.01,1.12,0,1.,0,0,0),
    ('sepia','Sépia',.009,1.02,0,1.08,.14,.07,-.14),
    ('documentary','Documentário',-.007,1.05,.88,1.,.01,0,-.013),
    ('contrast','Alto contraste',.002,1.31,1.02,.96,0,0,0),
    ('flat','Baixo contraste',.008,.79,.91,1.,0,0,0),
    ('pastel','Cores pastéis',.04,.85,.67,1.13,.045,.01,.025),
    ('vibrant','Cores vibrantes',.014,1.07,1.46,1.02,0,0,0),
    ('mute','Desaturado',0.,1.01,.45,1.,0,0,0),
    ('night','Noturno',-.089,1.15,.60,.87,-.07,.006,.14),
    ('sunny','Ensolarado',.053,1.05,1.23,1.12,.06,.025,-.08),
    ('drama','Dramático',-.037,1.26,.77,.83,.02,-.02,-.035),
    ('mist','Atmosférico',.055,.78,.8,1.14,-.031,.02,.058),
    ('vintage','Vintage',.014,.91,.57,1.02,.081,.033,-.027),
    ('analog','VHS de cor',-.011,1.16,1.36,1.03,.045,-.057,.016),
    ('silver','Prata de alto contraste',.016,1.22,.16,.94,-.037,.02,.045),
    ('natural','Natural suave',.008,1.02,1.04,1.015,0,0,0),
)
_AUDIO = (
    ('fadein','Fade in','fadein',(),('afade',)),
    ('fadeout','Fade out','fadeout',(),('afade',)),
    ('crossin','Entrada de potência constante','crossin',(),('afade',)),
    ('crossout','Saída de potência constante','crossout',(),('afade',)),
    ('echo','Eco curto','echo',(135,.38),('aecho',)),
    ('tape_echo','Eco espaçado','echo',(320,.5),('aecho',)),
    ('room','Reverberação de sala','room',(),('aecho',)),
    ('compress','Compressor suave','compress',(.20,2.),('acompressor',)),
    ('dialogue','Compressor para diálogo','compress',(.125,3.5),('acompressor',)),
    ('limit','Limitador de pico','limit',(),('alimiter',)),
    ('bass','Graves presentes','bass',(4,),('bass',)),
    ('treble','Realce de presença','treble',(3,),('treble',)),
    ('mids','Equalização de médios','mids',(-4,),('equalizer',)),
    ('highpass','Passa-altas','highpass',(110,),('highpass',)),
    ('lowpass','Passa-baixas','lowpass',(3900,),('lowpass',)),
    ('telephone','Telefone','telephone',(320,),('highpass','lowpass')),
    ('radio','Rádio de fala','radio',(480,),('highpass','lowpass','acompressor')),
    ('mono','Centralizar em mono','mono',(),('pan',)),
)


def _catalog():
    for token, name, op, values, requirements in _VIDEO:
        yield Preset(f'berofel.video.{token}', name, 'video', op, values, requirements,
                     'Médio' if op in ('gblur','glow','bloom','mask','edge','scanlines','glitch') else 'Baixo',
                     'Ajuste o efeito na pilha do clipe.')
    for token, name, stage, field, amount, easing in _ANIMATIONS:
        yield Preset(f'berofel.animation.{token}', name, 'animation', stage,
                     (field, amount, easing),
                     ('fade',) if field == 'opacity' else ('rotate',) if field == 'rotation' else ())
    for token, name, *values in _COLOR:
        yield Preset(f'berofel.color.{token}', name, 'color', 'grade', tuple(values), ('eq','colorbalance'))
    yield Preset('berofel.color.lut3d','LUT .cube','color','lut',(),('lut3d',),'Médio',
                 'Selecione uma tabela 3D .cube local para o clipe.')
    for token, name, op, values, requirements in _AUDIO:
        yield Preset(f'berofel.audio.{token}', name, 'audio', op, values, requirements)
    for token, name in _TRANSITIONS.items():
        yield Preset(f'berofel.transition.{token}', name, 'transition', token, (),
                     () if token == 'cut' else ('xfade','tpad'), 'Médio',
                     'Usa o último quadro já editado do bloco anterior, sem mover a timeline.')


REGISTRY = {preset.id: preset for preset in _catalog()}


def new_effect(clip, preset_id, params=None):
    preset = REGISTRY[preset_id]
    if not applies_to(preset, clip):
        raise ValueError('O efeito e o tipo de bloco são incompatíveis.')
    record = {'id': uuid4().hex, 'preset':preset.id, 'version': preset.version,
              'enabled':True, 'anchor':clip.start, 'end':clip.end,
              'params':dict(params or {})}
    parameters(preset, record)
    return record


def applies_to(preset, clip):
    if preset.category == 'audio':
        return clip.kind in ('audio','video') and clip.include_audio
    return preset.category != 'transition' and clip.kind in ('video','image','text')


def parameters(preset, record):
    supplied = record.get('params', {})
    result = {}
    for name, spec in preset.parameters.items():
        value = float(supplied.get(name, spec.default))
        if not isfinite(value) or not spec.low <= value <= spec.high:
            raise ValueError(f'{preset.name}: valor fora da faixa para {spec.label}.')
        result[name] = value
    return result


def active_effects(clip):
    for record in clip.fx:
        preset = REGISTRY.get(record.get('preset'))
        if (preset and record.get('version') == preset.version and applies_to(preset, clip)
                and record.get('enabled', True)):
            yield preset, record, parameters(preset, record)


def phase(clip, record):
    anchor, end = float(record.get('anchor', clip.start)), float(record.get('end', clip.end))
    if not isfinite(anchor) or not isfinite(end) or end <= anchor:
        raise ValueError('Janela do efeito inválida.')
    offset=end-clip.end if getattr(clip,'reverse_time',False) else clip.start-anchor
    return offset/clip.speed, (end-anchor)/clip.speed


def intensity_expression(preset, record, var):
    points = record.get('intensity_keyframes', [])
    default = parameters(preset, record)['intensity']
    if not points:
        return f'{default/100:.8f}'
    if preset.category != 'color':
        raise ValueError('Este efeito aceita apenas uma intensidade fixa.')
    validated = _validate('volume', points)
    if len(validated)>80 or any(not 0 <= p['value'] <= 100 for p in validated):
        raise ValueError('Keyframes de intensidade inválidos.')
    from types import SimpleNamespace
    clip = SimpleNamespace(volume=default,keyframes={'volume':validated})
    return ff_expr(clip, 'volume', var=var, value_factor=.01)
