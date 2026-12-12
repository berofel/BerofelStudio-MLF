"""Timeline actions for the existing MainWindow."""
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QMovie
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QLabel, QSpinBox, QVBoxLayout,
)

from berofel.core.fx import REGISTRY, applies_to, new_effect
from berofel.core.project import Clip, new_id
from berofel.core.transition_placement import _remove_placement
from berofel.services.fx_render import require_filters
from .fx_panel import FxStack, SOUNDS, display_name, edit_effect, make_portable, paste_stack


class FxActions:
    """Uses normal project snapshots, refresh, worker and Batata Quente."""
    def install_fx_stack(self):
        self.fx_stack=FxStack(self)
        self.fx_stack.requested.connect(self.edit_fx_stack)
        self.side_tabs.addTab(self.fx_stack,'FX')
        self.fx_clipboard=[]

    def fx_context(self,selected):
        if hasattr(self,'fx_stack'):
            self.fx_stack.set_context([clip for owner in selected if (clip:=self.project.clip(owner))])

    def open_fx(self):
        self.library.show_page('fx')

    def enable_vulkan_fx(self,checked):
        from berofel.services import fx_gpu
        control=self.library.fx.vulkan
        if self.active_task is not None or self._ai_busy or self.live.active:
            control.setChecked(fx_gpu.requested())
            self.statusBar().showMessage('Conclua a tarefa ou pause a reprodução antes de trocar o backend.',6000)
            return
        if not checked:
            fx_gpu.prefer(False)
            self.statusBar().showMessage('Berofel FX usando CPU.',5500)
            return
        control.setEnabled(False)
        def probe(_progress,control=None):
            if control:
                control.checkpoint()
            return fx_gpu.capability()
        def ready(capability):
            enabled=bool(capability.filters)
            fx_gpu.prefer(enabled)
            control.setChecked(enabled)
            self.statusBar().showMessage(capability.reason,6500)
        task=self._ui_task(probe,ready,label='Berofel FX · teste Vulkan')
        def finish():
            control.setEnabled(True)
            control.setChecked(fx_gpu.requested())
        task.signals.finished.connect(finish)

    def drop_effect(self,preset_id,clip_id):
        self.apply_fx(preset_id,[clip_id])

    def apply_fx(self,token,selected=None):
        selected=list(self.selected_ids if selected is None else selected)
        try:
            if token.startswith('custom:'):
                records=self.library.fx.custom.get(token[7:],[])
                if self._apply_fx_records(selected,records):
                    self.library.fx.remember(token)
                return
            if token.startswith('auto:'):
                self.apply_autofx(token[5:],selected)
                return
            if token.startswith('sound:'):
                self.insert_fx_sound(token[6:])
                return
            if token.startswith('time:'):
                self.edit_fx_time(token[5:],selected)
                return
            if token=='audio:crossfade':
                self.apply_audio_crossfade(selected)
                return
            if token in ('audio:j_cut','audio:l_cut'):
                self.apply_split_audio_cut(selected,token)
                return
            preset=REGISTRY.get(token)
            if preset is None:
                return
            require_filters(preset)
            if preset.category=='transition':
                self._apply_catalog_transition(preset, selected)
                return
            lut_path=None
            if preset.operation=='lut':
                from berofel.services.fx_lut import parse_cube
                lut_path,_=QFileDialog.getOpenFileName(self,'Abrir LUT 3D','','LUT 3D (*.cube)')
                if not lut_path:
                    return
                parse_cube(lut_path)
            pending={}
            targets=set(selected)
            for clip in self.project.clips:
                if clip.id in targets and self.project.track_is_editable(clip.track_id) and applies_to(preset,clip):
                    pending[clip.id]=new_effect(clip,token)
                    if lut_path:
                        pending[clip.id]['lut_path']=lut_path
            if not pending:
                self.statusBar().showMessage('Selecione pelo menos um clipe compatível e editável.',6500)
                return
            self.snapshot()
            for clip in self.project.clips:
                if clip.id in pending:
                    clip.fx=[*clip.fx,pending[clip.id]]
            self.refresh(selected)
            self.side_tabs.setCurrentWidget(self.fx_stack)
            self.library.fx.remember(token)
            self.statusBar().showMessage(f'{display_name(token)} aplicado em {len(pending)} clipe(s).',5500)
        except (OSError,ValueError,KeyError,TypeError) as exc:
            self.statusBar().showMessage(str(exc),7000)

    def _apply_catalog_transition(self,preset,selected):
        visual=sorted((clip for clip in self.project.clips if clip.id in selected
                       and clip.kind in ('video','image')),key=lambda clip:clip.timeline_start)
        if len(visual)==2 and visual[0].track_id==visual[1].track_id:
            left,right=visual
        elif len(visual)==1:
            left=visual[0]
            right=next((clip for clip in self.project.clips if clip.track_id==left.track_id
                        and clip.id!=left.id and clip.kind in ('video','image')
                        and abs(clip.timeline_start-left.timeline_end)<=.002),None)
        else:
            left=right=None
        if right is None or abs(right.timeline_start-left.timeline_end)>.002:
            raise ValueError('Selecione dois clipes adjacentes da mesma faixa ou o clipe anterior ao corte.')
        if preset.operation=='cut' and not right.placed_transition:
            self.statusBar().showMessage('A junção já possui um corte seco.',5000)
            return
        self._drop_transition(preset.id,right.track_id,right.timeline_start,
                              right.id if right.placed_transition else '')

    def _apply_fx_records(self,selected,records):
        targets=set(selected)
        planned={}
        for clip in self.project.clips:
            if clip.id in targets and self.project.track_is_editable(clip.track_id):
                entries=paste_stack(clip,records)
                for entry in entries:
                    require_filters(REGISTRY[entry['preset']])
                if entries:
                    planned[clip.id]=entries
        if not planned:
            self.statusBar().showMessage('Nenhuma combinação compatível com a seleção.',6500)
            return False
        self.snapshot()
        for clip in self.project.clips:
            if clip.id in planned:
                clip.fx=[*clip.fx,*planned[clip.id]]
        self.refresh(selected)
        self.statusBar().showMessage(f'Combinação aplicada em {len(planned)} clipe(s).',6000)
        return True

    def edit_fx_stack(self,action,index):
        selected=list(self.selected_ids)
        clip=self.project.clip(selected[0]) if len(selected)==1 else None
        try:
            if action=='paste':
                self._apply_fx_records(selected,self.fx_clipboard)
                return
            if clip is None:
                return
            if action=='copy':
                self.fx_clipboard=make_portable(clip)
                return
            if action=='save' and clip.fx:
                self.library.fx.save_stack(make_portable(clip))
                return
            if not self.project.track_is_editable(clip.track_id):
                raise ValueError('Desbloqueie a faixa para editar a pilha.')
            if action=='transition_remove':
                if clip.placed_transition:
                    working=deepcopy(self.project)
                    _remove_placement(working,working.clip(clip.id))
                    self.snapshot()
                    self.project=working
                    self.refresh(selected)
                return
            if not 0<=index<len(clip.fx):
                return
            updated=deepcopy(clip.fx)
            record=updated[index]
            if action=='edit' and record.get('preset') in REGISTRY:
                replacement=edit_effect(self,clip,record)
                if replacement is None:
                    return
                updated[index]=replacement
            elif action=='toggle':
                record['enabled']=not record.get('enabled',True)
                if record['enabled'] and record.get('preset') in REGISTRY:
                    require_filters(REGISTRY[record['preset']])
            elif action=='duplicate':
                updated.insert(index+1,{**deepcopy(record),'id':new_id()})
                index+=1
            elif action=='remove':
                del updated[index]
            elif action=='reset':
                record['params']={}
                record.pop('intensity_keyframes',None)
            elif action in ('up','down'):
                new_index=index+(-1 if action=='up' else 1)
                if not 0<=new_index<len(updated):
                    return
                updated[new_index],updated[index]=updated[index],updated[new_index]
                index=new_index
            else:
                return
            if updated!=clip.fx:
                self.snapshot()
                clip.fx=updated
                self.refresh(selected)
                self.fx_stack.items.setCurrentRow(min(index,len(updated)-1))
        except (KeyError,TypeError,ValueError,OSError) as exc:
            self.statusBar().showMessage(str(exc),7000)

    def apply_autofx(self,style,selected):
        from berofel.services.autofx import STYLES,plan
        if not selected:
            raise ValueError('Selecione os vídeos em que o AutoFX pode aplicar efeitos.')
        label,operators,default_intensity,default_spacing=STYLES[style]
        dialog=QDialog(self)
        dialog.setWindowTitle('AutoFX · '+label)
        layout=QFormLayout(dialog)
        notice=QLabel('Usa apenas palavras e sinais já salvos e aplica as sugestões sem alterar os cortes.')
        notice.setWordWrap(True)
        layout.addRow(notice)
        intensity=_number(0,100,default_intensity)
        spacing=_number(1,120,default_spacing)
        minimum=_number(.15,3,.35)
        maximum=_number(.15,3,.8)
        for title,widget in (('Intensidade (%)',intensity),('Intervalo mínimo (s)',spacing),
                             ('Menor duração (s)',minimum),('Maior duração (s)',maximum)):
            layout.addRow(title,widget)
        enabled={}
        for token in operators:
            box=QCheckBox(display_name('berofel.animation.'+token))
            box.setChecked(True)
            layout.addRow(box)
            enabled[token]=box
        if style=='cinema':
            grade=QCheckBox('Colorização quente localizada')
            grade.setChecked(True)
            layout.addRow(grade)
            enabled['cinema_color']=grade
        _buttons(dialog,layout)
        if not dialog.exec():
            return
        if self.active_task is not None or self._ai_busy:
            raise ValueError('Aguarde a tarefa da Batata Quente para usar o AutoFX.')
        frozen=self._copy_edit_state(self.history[-1] if self.history else None)
        cache=self.timeline.view.visual_cache
        clipper=getattr(self,'_fx_clipper_candidates',())
        settings={'intensity':intensity.value(),'spacing':spacing.value(),
                  'bounds':(minimum.value(),maximum.value()),
                  'allowed':[key for key,box in enabled.items() if box.isChecked()]}
        def work(_progress,control=None,stage=None):
            if stage:
                stage('AutoFX · consultando sinais em cache')
            if control:
                control.checkpoint()
            return plan(frozen,selected,style,waveform=cache,clipper_candidates=clipper,**settings)
        def ready(suggestions):
            if self.project!=frozen:
                self.statusBar().showMessage('A timeline mudou durante a análise. Execute o AutoFX novamente.',6500)
                return
            if not suggestions:
                self.statusBar().showMessage('Nenhum momento elegível com os sinais disponíveis.',6500)
                return
            self.snapshot()
            for suggestion in suggestions:
                clip=self.project.clip(suggestion.clip_id)
                clip.fx=[*clip.fx,suggestion.record,*suggestion.companions]
            self.refresh(selected)
            self.library.fx.remember('auto:'+style)
            count=sum(1+len(item.companions) for item in suggestions)
            self.statusBar().showMessage(f'AutoFX aplicou {count} efeito(s). Ctrl+Z desfaz o lote.',6500)
        self._ui_task(work,ready,label='AutoFX · análise local')

    def insert_fx_sound(self,kind):
        from berofel.services.fx_sound import write_sound
        if not self.project.track_is_editable(self.active_track_id):
            raise ValueError('Escolha uma faixa desbloqueada para o som.')
        label=SOUNDS[kind]
        dialog=QDialog(self)
        dialog.setWindowTitle(label)
        layout=QFormLayout(dialog)
        duration=_number(.08,8,.65 if kind!='riser' else 1.8)
        intensity=_number(0,100,80)
        pitch=_number(35,1600,75 if kind=='impact' else 240)
        for title,control in (('Duração (s)',duration),('Intensidade (%)',intensity),('Tonalidade (Hz)',pitch)):
            layout.addRow(title,control)
        _buttons(dialog,layout)
        if not dialog.exec():
            return
        output,_=QFileDialog.getSaveFileName(self,'Salvar efeito sonoro',label+'.wav','Áudio WAV (*.wav)')
        if not output:
            return
        path=Path(output)
        if path.suffix.lower()!='.wav':
            path=path.with_name(path.name+'.wav')
        seconds=write_sound(path,kind,duration.value(),intensity.value()/100,pitch.value())
        self.snapshot()
        clip=self.project.add_clip(Clip(str(path.resolve()),0,seconds,title=label,
            kind='audio',track_id=self.active_track_id,timeline_start=self.timeline.view.cursor_time))
        self.refresh([clip.id])
        self.library.fx.remember('sound:'+kind)

    def apply_audio_crossfade(self,selected):
        from berofel.services.ffmpeg import media_info
        if len(selected)!=2:
            raise ValueError('Selecione dois clipes com áudio e com uma sobreposição já existente.')
        clips=sorted([self.project.clip(cid) for cid in selected],key=lambda clip:clip.timeline_start)
        left,right=clips
        if not all(c.kind in ('audio','video') and c.include_audio and c.source
                   and project_audio_editable(self.project,c) and media_info(c.source)[2] for c in clips):
            raise ValueError('Ambos os clipes devem ter áudio em faixas editáveis.')
        duration=left.timeline_end-right.timeline_start
        if (right.timeline_start<=left.timeline_start or right.timeline_end<left.timeline_end
                or not .02<=duration<=30):
            raise ValueError('Sobreponha o fim do primeiro áudio e o início do segundo (0,02–30 s).')
        entries=[]
        for clip,preset_name in zip(clips,('crossout','crossin')):
            preset_id='berofel.audio.'+preset_name
            require_filters(REGISTRY[preset_id])
            entries.append(new_effect(clip,preset_id,{'duration':duration}))
        self.snapshot()
        for clip,entry in zip(clips,entries):
            clip.fx=[*clip.fx,entry]
        self.refresh(selected)
        self.side_tabs.setCurrentWidget(self.fx_stack)
        self.library.fx.remember('audio:crossfade')

    def apply_split_audio_cut(self,selected,token):
        if len(selected)!=2:
            raise ValueError('Selecione dois áudios adjacentes que tenham sido separados do vídeo.')
        from PySide6.QtWidgets import QInputDialog
        working=deepcopy(self.project)
        clips=sorted((working.clip(cid) for cid in selected),key=lambda clip:clip.timeline_start)
        left,right=clips
        if (any(clip.kind!='audio' or clip.reverse_time or len(working.linked_av_members(clip.id))!=1
                for clip in clips) or left.track_id!=right.track_id
                or abs(left.timeline_end-right.timeline_start)>.02):
            raise ValueError('Separe e desvincule o áudio antes do J-Cut ou L-Cut. Selecione áudios adjacentes na mesma faixa.')
        earlier=token=='audio:j_cut'
        prompt=('Antecipar o áudio da segunda cena, usando mídia disponível antes da entrada.'
                if earlier else 'Prolongar o áudio da primeira cena, usando mídia disponível após a saída.')
        seconds,ok=QInputDialog.getDouble(self,display_name(token),prompt,.24,.05,5.,2)
        if not ok:
            return
        changed=working.roll_edit(left.id,right.id,-seconds if earlier else seconds)
        if not changed:
            raise ValueError('O corte requer margem de mídia e uma faixa editável.')
        self.snapshot()
        self.project=working
        self.refresh(changed)
        self.library.fx.remember(token)
        self.statusBar().showMessage('Junção de áudio atualizada. A trilha de vídeo permanece na posição original.',6500)

    def edit_fx_time(self,operation,selected):
        from berofel.core.fx_time import CURVES, speed_ramp
        from berofel.services.ffmpeg import supports_filter
        if not selected:
            raise ValueError('Selecione um clipe na timeline.')
        working=self._copy_edit_state(self.history[-1] if self.history else None)
        if operation in ('slow','timelapse','timelapse_fast'):
            speed={'slow':.5,'timelapse':2.,'timelapse_fast':4.}[operation]
            if not working.set_speed_many(set(selected),speed):
                return
        else:
            if len(selected)!=1:
                raise ValueError('Selecione um único clipe para este ajuste temporal.')
            clip=working.clip(selected[0])
            if not clip or not working.track_is_editable(clip.track_id):
                raise ValueError('Selecione um clipe de uma faixa editável.')
            if operation=='freeze':
                if clip.kind!='video' or not supports_filter('tpad'):
                    raise ValueError('O congelamento requer um vídeo e o filtro tpad.')
                if clip.freeze_at is None:
                    local=self.timeline.view.cursor_time-clip.timeline_start
                    local=max(0.,min(max(0.,clip.duration-1/working.fps),local))
                    clip.freeze_at=clip.source_slice(local,local+min(clip.duration,1/working.fps))[0]
                else:
                    clip.freeze_at=None
            elif operation=='reverse':
                self.reverse_media(working,clip)
            elif operation=='ramp':
                dialog=QDialog(self)
                dialog.setWindowTitle('Rampa de velocidade')
                layout=QFormLayout(dialog)
                hint=QLabel('Divide a mídia em etapas de velocidade. Pode mudar a duração e deixa outros clipes no lugar.')
                hint.setWordWrap(True)
                layout.addRow(hint)
                start=_number(.25,10.,clip.speed)
                end=_number(.25,10.,2.)
                steps=QSpinBox()
                steps.setRange(2,12)
                steps.setValue(6)
                curve=QComboBox()
                curve.addItems(CURVES)
                curve.setCurrentText('smooth')
                for title,widget in (('Início',start),('Fim',end),('Etapas',steps),('Curva',curve)):
                    layout.addRow(title,widget)
                _buttons(dialog,layout)
                if not dialog.exec():
                    return
                selected=speed_ramp(working,clip.id,start.value(),end.value(),steps.value(),curve.currentText())
        self.snapshot()
        self.project=working
        self.refresh(selected)
        self.library.fx.remember('time:'+operation)
        self.statusBar().showMessage('Ajuste temporal aplicado. Ctrl+Z desfaz.',6000)

    def reverse_media(self,project,clip):
        from berofel.services.ffmpeg import supports_filter
        from berofel.services.transcript_coverage import words_in_clip
        members=project.linked_av_members(clip.id)
        if not members or not all(project.track_is_editable(c.track_id) for c in members):
            raise ValueError('Desbloqueie as faixas de áudio e vídeo vinculadas.')
        ids={member.id for member in members}
        if not clip.reverse_time:
            if (any(c.caption_anchor_clip_id in ids for c in project.clips)
                    or words_in_clip(project,clip)):
                raise ValueError('A reversão não é aplicada a clipes com transcrição ou legendas vinculadas.')
            if any(c.chroma_enabled for c in members):
                raise ValueError('Desative o Chroma Key para inverter a mídia.')
            if not supports_filter('reverse') or not supports_filter('areverse'):
                raise ValueError('Os filtros reverse e areverse do FFmpeg estão indisponíveis.')
        reverse=not clip.reverse_time
        for member in members:
            member.reverse_time=reverse

    def preview_library_fx(self,token):
        if self.active_task is not None or self._ai_busy:
            self.statusBar().showMessage('Aguarde a tarefa atual para gerar a prévia FX.',5500)
            return
        preset=REGISTRY[token]
        if preset.operation=='lut':
            self.statusBar().showMessage('Escolha a LUT para conferir o resultado na prévia da timeline.',6500)
            return
        try:
            require_filters(preset)
        except (OSError,ValueError) as exc:
            self.statusBar().showMessage(str(exc),6500)
            return
        from berofel.services.fx_demo import demo_gif
        def work(_progress,control=None,stage=None):
            return demo_gif(preset,control)
        def ready(data):
            dialog=QDialog(self)
            dialog.setWindowTitle(display_name(token))
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            layout=QVBoxLayout(dialog)
            display=QLabel()
            layout.addWidget(display)
            storage=QBuffer(dialog)
            storage.setData(QByteArray(data))
            storage.open(QIODevice.OpenModeFlag.ReadOnly)
            movie=QMovie(storage,QByteArray(b'gif'),dialog)
            movie.setCacheMode(QMovie.CacheMode.CacheAll)
            display.setMovie(movie)
            dialog.show()
            movie.start()
        self._ui_task(work,ready,label='Prévia FX · amostra sem áudio')


def _number(minimum,maximum,value):
    widget=QDoubleSpinBox()
    widget.setRange(minimum,maximum)
    widget.setDecimals(2)
    widget.setValue(value)
    return widget


def _buttons(dialog,layout):
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addRow(buttons)


def project_audio_editable(project,clip):
    track=project.track(clip.track_id)
    return track is not None and not (track.locked or track.muted)
