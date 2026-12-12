"""Controles do Diretor por Voz junto aos painéis da timeline."""
from pathlib import Path
from tempfile import TemporaryDirectory
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QInputDialog, QLabel, QLineEdit,
    QListWidget, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from berofel.core.project import new_id
from berofel.core.editing import TRANSITION_STYLES
from berofel.services.bce.visual_events import Span
from berofel.services.caption_styles import CAPTION_PRESETS
from berofel.services.bce.voice_director import EDIT_KINDS, approve, mark_manual
from berofel.services.director_timeline import (DIRECTOR_MIME, import_asset, load_presets,
    TIMELINE_ANCHOR, adjust_director_protection, occurrence_timeline_span, preset_from_record, refresh_saved_proposal,
    restore_director_discard, save_presets, saved_occurrences, template_actions)
from .library_panel import TransitionButton


KINDS = {'Marcador':'marcador','Proteger intervalo':'proteger','Dividir':'corte',
         'Remover intervalo':'remover','Time lapse':'velocidade','Transição':'transicao',
         'Imagem':'imagem','Vídeo / overlay':'video','Efeito de mídia':'efeito','Música':'musica','Som':'som',
         'Legenda':'legenda','Estilo de legenda':'estilo_legenda','Animar legendas':'animacao',
         'Silenciar fala do comando':'ocultar_comando'}
MEDIA_KINDS={'imagem','video','efeito','musica','som'}


def _configure_edit(parent,action):
    dialog=QDialog(parent)
    dialog.setWindowTitle('Posição da edição no trecho')
    form=QFormLayout(dialog)
    start=QDoubleSpinBox()
    start.setDecimals(3)
    start.setRange(0,86400)
    start.setSuffix(' s')
    start.setValue(action.get('edit_start_ms',0)/1000)
    form.addRow('Início relativo',start)
    end=None
    if action['kind']!='corte':
        end=QDoubleSpinBox()
        end.setDecimals(3)
        end.setRange(0,86400)
        end.setSpecialValueText('Fim do trecho')
        end.setSuffix(' s')
        end.setValue((action.get('edit_end_ms') or 0)/1000)
        form.addRow('Fim relativo',end)
    close=QCheckBox('Fechar a lacuna nas faixas sincronizadas')
    if action['kind']=='remover':
        close.setChecked(action.get('close_gap') is not False)
        form.addRow(close)
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    if dialog.exec()!=QDialog.DialogCode.Accepted:
        return None
    if end and end.value() and end.value()<=start.value():
        QMessageBox.warning(parent,'Posição da edição','O fim relativo deve ficar depois do início.')
        return None
    action['edit_start_ms']=round(start.value()*1000)
    action['edit_end_ms']=round(end.value()*1000) if end and end.value() else None
    if action['kind']=='remover':
        action['close_gap']=close.isChecked()
    return action


def _choose_target_track(parent, action, tracks):
    origin='Destino automático do editor'
    names=[track.name for track in tracks if track.name and not track.locked]
    options=[origin,*dict.fromkeys(names)]
    current=action.get('target_track_name')
    chosen,ok=QInputDialog.getItem(parent,'Faixa de destino','Faixa',options,
                                    options.index(current) if current in options else 0,False)
    if not ok:return None
    action['target_track_name']='' if chosen==origin else chosen
    return action


class DirectorPanel(QScrollArea):
    def __init__(self, window):
        super().__init__(window)
        self.editor=window
        self.setWidgetResizable(True)
        body=QWidget()
        layout=QVBoxLayout(body)
        self.search=QLineEdit()
        self.search.setPlaceholderText('Buscar preset')
        self.search.textChanged.connect(self.reload)
        layout.addWidget(self.search)
        self.only_favorites=QCheckBox('Só favoritos')
        self.only_favorites.toggled.connect(self.reload)
        layout.addWidget(self.only_favorites)
        self.presets=QComboBox()
        layout.addWidget(self.presets)
        self.drag=TransitionButton('Arrastar preset à timeline','',DIRECTOR_MIME)
        self.drag.clicked.connect(self.apply_manual)
        self.presets.currentIndexChanged.connect(self._sync_drag)
        layout.addWidget(self.drag)
        for label,handler in (
                ('Novo preset',lambda:self.edit_preset()),
                ('Editar preset',lambda:self.edit_preset(self.presets.currentData())),
                ('Duplicar preset',lambda:self.edit_preset(self.presets.currentData(),duplicate=True)),
                ('Salvar seleção como preset',self.save_selection),
                ('Marcar ou desmarcar favorito',self.toggle_favorite),
                ('Aplicar à seleção',self.apply_manual),
                ('Detectar comandos na seleção',self.detect),
                ('Ocorrências do projeto',self.open_occurrences)):
            button=QPushButton(label)
            button.clicked.connect(handler)
            layout.addWidget(button)
        self.info=QLabel('Selecione um bloco da gravação e revise as ações antes de aplicar.')
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        layout.addStretch()
        self.setWidget(body)
        self.reload()

    def reload(self):
        try:
            self.records=load_presets()
        except (OSError,ValueError,KeyError) as exc:
            self.records={}
            self.info.setText(str(exc))
        current=self.presets.currentData()
        self.presets.clear()
        ordered=sorted(self.records.items(),key=lambda item:(
            not item[1].get('favorite',False),item[1].get('category','').casefold(),
            item[1]['name'].casefold()))
        for key,record in ordered:
            label=' · '.join(filter(None,(record.get('category'),record['name'])))
            if self.only_favorites.isChecked() and not record.get('favorite'):
                continue
            if self.search.text().casefold() in label.casefold():
                self.presets.addItem(('★ ' if record.get('favorite') else '')+label,key)
        index=self.presets.findData(current)
        if index>=0:self.presets.setCurrentIndex(index)
        self._sync_drag()

    def _sync_drag(self,*_):
        self.drag.style_id=self.presets.currentData() or ''
        self.drag.setEnabled(bool(self.drag.style_id))

    def save_selection(self):
        project=self.editor.project
        clips=[project.clip(key) for key in self.editor.selected_ids]
        clips=[clip for clip in clips if clip]
        if not clips:
            self.info.setText('Selecione os clipes e legendas para guardar no preset.')
            return
        name,ok=QInputDialog.getText(self,'Salvar seleção como preset','Nome')
        if not ok or not name.strip():return
        try:
            actions=list(template_actions(clips,project))
            if not actions:raise ValueError('A seleção não tem clipes compatíveis.')
            key=new_id()
            records={**self.records,key:{'name':name.strip(),'preset':{'version':1,'phrases':[],
                       'actions':actions}}}
            save_presets(records)
            self.reload()
            self.presets.setCurrentIndex(self.presets.findData(key))
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,'Salvar seleção',str(exc))

    def apply_manual(self):
        key=self.presets.currentData()
        if key:
            self.editor.review_director_manual(key,self.records[key])

    def toggle_favorite(self):
        key=self.presets.currentData()
        if not key:return
        record=self.records[key]
        records={**self.records,key:{**record,'favorite':not record.get('favorite',False)}}
        try:
            save_presets(records)
            self.reload()
        except OSError as exc:
            QMessageBox.warning(self,'Favoritos',str(exc))

    def detect(self):
        if self.records:
            self.editor.detect_director_commands(self.records)

    def open_occurrences(self):
        dialog=QDialog(self)
        dialog.setWindowTitle('Ocorrências do projeto')
        dialog.resize(570,405)
        layout=QVBoxLayout(dialog)
        rows=QListWidget()
        layout.addWidget(rows)
        detail=QLabel()
        detail.setWordWrap(True)
        layout.addWidget(detail)
        states={'em_revisao':'Em revisão','aprovado':'Aprovada','aplicado':'Aplicada',
                'ajustado':'Ajustada','descartado':'Descartada'}
        actions={}
        items=()
        review_key=None

        def selected():
            index=rows.currentRow()
            return items[index] if 0<=index<len(items) else None

        def details():
            item=selected()
            detail.setText(item.proposal.note if item else 'O projeto ainda não possui ocorrências.')
            state=item.state if item else ''
            for button,allowed in actions.values():
                button.setEnabled(item is not None and (not allowed or state in allowed))

        def list_items():
            nonlocal items
            index=rows.currentRow()
            items=saved_occurrences(self.editor.project)
            rows.clear()
            for item in items:
                proposal=item.proposal
                name=self.records.get(proposal.preset_id,{}).get('name','Preset do projeto')
                span=item.protection or proposal.interval
                rows.addItem(f'{states[item.state]} · {name} · {span.start_ms/1000:.3f}'
                             f'–{span.end_ms/1000:.3f} s')
            if items:
                rows.setCurrentRow(max(0,min(index,len(items)-1)))
            details()

        def commit(result):
            self.editor.snapshot()
            self.editor.project=result
            self.editor.refresh(self.editor.selected_ids)
            list_items()

        def show(item):
            start,_=occurrence_timeline_span(self.editor.project,item)
            self.editor.seek_to(start,allow_beyond=True)

        def set_interval(item):
            span=item.protection or item.proposal.interval
            axis=('na timeline' if item.proposal.anchor.clip_id==TIMELINE_ANCHOR or
                  item.proposal.selected_junction is not None else 'na gravação')
            fields=QDialog(dialog)
            fields.setWindowTitle('Ajustar proteção')
            form=QFormLayout(fields)
            bounds=[]
            for label,value in (('Início',span.start_ms),('Fim',span.end_ms)):
                spin=QDoubleSpinBox()
                spin.setDecimals(3)
                spin.setRange(0,86400)
                spin.setSuffix(' s')
                spin.setValue(value/1000)
                form.addRow(f'{label} {axis}',spin)
                bounds.append(spin)
            buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
            buttons.accepted.connect(fields.accept)
            buttons.rejected.connect(fields.reject)
            form.addRow(buttons)
            if fields.exec()==QDialog.DialogCode.Accepted:
                interval=Span(*(round(spin.value()*1000) for spin in bounds))
                commit(adjust_director_protection(self.editor.project,item,interval=interval))

        def request_review(item):
            nonlocal review_key
            review_key=item.proposal.id
            dialog.accept()

        def dispatch(handler):
            item=selected()
            if item is not None:
                try:
                    handler(item)
                except ValueError as exc:
                    QMessageBox.warning(dialog,'Ocorrências do projeto',str(exc))

        for label,handler,allowed in (
                ('Mostrar na prévia',show,()),
                ('Revisar ações',request_review,('em_revisao','aplicado','ajustado')),
                ('Restaurar para revisão',lambda item:commit(restore_director_discard(
                    self.editor.project,item)),('descartado',)),
                ('Ajustar proteção',set_interval,('aplicado','ajustado')),
                ('Usar posição dos efeitos como proteção',lambda item:commit(
                    adjust_director_protection(self.editor.project,item,from_group=True)),
                 ('aplicado','ajustado'))):
            button=QPushButton(label)
            button.clicked.connect(lambda _,callback=handler:dispatch(callback))
            actions[label]=(button,allowed)
            layout.addWidget(button)
        rows.currentRowChanged.connect(details)
        list_items()
        dialog.exec()
        if review_key:
            item=next((item for item in saved_occurrences(self.editor.project)
                       if item.proposal.id==review_key),None)
            if item is not None:
                try:
                    proposal=refresh_saved_proposal(self.editor.project,item)
                    self.editor._review_director_proposals((proposal,),preserve_pending=True)
                except ValueError as exc:
                    QMessageBox.warning(self,'Revisar ocorrência',str(exc))

    def edit_preset(self,key=None,*,duplicate=False):
        old=self.records.get(key,{})
        preset=old.get('preset',{})
        dialog=QDialog(self)
        dialog.setWindowTitle('Preset do Diretor por Voz')
        form=QFormLayout(dialog)
        name=QLineEdit(old.get('name',''))
        form.addRow('Nome',name)
        category=QLineEdit(old.get('category',''))
        form.addRow('Categoria',category)
        phrases=QLineEdit(' | '.join(preset.get('phrases',())))
        phrases.setPlaceholderText('Frases alternativas separadas por |')
        form.addRow('Gatilhos',phrases)
        sample=QPushButton('Transcrever áudio de exemplo…')
        sample.clicked.connect(lambda:self.editor.director_phrase_from_file(dialog,phrases))
        form.addRow(sample)
        record=QPushButton('Gravar frase de exemplo…')
        record.clicked.connect(lambda:self._record_sample(dialog,phrases))
        form.addRow(record)
        prefix=QLineEdit(preset.get('prefix',''))
        form.addRow('Prefixo opcional',prefix)
        anchor=QComboBox()
        for text,value in (('Acontecimento anterior','anterior'),('Na fala','no_comando'),
                           ('Após a fala','apos_comando'),('Cena atual','cena_atual'),
                           ('Junção existente','juncao')):
            anchor.addItem(text,value)
        anchor.setCurrentIndex(max(0,anchor.findData(preset.get('anchor','anterior'))))
        form.addRow('Aplicar em',anchor)
        lookback=QDoubleSpinBox()
        lookback.setRange(.1,60.)
        lookback.setSuffix(' s')
        lookback.setValue(preset.get('lookback_ms',8000)/1000)
        form.addRow('Busca antes da fala',lookback)
        maximum=QDoubleSpinBox()
        maximum.setRange(.1,3600.)
        maximum.setSuffix(' s')
        maximum.setValue(preset.get('max_duration_ms',300000)/1000)
        form.addRow('Duração máxima após a fala',maximum)
        radius=QDoubleSpinBox()
        duration=QDoubleSpinBox()
        for spin,label,value in ((radius,'Raio de busca da junção',preset.get('junction_radius_ms',1500)),
                                 (duration,'Duração da ação na junção',preset.get('junction_duration_ms',1000))):
            spin.setDecimals(3)
            spin.setRange(.05,10.)
            spin.setSuffix(' s')
            spin.setValue(value/1000)
            form.addRow(label,spin)
        def sync_timing():
            mode=anchor.currentData()
            lookback.setEnabled(mode in ('anterior','cena_atual'))
            maximum.setMaximum(60. if mode=='cena_atual' else 3600.)
            maximum.setEnabled(mode in ('apos_comando','cena_atual'))
            radius.setEnabled(mode=='juncao')
            duration.setEnabled(mode=='juncao')
        anchor.currentIndexChanged.connect(sync_timing)
        sync_timing()
        ending=QLineEdit(' | '.join(preset.get('end_phrases',())))
        form.addRow('Frases de término',ending)
        speech=QCheckBox('Terminar quando o diálogo voltar')
        speech.setChecked(preset.get('end_on_dialogue',False))
        form.addRow(speech)
        actions=[dict(item) for item in preset.get('actions',())]
        action_list=QListWidget()
        form.addRow('Ações',action_list)
        def refresh():
            action_list.clear()
            action_list.addItems([next(label for label,kind in KINDS.items() if kind==item['kind'])
                                  for item in actions])
        refresh()
        def configure(action):
            action=dict(action)
            kind=action['kind']
            label=next(label for label,value in KINDS.items() if value==kind)
            if kind in MEDIA_KINDS:
                if not action.get('asset_id') or QMessageBox.question(
                        dialog,label,'Trocar o arquivo de mídia?')==QMessageBox.StandardButton.Yes:
                    path,_=QFileDialog.getOpenFileName(dialog,'Escolher recurso')
                    if not path:return
                    try:
                        action['asset_id']=import_asset(path)
                    except OSError as exc:
                        QMessageBox.warning(dialog,'Importar recurso',str(exc))
                        return
                if kind=='musica':
                    baseline=round(100*(action.get('duck_gain') or 1.))
                    level,ok=QInputDialog.getInt(dialog,'Música','Volume sob a fala (%) · 100 mantém',
                                                 baseline,1,100)
                    if not ok:return
                    action['duck_gain']=level/100 if level<100 else None
            elif kind in ('legenda','marcador'):
                prompt='Texto (em branco: usar a transcrição local)' if kind=='legenda' else 'Texto'
                text,ok=QInputDialog.getText(dialog,label,prompt,text=action.get('asset_id',''))
                if not ok:return
                action['asset_id']=text
            elif kind=='velocidade':
                speed,ok=QInputDialog.getDouble(dialog,'Time lapse','Velocidade',
                                                action.get('speed',4.),1.01,10.,2)
                if not ok:return
                action['speed']=speed
            elif kind=='animacao':
                style,ok=QInputDialog.getItem(dialog,'Animação','Revelação',
                                             ['Por palavra','Por letra'],
                                             int(action.get('asset_id')=='letter'),False)
                if not ok:return
                action['asset_id']='letter' if style=='Por letra' else 'word'
            elif kind=='estilo_legenda':
                styles=[preset[0] for preset in CAPTION_PRESETS]
                current=action.get('asset_id')
                style,ok=QInputDialog.getItem(dialog,label,'Estilo',styles,
                                               styles.index(current) if current in styles else 0,False)
                if not ok:return
                action['asset_id']=style
            elif kind=='transicao':
                choices=list(TRANSITION_STYLES)
                current=action.get('asset_id','dissolve')
                styles=list(TRANSITION_STYLES.values())
                style,ok=QInputDialog.getItem(dialog,'Transição','Estilo',styles,
                                               choices.index(current) if current in choices else 0,False)
                if not ok:return
                action['asset_id']=choices[styles.index(style)]
            if kind in EDIT_KINDS and anchor.currentData()!='juncao':
                action=_configure_edit(dialog,action)
                if action is None:return
            if kind in MEDIA_KINDS|{'legenda','estilo_legenda','animacao','transicao'}:
                return _choose_target_track(dialog,action,self.editor.project.tracks)
            return action
        def add():
            label,ok=QInputDialog.getItem(dialog,'Ação','Tipo',list(KINDS),0,False)
            if not ok:return
            action=configure({'id':new_id(),'kind':KINDS[label],'track_id':''})
            if action is not None:
                actions.append(action)
                refresh()
                action_list.setCurrentRow(len(actions)-1)
        def edit():
            row=action_list.currentRow()
            if row<0:return
            action=configure(actions[row])
            if action is not None:
                actions[row]=action
                refresh()
                action_list.setCurrentRow(row)
        def remove():
            row=action_list.currentRow()
            if row>=0:
                actions.pop(row)
                refresh()
        def move(offset):
            row=action_list.currentRow()
            next_row=row+offset
            if 0<=row<len(actions) and 0<=next_row<len(actions):
                actions[row],actions[next_row]=actions[next_row],actions[row]
                refresh()
                action_list.setCurrentRow(next_row)
        for label, callback in (('Adicionar ação',add),('Editar ação selecionada',edit),
                                ('Subir ação',lambda:move(-1)),
                                ('Descer ação',lambda:move(1)),('Excluir ação selecionada',remove)):
            button=QPushButton(label)
            button.clicked.connect(callback)
            form.addRow(button)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        if not name.text().strip() or not actions:
            QMessageBox.warning(self,'Preset','Informe um nome e adicione pelo menos uma ação.')
            return
        if anchor.currentData()!='apos_comando' and (ending.text().strip() or speech.isChecked()):
            QMessageBox.warning(self,'Preset','O encerramento por frase ou diálogo exige a âncora Após a fala.')
            return
        self.records=dict(self.records)
        key=new_id() if duplicate or not key else key
        record={'name':name.text().strip(),'category':category.text().strip(),
                            'favorite':old.get('favorite',False),'preset':{**preset,
            'version':1 if duplicate else preset.get('version',0)+1,
            'phrases':[text.strip() for text in phrases.text().split('|') if text.strip()],
            'prefix':prefix.text().strip(),'anchor':anchor.currentData(),
            'lookback_ms':round(1000*lookback.value()),'max_duration_ms':round(1000*maximum.value()),
            'junction_radius_ms':round(1000*radius.value()),'junction_duration_ms':round(1000*duration.value()),
            'end_phrases':[text.strip() for text in ending.text().split('|') if text.strip()],
            'end_on_dialogue':speech.isChecked(),'actions':actions}}
        try:
            project=self.editor.project
            preset_from_record(key,record,project.tracks[0].id,tracks=project.tracks)
            self.records[key]=record
            save_presets(self.records)
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,'Salvar preset',str(exc))
        self.reload()
        self.presets.setCurrentIndex(self.presets.findData(key))

    def _record_sample(self,parent,field):
        from PySide6.QtCore import QByteArray,QBuffer,QIODevice,QTimer
        from PySide6.QtMultimedia import QAudio,QAudioFormat,QAudioSource,QMediaDevices
        from berofel.services.voice_reference_transcription import write_microphone_wav
        devices=QMediaDevices.audioInputs()
        if not devices:
            QMessageBox.warning(parent,'Gravar frase','Nenhum microfone disponível. Você pode importar um áudio.')
            return
        device=QMediaDevices.defaultAudioInput()
        if len(devices)>1:
            names=[f'{index}. {candidate.description()}' for index,candidate in enumerate(devices,1)]
            current=next((index for index,candidate in enumerate(devices)
                          if candidate.id()==device.id()),0)
            choice,ok=QInputDialog.getItem(parent,'Gravar frase','Microfone',names,current,False)
            if not ok:return
            device=devices[names.index(choice)]
        elif device.isNull():
            device=devices[0]
        fmt=QAudioFormat()
        fmt.setSampleRate(48000)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        if not device.isFormatSupported(fmt):
            fmt=device.preferredFormat()
        if not fmt.isValid() or fmt.sampleFormat()==QAudioFormat.SampleFormat.Unknown:
            QMessageBox.warning(parent,'Gravar frase','O microfone não oferece um formato de captura válido.')
            return
        dialog=QDialog(parent)
        dialog.setWindowTitle('Gravar frase')
        layout=QVBoxLayout(dialog)
        layout.addWidget(QLabel('Fale o comando. A captura dura até 10 segundos.'))
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Parar e transcrever')
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        data=QByteArray()
        buffer=QBuffer(data,dialog)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        audio=QAudioSource(device,fmt,dialog)
        timer=QTimer(dialog)
        timer.setSingleShot(True)
        timer.timeout.connect(dialog.accept)
        def capture_failed():
            if audio.state()==QAudio.State.StoppedState and audio.error()!=QAudio.Error.NoError:
                dialog.reject()
        audio.stateChanged.connect(capture_failed)
        audio.start(buffer)
        if audio.error()!=QAudio.Error.NoError:
            buffer.close()
            QMessageBox.warning(parent,'Gravar frase','Não foi possível iniciar a captura neste microfone.')
            return
        timer.start(10000)
        accepted=dialog.exec()==QDialog.DialogCode.Accepted
        error=audio.error()
        audio.stop()
        timer.stop()
        buffer.close()
        if error!=QAudio.Error.NoError:
            QMessageBox.warning(parent,'Gravar frase','A captura foi interrompida pelo dispositivo.')
            return
        if not accepted:
            return
        temporary=TemporaryDirectory(prefix='bfs_director_record_')
        path=Path(temporary.name)/'comando.wav'
        try:
            write_microphone_wav(path,bytes(data),fmt.sampleRate(),fmt.channelCount(),
                                 fmt.sampleFormat().name)
            task=self.editor.director_phrase_from_file(parent,field,str(path))
        except (OSError,ValueError) as exc:
            temporary.cleanup()
            QMessageBox.warning(parent,'Gravar frase',str(exc))
            return
        except Exception:
            temporary.cleanup()
            raise
        if task:
            task.signals.finished.connect(temporary.cleanup)
        else:
            temporary.cleanup()


def review_occurrence(parent, occurrence, preview, *, lock_interval=False, preview_junction=None):
    proposal=occurrence.proposal
    dialog=QDialog(parent)
    dialog.setWindowTitle('Revisar direção')
    form=QFormLayout(dialog)
    note=QLabel(proposal.note or 'Escolha quais ações aplicar.')
    note.setWordWrap(True)
    form.addRow(note)
    lower=proposal.scope.start_ms if proposal.scope else 0
    upper=proposal.scope.end_ms if proposal.scope else proposal.interval.end_ms
    controls=[]
    junction_picker=None
    at_junction=proposal.junction_duration_ms is not None
    for label,value in (('Início na mídia',proposal.interval.start_ms),('Fim na mídia',proposal.interval.end_ms)):
        spin=QDoubleSpinBox()
        spin.setDecimals(3)
        spin.setRange(lower/1000,upper/1000)
        spin.setSuffix(' s')
        spin.setValue(value/1000)
        spin.setReadOnly(lock_interval or at_junction)
        form.addRow(label,spin)
        controls.append(spin)
    if at_junction:
        junction_picker=QComboBox()
        junction_picker.addItem('Escolha uma junção',None)
        project=parent.project
        for junction in proposal.junctions:
            track=project.track(junction.track_id)
            junction_picker.addItem(f'{junction.frame/project.fps:.3f} s · {track.name if track else "Faixa"}'
                                    f' · margem {junction.margin_ms/1000:.3f} s',junction)
        if proposal.selected_junction is not None:
            junction_picker.setCurrentIndex(proposal.junctions.index(proposal.selected_junction)+1)
        elif len(proposal.junctions)==1:
            junction_picker.setCurrentIndex(1)
        junction_picker.setEnabled(not lock_interval and bool(proposal.junctions))
        form.addRow('Junção para aplicar',junction_picker)
        peek=QPushButton('Mostrar junção na prévia')
        peek.clicked.connect(lambda:preview_junction(junction_picker.currentData())
                             if preview_junction and junction_picker.currentData() else None)
        form.addRow(peek)
    elif lock_interval:
        form.addRow(QLabel('As ações pendentes usam o mesmo intervalo da ocorrência já aplicada.'))
    elif proposal.alternatives:
        alternatives=QComboBox()
        alternatives.addItem('Ajuste manual',None)
        for span in proposal.alternatives:
            alternatives.addItem(f'{span.start_ms/1000:g}–{span.end_ms/1000:g} s',span)
        def select_alternative(index):
            span=alternatives.itemData(index)
            if span:
                controls[0].setValue(span.start_ms/1000)
                controls[1].setValue(span.end_ms/1000)
        alternatives.currentIndexChanged.connect(select_alternative)
        form.addRow('Alternativas',alternatives)
    choices=[]
    for action in proposal.actions:
        box=QCheckBox(next((label for label,kind in KINDS.items() if kind==action.kind),action.kind))
        form.addRow(box)
        if action.kind in EDIT_KINDS and not at_junction:
            start=action.edit_start_ms/1000
            if action.kind=='corte':
                message=f'Posição relativa de {start:.3f} s.'
            else:
                end=f'{action.edit_end_ms/1000:.3f} s' if action.edit_end_ms is not None else 'fim do trecho'
                message=f'De {start:.3f} s até {end}.'
                if action.kind=='remover' and action.close_gap is not None:
                    message+=' Fecha a lacuna.' if action.close_gap else ' Mantém a lacuna.'
            form.addRow(QLabel(message))
            seek=QPushButton('Mostrar o início desta edição')
            seek.clicked.connect(lambda _,at=start:preview(controls[0].value()+at))
            form.addRow(seek)
        if action.kind=='ocultar_comando':
            if not proposal.isolated_cue:
                box.setEnabled(False)
                box.setToolTip('A fala precisa ser reconhecida como um comando isolado.')
            else:
                start,end=proposal.anchor.span.start_ms/1000,proposal.anchor.span.end_ms/1000
                form.addRow(QLabel(f'Silenciamento da gravação entre {start:.3f} s e {end:.3f} s.'))
                listen=QPushButton('Mostrar a fala do comando na prévia')
                listen.clicked.connect(lambda _,at=start:preview(at))
                form.addRow(listen)
        choices.append((action.id,box))
    jump=QPushButton('Mostrar o início na prévia')
    jump.clicked.connect(lambda:preview(controls[0].value()))
    form.addRow(jump)
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Apply|QDialogButtonBox.StandardButton.Cancel)
    apply_button=buttons.button(QDialogButtonBox.StandardButton.Apply)
    apply_button.clicked.connect(dialog.accept)
    if junction_picker is not None:
        apply_button.setEnabled(junction_picker.currentData() is not None)
        junction_picker.currentIndexChanged.connect(
            lambda:apply_button.setEnabled(junction_picker.currentData() is not None))
    buttons.rejected.connect(dialog.reject)
    ignore=buttons.addButton('Descartar ocorrência',QDialogButtonBox.ButtonRole.DestructiveRole)
    ignore.clicked.connect(lambda:dialog.done(2))
    form.addRow(buttons)
    response=dialog.exec()
    if response==2:return mark_manual(occurrence,discard=True)
    if response!=QDialog.DialogCode.Accepted:return None
    return approve(occurrence,[key for key,box in choices if box.isChecked()],
                   interval=Span(*(round(spin.value()*1000) for spin in controls)),
                   junction=junction_picker.currentData() if junction_picker is not None else None)


def review_occurrences(parent,pending,review):
    if len(pending)==1:
        decision=review(pending[0])
        return (decision,) if decision is not None else ()
    dialog=QDialog(parent)
    dialog.setWindowTitle('Ocorrências do Diretor por Voz')
    dialog.resize(560,360)
    layout=QVBoxLayout(dialog)
    layout.addWidget(QLabel('Revise as ocorrências que deseja aplicar ou descartar.'))
    items=QListWidget()
    layout.addWidget(items)
    edit=QPushButton('Revisar ocorrência selecionada')
    layout.addWidget(edit)
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Apply|QDialogButtonBox.StandardButton.Cancel)
    apply=buttons.button(QDialogButtonBox.StandardButton.Apply)
    apply.setText('Confirmar revisadas · um Undo')
    apply.setEnabled(False)
    apply.clicked.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    decisions={}
    for item in pending:
        proposal=item.proposal
        cue=proposal.note.splitlines()[-1] if proposal.note else 'Ocorrência'
        items.addItem(f'{proposal.interval.start_ms/1000:.3f} s · {cue}')
    items.setCurrentRow(0)
    def choose():
        index=items.currentRow()
        if index<0:return
        result=review(pending[index])
        if result is None:return
        identifier=result.proposal.id
        item=items.item(index)
        if identifier not in decisions:
            item.setText('Revisada · '+item.text())
        decisions[identifier]=result
        apply.setEnabled(True)
    edit.clicked.connect(choose)
    items.itemDoubleClicked.connect(choose)
    return tuple(decisions.values()) if dialog.exec()==QDialog.DialogCode.Accepted else ()
