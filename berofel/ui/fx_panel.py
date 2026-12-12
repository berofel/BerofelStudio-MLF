"""Qt library and reversible clip stack for Berofel FX."""
from copy import deepcopy
import json
import unicodedata

from PySide6.QtCore import QCoreApplication, QMimeData, QSettings, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from berofel.core.fx import REGISTRY, applies_to, intensity_expression, parameters
from berofel.core.editing import TRANSITION_MIME
from berofel.services.autofx import STYLES

FX_MIME = 'application/x-berofel-fx'
USER_ROLE = Qt.ItemDataRole.UserRole
CATEGORIES = {
    'transition':'Transições', 'video':'Efeitos de vídeo', 'animation':'Animações',
    'color':'Colorização', 'audio':'Áudio', 'sound':'Sons procedurais', 'auto':'Presets automáticos',
    'time':'Tempo',
}
SOUNDS={'whoosh':'Whoosh','impact':'Impacto','riser':'Riser'}
TIME={'freeze':'Congelar imagem no cursor','reverse':'Reprodução reversa','ramp':'Rampa de velocidade',
      'slow':'Câmera lenta 0,5×','timelapse':'Time lapse 2×','timelapse_fast':'Time lapse 4×'}


def search_text(text):
    return ''.join(char for char in unicodedata.normalize('NFD',text.casefold())
                   if not unicodedata.combining(char))


def display_name(token):
    preset=REGISTRY.get(token)
    if preset:
        return QCoreApplication.translate('BerofelFX',preset.name)
    if token.startswith('auto:'):
        return STYLES[token[5:]][0]
    if token.startswith('sound:'):
        return SOUNDS[token[6:]]
    if token.startswith('time:'):
        return TIME[token[5:]]
    if token.startswith('audio:'):
        return {'crossfade':'Crossfade entre dois áudios','j_cut':'J-Cut de áudio',
                'l_cut':'L-Cut de áudio'}.get(token[6:],token)
    return token


class EffectList(QListWidget):
    def startDrag(self, _actions):
        item=self.currentItem()
        token=item.data(USER_ROLE) if item else ''
        preset=REGISTRY.get(token)
        if preset is None:
            return
        mime=QMimeData()
        mime.setData(TRANSITION_MIME if preset.category=='transition' else FX_MIME,token.encode('ascii'))
        drag=QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


class FxLibrary(QWidget):
    requested=Signal(str)
    preview_requested=Signal(str)

    def __init__(self,parent=None):
        super().__init__(parent)
        self.settings=QSettings(QSettings.Format.IniFormat,QSettings.Scope.UserScope,'BerofelStudio','FX')
        self.favorites=self._read('favorites',[])
        self.recent=self._read('recent',[])
        self.custom=self._read('custom',{})
        layout=QVBoxLayout(self)
        layout.setContentsMargins(8,8,8,8)
        layout.addWidget(QLabel('BEROFEL FX'))
        self.search=QLineEdit()
        self.search.setPlaceholderText('Buscar efeitos…')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.reload)
        layout.addWidget(self.search)
        self.category=QComboBox()
        for key,title in (('all','Tudo'),('favorites','Favoritos'),('recent','Recentes'),
                          *CATEGORIES.items(),('custom','Meus presets')):
            self.category.addItem(title,key)
        self.category.currentIndexChanged.connect(self.reload)
        layout.addWidget(self.category)
        self.items=EffectList()
        self.items.setDragEnabled(True)
        self.items.itemDoubleClicked.connect(lambda item:self.requested.emit(item.data(USER_ROLE)))
        layout.addWidget(self.items,1)
        self.detail=QLabel()
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.items.currentItemChanged.connect(self._detail)
        actions=QHBoxLayout()
        for title,callback in (('Aplicar',self.apply_current),('Prévia',self.preview_current),
                               ('★',self.toggle_favorite)):
            button=QPushButton(title)
            button.clicked.connect(callback)
            actions.addWidget(button)
        layout.addLayout(actions)
        self.vulkan=QCheckBox('Vulkan experimental')
        self.vulkan.setToolTip('Disponível para inversões horizontal e vertical após teste de equivalência.')
        layout.addWidget(self.vulkan)
        self._icons={key:self._icon(key) for key in CATEGORIES}
        self.reload()

    def _read(self,key,default):
        try:
            value=json.loads(self.settings.value(key,'',str))
            return value if type(value) is type(default) else default
        except ValueError:
            return default

    def _save(self,key,value):
        self.settings.setValue(key,json.dumps(value,ensure_ascii=False,allow_nan=False))

    @staticmethod
    def _icon(category):
        hue={'transition':22,'video':192,'animation':275,'color':325,'audio':125,'sound':95,'auto':45}.get(category,210)
        pixmap=QPixmap(32,22)
        pixmap.fill(QColor.fromHsv(hue,125,68))
        painter=QPainter(pixmap)
        painter.setPen(QColor.fromHsv(hue,100,238))
        for index in range(5):
            x=6+index*5
            rise=(5,10,6,14,8)[(index+hue)%5]
            painter.drawLine(x,11-rise//2,x,11+rise//2)
        painter.end()
        return QIcon(pixmap)

    def reload(self,*_args):
        current=self.current_token()
        self.items.clear()
        category=self.category.currentData()
        search=search_text(self.search.text()).strip()
        tokens={token:(display_name(token),preset.category) for token,preset in REGISTRY.items()}
        tokens.update({f'auto:{key}':(values[0],'auto') for key,values in STYLES.items()})
        tokens.update({f'sound:{key}':(name,'sound') for key,name in SOUNDS.items()})
        tokens.update({f'time:{key}':(name,'time') for key,name in TIME.items()})
        for operation in ('crossfade','j_cut','l_cut'):
            token='audio:'+operation
            tokens[token]=(display_name(token),'audio')
        tokens.update({f'custom:{key}':(key,'custom') for key in self.custom})
        ids=self.favorites if category=='favorites' else self.recent if category=='recent' else tokens
        for token in ids:
            if token not in tokens:
                continue
            title,kind=tokens[token]
            if category not in ('all','favorites','recent',kind):
                continue
            if search not in search_text(title+' '+CATEGORIES.get(kind,'')):
                continue
            item=QListWidgetItem(('★ ' if token in self.favorites else '')+title)
            if kind in self._icons:
                item.setIcon(self._icons[kind])
            item.setData(USER_ROLE,token)
            self.items.addItem(item)
            if token==current:
                self.items.setCurrentItem(item)
        if not self.items.currentItem() and self.items.count():
            self.items.setCurrentRow(0)

    def current_token(self):
        item=self.items.currentItem()
        return item.data(USER_ROLE) if item else ''

    def _detail(self,item,_previous):
        token=item.data(USER_ROLE) if item else ''
        preset=REGISTRY.get(token)
        text=''
        if preset:
            instructions=preset.description or 'Arraste ao clipe ou aplique à seleção.'
            text=f'{instructions} Custo {preset.cost.lower()}.'
        elif token:
            text='Aplicar às mídias selecionadas.' if not token.startswith('sound:') else 'Gerar e inserir um WAV original.'
        self.detail.setText(text)

    def apply_current(self):
        token=self.current_token()
        if token:
            self.requested.emit(token)

    def preview_current(self):
        token=self.current_token()
        if token in REGISTRY and REGISTRY[token].category!='audio':
            self.preview_requested.emit(token)
        elif token:
            QMessageBox.information(self,'Prévia FX','Aplique este item e use a prévia manual da timeline.')

    def remember(self,token):
        self.recent=[token,*[value for value in self.recent if value!=token]][:30]
        self._save('recent',self.recent)
        if self.category.currentData()=='recent':
            self.reload()

    def toggle_favorite(self):
        token=self.current_token()
        if not token:
            return
        self.favorites=([value for value in self.favorites if value!=token]
                        if token in self.favorites else [token,*self.favorites])
        self._save('favorites',self.favorites)
        self.reload()

    def save_stack(self,records):
        name,ok=QInputDialog.getText(self,'Preset FX','Nome da combinação')
        name=name.strip()[:80]
        if not ok or not name:
            return
        if name in self.custom and QMessageBox.question(self,'Preset FX','Substituir a combinação existente?')!=QMessageBox.StandardButton.Yes:
            return
        self.custom[name]=deepcopy(records)
        self._save('custom',self.custom)
        self.category.setCurrentIndex(self.category.findData('custom'))
        self.reload()


class FxStack(QWidget):
    requested=Signal(str,int)

    def __init__(self,parent=None):
        super().__init__(parent)
        self.items=QListWidget()
        self.items.itemDoubleClicked.connect(lambda _:self._emit('edit'))
        layout=QVBoxLayout(self)
        self.heading=QLabel()
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        layout.addWidget(self.items,1)
        for row in (
            (('Parâmetros','edit'),('Ativar / desativar','toggle')),
            (('Subir','up'),('Descer','down'),('Duplicar','duplicate')),
            (('Remover','remove'),('Restaurar','reset')),
            (('Copiar','copy'),('Colar','paste')),
            (('Salvar combinação','save'),('Remover transição','transition_remove')),
        ):
            buttons=QHBoxLayout()
            for label,token in row:
                button=QPushButton(label)
                button.clicked.connect(lambda _checked=False,key=token:self._emit(key))
                buttons.addWidget(button)
            layout.addLayout(buttons)

    def set_context(self,clips):
        index=self.items.currentRow()
        self.items.clear()
        clip=clips[0] if len(clips)==1 else None
        if clip is None:
            self.heading.setText('Selecione um clipe para editar a pilha.' if not clips else
                                 f'{len(clips)} clipes selecionados. Use Colar para aplicar uma pilha em lote.')
            return
        caption=clip.title or 'Clipe selecionado'
        if clip.placed_transition:
            caption+=' · '+display_name(clip.placed_transition['style'])
        self.heading.setText(caption)
        for record in clip.fx:
            name=display_name(record.get('preset',''))
            prefix='● ' if record.get('enabled',True) else '○ '
            self.items.addItem(prefix+name)
        if self.items.count():
            self.items.setCurrentRow(max(0,min(index,self.items.count()-1)))

    def _emit(self,action):
        self.requested.emit(action,self.items.currentRow())


def edit_effect(parent,clip,record):
    preset=REGISTRY[record['preset']]
    dialog=QDialog(parent)
    dialog.setWindowTitle(display_name(preset.id))
    layout=QFormLayout(dialog)
    current=parameters(preset,record)
    controls={}
    for key,spec in preset.parameters.items():
        control=QDoubleSpinBox()
        control.setRange(spec.low,spec.high)
        control.setDecimals(2)
        control.setValue(current[key])
        layout.addRow(spec.label,control)
        controls[key]=control
    editor=None
    if preset.category=='color':
        limit=(record['end']-record['anchor'])/clip.speed
        editor=QPlainTextEdit()
        editor.setPlaceholderText('0 0 smooth\n1.6 100 linear')
        editor.setPlainText('\n'.join(f"{point['t']:g} {point['value']:g} {point.get('easing','linear')}"
                                     for point in record.get('intensity_keyframes',[])))
        hint=QLabel(f'Uma linha por ponto: segundo (0–{limit:g}), intensidade (0–100), curva.')
        hint.setWordWrap(True)
        layout.addRow(hint)
        layout.addRow('Keyframes',editor)
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addRow(buttons)
    while dialog.exec():
        replacement={**record,'params':{key:control.value() for key,control in controls.items()}}
        try:
            if editor is not None:
                keyframes=[]
                for line in editor.toPlainText().splitlines():
                    if not line.strip():
                        continue
                    time,value,*curves=line.split()
                    time=float(time)
                    if not 0<=time<=limit or len(curves)>1:
                        raise ValueError('Use tempos dentro do bloco e uma curva por linha.')
                    keyframes.append({'t':time,'value':float(value),'easing':curves[0] if curves else 'linear'})
                replacement['intensity_keyframes']=keyframes
                intensity_expression(preset,replacement,'T')
            return replacement
        except (TypeError,ValueError) as exc:
            QMessageBox.warning(dialog,'Keyframes inválidos',str(exc))
    return None


def make_portable(clip):
    records=[]
    for record in clip.fx:
        if record.get('preset') not in REGISTRY:
            continue
        copy=deepcopy(record)
        copy['relative_anchor']=(record['anchor']-clip.start)/(clip.end-clip.start)
        copy['relative_end']=(record['end']-clip.start)/(clip.end-clip.start)
        copy['relative_duration']=clip.duration
        records.append(copy)
    return records


def paste_stack(clip,records):
    from berofel.core.fx import new_effect
    result=[]
    for record in records:
        preset=REGISTRY.get(record.get('preset'))
        if preset is None or not applies_to(preset,clip):
            continue
        item=new_effect(clip,preset.id,record.get('params'))
        span=clip.end-clip.start
        if 'relative_anchor' in record:
            item.update(anchor=clip.start+span*float(record['relative_anchor']),
                        end=clip.start+span*float(record['relative_end']))
        points=deepcopy(record.get('intensity_keyframes',[]))
        if points:
            ratio=clip.duration/float(record.get('relative_duration',clip.duration))
            for point in points:
                point['t']*=ratio
            item['intensity_keyframes']=points
            intensity_expression(preset,item,'T')
        item['enabled']=bool(record.get('enabled',True))
        if preset.operation=='lut':
            from berofel.services.fx_lut import parse_cube
            parse_cube(record.get('lut_path',''))
            item['lut_path']=record['lut_path']
        if record.get('trigger')=='autofx':
            item['trigger']='autofx'
        result.append(item)
    return result
