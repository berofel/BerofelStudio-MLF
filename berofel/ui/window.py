"""Janela principal do BerofelStudio."""
from __future__ import annotations
import copy
import math
import os
import tempfile
import threading
from time import perf_counter
from uuid import uuid4
from dataclasses import replace as dataclass_replace
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, QThreadPool, QTimer, QSize, Signal, QSettings, QSignalBlocker, QPointF, QRectF
from PySide6.QtGui import QAction, QKeySequence, QPixmap, QPainter, QPainterPath, QColor, QFontDatabase, QFont, QTransform
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QSplitter, QPushButton,
    QLabel, QFileDialog, QMessageBox, QScrollArea,
    QCheckBox, QDialog, QDialogButtonBox, QProgressBar,
    QToolButton, QFrame, QStackedWidget, QLineEdit,
    QTextEdit, QPlainTextEdit, QSizePolicy, QInputDialog, QApplication, QTabWidget,
    QAbstractScrollArea, QColorDialog, QComboBox, QDoubleSpinBox, QSlider, QSpinBox
)
from .wheel_controls import install_wheel_policy
from berofel import __version__
from berofel.core.project import Project, Clip, new_id
from berofel.core.motion import ANIMATABLE, value_at, put_keyframe, delete_keyframe
from berofel.services.ffmpeg import media_info, supports_filter
from berofel.services.export_multitrack import export_audio_wav
from berofel.services.proxies import create_proxy, find_proxy
from berofel.services.analysis import analyze_clips, repetitions_clips
from berofel.services.ai_pipeline import (AIOptions, run_analysis, default_llama_cli,
    default_qwen_model, transcript_model_identity)
from berofel.services.batch_editing import (plan_actions, run_edit_queue,
    apply_reviewed_cuts, apply_reviewed_speedups)
from berofel.services.silence_policy import SilenceSettings, apply_policy_to_finding
from berofel.services.context_review import (frame_checked_context_choices,
                                              project_edit_fingerprint, validate_bce_choices,
                                              validated_review_subset)
from berofel.services.automatic_cleanup import EditOptions, analyze_automatic_cleanup
from berofel.services.subtitles import merge_reports, export_srt, timeline_words
from berofel.services.action_scope import (ScopeSpec, resolve_scope, scope_summary,
    ScopeTarget, local_to_original_proposal, scope_is_still_valid,
    selected_proposals_conflict)
from berofel.services.caption_actions import (create_manual_caption, create_auto_captions,
    export_scoped_srt, scoped_cues)
from berofel.services.transcript_coverage import (record_coverage,has_coverage,words_in_clip)
from berofel.services.clipper import analyze_clips as analyze_clip_candidates
from berofel.ui.actions_panel import ActionsPanel, format_timecode
from berofel.ui.clipper_dialog import ClipperDialog
from berofel.ui.fx_actions import FxActions
from berofel.core.fx import REGISTRY as FX_REGISTRY
from berofel.services.fx_render import require_filters as require_fx_filters
from berofel.services.export_multitrack import export_project, render_frame, render_source_frame
from berofel.services.preview_pipeline import prepare_commands
from berofel.ui.live_preview import LivePreview
from berofel.services.tasks import Task
from berofel.services.caption_styles import CAPTION_PRESETS, apply_style
from berofel.ui.timeline import TimelineWidget, TIMELINE_MAX_ZOOM
from berofel.ui.director_panel import DirectorPanel, review_occurrence, review_occurrences
from berofel.core.editing import TRANSITION_STYLES
from berofel.core.transition_placement import place_transition
from berofel.ui.process_panel import ProcessPanel, make_processing_error_dialog
from berofel.ui.narration_panel import NarrationPanel
from berofel.ui.caption_panel import CaptionPanel
from berofel.ui.studio_header import StudioHeader
from berofel.ui.library_panel import LibraryDock
from berofel.ui.preview_transport import PreviewTransport
from berofel.services.narration_service import NarrationRequest, generate_narration, validate_request
from berofel.services.multivoice_narration import generate_script_audio
from berofel.services.project_recovery import (newer_autosave_project, load_project,
    delete_recovery, load_recovery, recovery_entries, recovery_file, write_autosave_snapshot)

MEDIA_FILTER=('Midias (*.mp4 *.mov *.mkv *.avi *.webm *.mp3 *.wav *.m4a '
              '*.flac *.ogg *.png *.jpg *.jpeg *.bmp *.webp);;Todos os arquivos (*)')
IMAGES={'.png','.jpg','.jpeg','.bmp','.webp'}
_REGISTERED_UI_FONT_IDS=[]


def _register_windows_ui_fonts():
    """Register system UI fonts when the Qt platform plugin misses Windows fonts."""
    if os.name!='nt' or QApplication.instance() is None:
        return
    families=set(QFontDatabase.families())
    fonts_dir=Path(os.environ.get('WINDIR',r'C:\Windows'))/'Fonts'
    fonts=(('segoeui.ttf','Segoe UI'),('segoeuib.ttf','Segoe UI'),
           ('segoeuii.ttf','Segoe UI'),('seguisym.ttf','Segoe UI Symbol'),
           ('seguiemj.ttf','Segoe UI Emoji'))
    for filename,family in fonts:
        if family in families:continue
        font_path=fonts_dir/filename
        if not font_path.is_file():
            continue
        font_id=QFontDatabase.addApplicationFont(str(font_path))
        if font_id>=0:
            _REGISTERED_UI_FONT_IDS.append(font_id)
            families.update(QFontDatabase.applicationFontFamilies(font_id))


class InspectorGroup(QWidget):
    """Grupo expansível compacto para o inspector contextual."""
    def __init__(self,title,parent=None):
        super().__init__(parent)
        self.setObjectName('inspectorGroup')
        root=QVBoxLayout(self);root.setContentsMargins(0,0,0,0);root.setSpacing(3)
        self.toggle=QToolButton();self.toggle.setObjectName('inspectorGroupButton')
        self.toggle.setText('⌄  '+title);self.toggle.setCheckable(True);self.toggle.setChecked(True)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setArrowType(Qt.ArrowType.DownArrow)
        self.toggle.toggled.connect(self._toggle)
        root.addWidget(self.toggle)
        self.body=QWidget();self.body.setObjectName('inspectorGroupBody')
        self.body_layout=QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(8,2,5,7);self.body_layout.setSpacing(5)
        root.addWidget(self.body)

    def _toggle(self,expanded):
        self.body.setVisible(expanded)
        self.toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)


class PreviewImage(QWidget):
    """Nao deforma a previa e oferece arraste direto da camada selecionada."""
    transformed = Signal(int,int)
    resized = Signal(float,int,int)
    import_requested = Signal()
    color_sampled = Signal(str)
    region_selected = Signal(object)
    region_cancelled = Signal()
    caption_background_requested = Signal()
    def __init__(self,parent=None):
        super().__init__(parent)
        self.pixmap=None
        self.hint='Importe uma mídia. A prévia mostrará todas as camadas juntas.'
        self.setMinimumHeight(100)
        self.selection=None
        self.selection_time=0.0
        self.canvas=(1280,720)
        self._drag_origin=None
        self._drag_delta=(0.0,0.0)
        self._resize_drag=None
        self.preview_text=None
        self.caption_background=None
        self.color_sample_mode=False
        self.region_mode=False
        self._region_origin=None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName('Importar vídeo')
        self.setAccessibleDescription('Botão de importação na tela inicial da prévia.')

    def set_image(self, image):
        pix=QPixmap.fromImage(image)
        if not pix.isNull():
            self.pixmap=pix
            self.update()

    def load(self,path):
        pix=QPixmap(str(path))
        if not pix.isNull():
            self.pixmap=pix
            self.update()

    def set_selection(self,clip,width,height,at=0.0):
        if clip is not self.selection and self.region_mode:
            self.region_mode=False
            self._region_origin=None
            self.unsetCursor()
        if clip is not self.selection or abs(at-self.selection_time)>1e-7:
            self.preview_text=None
            self.caption_background=None
            self._drag_origin=self._resize_drag=None
            self._drag_delta=(0.,0.)
        self.selection=clip
        self.selection_time=at
        self.canvas=(max(1,width),max(1,height))
        self.update()

    def set_preview_text(self,text):
        self.preview_text=str(text)
        if self.caption_background is None:
            self.caption_background_requested.emit()
        self.update()

    def _image_geometry(self):
        if self.pixmap:
            size=self.pixmap.size()
            ratio=min(self.width()/max(1,size.width()),self.height()/max(1,size.height()))
            w,h=size.width()*ratio,size.height()*ratio
        else:
            ratio=min(self.width()/self.canvas[0],self.height()/self.canvas[1])
            w,h=self.canvas[0]*ratio,self.canvas[1]*ratio
        return ((self.width()-w)/2,(self.height()-h)/2,w,h)

    def _selection_geometry(self):
        x,y,w,h=self._image_geometry()
        c,t=self.selection,self.selection_time
        scale=max(.05,float(value_at(c,'scale',t)))
        center=QPointF(x+w/2+value_at(c,'pos_x',t)*w/self.canvas[0],
                       y+h/2+value_at(c,'pos_y',t)*h/self.canvas[1])
        angle=value_at(c,'rotation',t)
        return center,scale,angle,w,h

    def _selection_handle(self,point):
        if self.selection is None:
            return None
        center,scale,angle,w,h=self._selection_geometry()
        rotation=QTransform().rotate(angle)
        corners=[center+rotation.map(QPointF(ix*w*scale*.45,iy*h*scale*.45))
                 for ix,iy in ((-1,-1),(1,-1),(-1,1),(1,1))]
        index=min(range(4),key=lambda n:(point-corners[n]).manhattanLength())
        if (point-corners[index]).manhattanLength()<=15:
            return corners[index],corners[index^3],scale,index
        return None

    def _resize_values(self,point):
        origin,edge,fixed,scale=self._resize_drag
        axis=edge-fixed
        delta=point-origin
        dot=QPointF.dotProduct
        factor=max(.05/scale,min(3./scale,1.+dot(delta,axis)/max(1e-6,dot(axis,axis))))
        return factor,axis*((factor-1.)/2)

    def mousePressEvent(self,event):
        if self.region_mode and event.button()==Qt.MouseButton.LeftButton:
            self._region_origin=self._region_end=event.position()
            event.accept();return
        if self.color_sample_mode and event.button()==Qt.MouseButton.LeftButton:
            if self.pixmap is not None:
                x,y,w,h=self._image_geometry()
                px,py=event.position().x(),event.position().y()
                if w>0 and h>0 and x<=px<x+w and y<=py<y+h:
                    image=self.pixmap.toImage()
                    ix=max(0,min(image.width()-1,int((px-x)*image.width()/w)))
                    iy=max(0,min(image.height()-1,int((py-y)*image.height()/h)))
                    color=image.pixelColor(ix,iy)
                    if color.isValid():
                        self.color_sample_mode=False
                        self.unsetCursor()
                        self.color_sampled.emit(color.name().upper())
                        event.accept();return
            event.accept();return
        if self.pixmap is None and self.selection is None and event.button()==Qt.MouseButton.LeftButton:
            rect=self._welcome_button_rect()
            if rect.contains(event.position().toPoint()):
                self.import_requested.emit()
                event.accept();return
        if self.selection is not None and event.button()==Qt.MouseButton.LeftButton:
            handle=self._selection_handle(event.position())
            if handle:
                edge,fixed,scale,index=handle
                self._resize_position=event.position()
                self._resize_drag=(event.position(),edge,fixed,scale)
                self.setCursor(Qt.CursorShape.SizeBDiagCursor if index in (1,2) else Qt.CursorShape.SizeFDiagCursor)
                event.accept();return
            x,y,w,h=self._image_geometry()
            if x<=event.position().x()<=x+w and y<=event.position().y()<=y+h:
                self._drag_origin=event.position()
                if self.selection.kind=='text' and self.caption_background is None:
                    self.caption_background_requested.emit()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept();return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self,event):
        if self.region_mode and self._region_origin is not None:
            rect=QRectF(self._region_origin,event.position()).normalized()
            self._region_origin=None
            x,y,w,h=self._image_geometry()
            area=rect.intersected(QRectF(x,y,w,h))
            if area.width()>=8 and area.height()>=8:
                self.region_mode=False
                self.unsetCursor()
                self.region_selected.emit(((area.left()-x)/w,(area.top()-y)/h,
                                           (area.right()-x)/w,(area.bottom()-y)/h))
            self.update()
            event.accept();return
        if self._resize_drag is not None:
            factor,delta=self._resize_values(event.position())
            _,_,w,h=self._image_geometry()
            self._resize_drag=None
            self.unsetCursor()
            self.update()
            if abs(factor-1.)>1e-4:
                self.resized.emit(factor,round(delta.x()*self.canvas[0]/max(1,w)),
                                  round(delta.y()*self.canvas[1]/max(1,h)))
            event.accept();return
        if self._drag_origin is not None:
            dx=event.position().x()-self._drag_origin.x()
            dy=event.position().y()-self._drag_origin.y()
            _,_,w,h=self._image_geometry()
            self._drag_origin=None
            self._drag_delta=(0.0,0.0)
            self.unsetCursor()
            if abs(dx)+abs(dy)>=2:
                self.transformed.emit(round(dx*self.canvas[0]/max(1,w)),round(dy*self.canvas[1]/max(1,h)))
            event.accept();return
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self,event):
        if self.region_mode:
            if self._region_origin is not None:
                self._region_end=event.position()
                self.update()
            event.accept();return
        if self._resize_drag is not None:
            self._resize_position=event.position()
            self.update()
            event.accept();return
        if self._drag_origin is not None:
            self._drag_delta=(event.position().x()-self._drag_origin.x(),
                              event.position().y()-self._drag_origin.y())
            self.update()
            event.accept();return
        if not self.color_sample_mode:
            handle=self._selection_handle(event.position())
            if handle:
                self.setCursor(Qt.CursorShape.SizeBDiagCursor if handle[3] in (1,2) else Qt.CursorShape.SizeFDiagCursor)
            else:
                self.unsetCursor()
        super().mouseMoveEvent(event)

    def keyPressEvent(self,event):
        if self.region_mode and event.key()==Qt.Key.Key_Escape:
            self.region_mode=False
            self._region_origin=None
            self.unsetCursor()
            self.region_cancelled.emit()
            self.update()
            event.accept();return
        if event.key()==Qt.Key.Key_Escape and (self._resize_drag or self._drag_origin is not None):
            self._resize_drag=self._drag_origin=None
            self._drag_delta=(0.,0.)
            self.unsetCursor()
            self.update()
            event.accept();return
        if (self.pixmap is None and self.selection is None and
                event.key() in (Qt.Key.Key_Return,Qt.Key.Key_Enter,Qt.Key.Key_Space)):
            self.import_requested.emit()
            event.accept();return
        super().keyPressEvent(event)

    def paintEvent(self,event):
        p=QPainter(self)
        p.fillRect(self.rect(),QColor('#070c15'))
        editing_caption=(self.selection is not None and self.selection.kind=='text' and
                         self.caption_background is not None and
                         (self._drag_origin is not None or self.preview_text is not None))
        picture=self.caption_background if editing_caption else self.pixmap
        if picture:
            rect=self.rect()
            scaled=picture.scaled(rect.size(),Qt.AspectRatioMode.KeepAspectRatio,
                                      Qt.TransformationMode.SmoothTransformation)
            x=(rect.width()-scaled.width())//2
            y=(rect.height()-scaled.height())//2
            p.drawPixmap(x,y,scaled)
        else:
            from PySide6.QtCore import QRectF
            cx,cy=self.width()/2,self.height()/2
            compact=self.height()<145
            play=QPainterPath()
            play_y=cy-31 if compact else cy-46
            play.moveTo(cx-8,play_y-12);play.lineTo(cx+13,play_y);play.lineTo(cx-8,play_y+12);play.closeSubpath()
            p.setPen(Qt.PenStyle.NoPen);p.setBrush(QColor('#ff8126'));p.drawPath(play)
            p.setPen(QColor('#eef2f7'))
            title_font=QFont(self.font());title_font.setBold(True);title_font.setPointSize(max(11,title_font.pointSize()+2))
            p.setFont(title_font)
            title_y=cy-10 if compact else cy-29
            p.drawText(QRectF(20,title_y,self.width()-40,24 if compact else 30),
                       int(Qt.AlignmentFlag.AlignCenter),'Seu vídeo aparece aqui')
            if not compact:
                p.setFont(self.font());p.setPen(QColor('#91a6bf'))
                p.drawText(QRectF(20,cy+3,self.width()-40,25),int(Qt.AlignmentFlag.AlignCenter),
                           'Importe uma mídia para começar a edição')
            button=self._welcome_button_rect()
            p.setPen(QColor('#ff9b4e'));p.setBrush(QColor('#ff8126'))
            p.drawRoundedRect(QRectF(button),6 if compact else 7,6 if compact else 7)
            p.setPen(QColor('#24170f'))
            button_font=QFont(self.font());button_font.setBold(True);p.setFont(button_font)
            p.drawText(QRectF(button),int(Qt.AlignmentFlag.AlignCenter),'Importar vídeo')
        if self.region_mode:
            if self._region_origin is not None:
                p.setPen(QColor('#71d9fe'))
                p.setBrush(QColor(113,217,254,44))
                p.drawRect(QRectF(self._region_origin,self._region_end).normalized())
            return
        if self.selection is not None:
            from PySide6.QtCore import QRectF
            x,y,w,h=self._image_geometry()
            center,scale,angle,_,_=self._selection_geometry()
            if self._resize_drag is not None:
                factor,shift=self._resize_values(self._resize_position)
                center+=shift
                scale*=factor
            px,py=center.x(),center.y()
            if self._drag_origin is not None:
                px+=self._drag_delta[0];py+=self._drag_delta[1]
            p.save()
            p.translate(px,py)
            p.rotate(angle)
            p.setPen(QColor('#71d9fe'))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(QRectF(-w*scale*.45,-h*scale*.45,w*scale*.9,h*scale*.9))
            for hx,hy in ((-w*scale*.45,-h*scale*.45),(w*scale*.45,-h*scale*.45),
                          (-w*scale*.45,h*scale*.45),(w*scale*.45,h*scale*.45)):
                p.fillRect(QRectF(hx-3,hy-3,6,6),QColor('#f8d57a'))
            p.restore()
            if editing_caption:
                from PySide6.QtCore import QRectF
                text=(self.selection.text if self.preview_text is None else self.preview_text)
                p.save();p.setFont(QFont(getattr(self.selection,'font_family','Arial'),
                                         max(4,int(self.selection.font_size*scale*min(w/self.canvas[0],h/self.canvas[1])/1.35)),
                                         QFont.Weight.Bold))
                p.setPen(QColor(getattr(self.selection,'font_color','#FFFFFF')))
                bounds=QRectF(px-w*.43,py-h*.43,w*.86,h*.86)
                p.drawText(bounds,int(Qt.AlignmentFlag.AlignCenter|Qt.TextFlag.TextWordWrap),text)
                p.restore()
            p.setPen(QColor('#c1eaff'))
            p.drawText(int(x+5),int(y+18),'Arraste para mover · Puxe um canto para redimensionar')

    def _welcome_button_rect(self):
        from PySide6.QtCore import QRect
        width=min(144,max(116,self.width()-32))
        compact=self.height()<145
        height=30 if compact else 38
        y=self.height()//2+(16 if compact else 40)
        y=min(y,max(0,self.height()-height-4))
        return QRect((self.width()-width)//2,y,width,height)


class InfiniteTools(QScrollArea):
    """Tres copias identicas; ao cruzar limites, reposiciona invisivelmente."""
    def __init__(self,actions,parent=None):
        super().__init__(parent)
        self.setFixedHeight(52)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWidgetResizable(False)
        holder=QWidget()
        lay=QHBoxLayout(holder)
        lay.setContentsMargins(0,0,0,0)
        lay.setSpacing(5)
        self._widths=[]
        for _ in range(3):
            for label,callback in actions:
                b=QPushButton(label)
                b.setFixedHeight(37)
                w=max(84,b.sizeHint().width()+15)
                b.setFixedWidth(w)
                b.clicked.connect(callback)
                lay.addWidget(b)
                if len(self._widths)<len(actions): self._widths.append(w)
        self.cycle_width=sum(self._widths)+len(self._widths)*5
        holder.setFixedSize(self.cycle_width*3,46)
        self.setWidget(holder)
        self.horizontalScrollBar().valueChanged.connect(self._wrap)
        QTimer.singleShot(0,self._center)

    def _center(self):
        self.horizontalScrollBar().setValue(self.cycle_width)

    def _wrap(self,v):
        # Ajuste em blocos identicos, sem salto no conteudo visual.
        new=v
        if v<self.cycle_width: new=v+self.cycle_width
        elif v>=2*self.cycle_width: new=v-self.cycle_width
        if new!=v:
            sb=self.horizontalScrollBar()
            sb.blockSignals(True);sb.setValue(new);sb.blockSignals(False)

class SuggestionsDialog(QDialog):
    preview_requested=Signal(str,float,float)

    def __init__(self,findings,title='Sugestoes',parent=None,*,planning=False):
        super().__init__(parent)
        self.findings=findings
        self.setWindowTitle(title)
        # A revisão ocupa o lado direito como no editor legado, mantendo o
        # monitor principal visível para conferir a sugestão.
        parent_width=parent.width() if parent is not None else 720
        parent_height=parent.height() if parent is not None else 620
        self.resize(min(430,max(320,parent_width-24)),min(660,max(480,parent_height-28)))
        if parent is not None:
            from PySide6.QtCore import QPoint
            self.move(parent.mapToGlobal(QPoint(max(0,parent_width-self.width()-10),
                                                max(0,parent_height-self.height()-8))))
        root=QVBoxLayout(self)
        info=QLabel('ASSISTENTE LOCAL  ·  REVISÃO HUMANA')
        info.setStyleSheet('color:#ffad70;font-weight:850;font-size:12px;letter-spacing:.5px;')
        root.addWidget(info)
        description=QLabel('Confira o intervalo e o motivo. As sugestões podem cortar uma pausa '
                    'silenciosa ou acelerar gameplay sem fala; os arquivos originais permanecem intactos.')
        if planning:
            description.setText('Marque individualmente as falas que podem entrar no cálculo. '
                                'Você ainda poderá revisar as sugestões antes de cortar.')
        description.setWordWrap(True);root.addWidget(description)

        navigation=QHBoxLayout()
        self.review_position=QLabel('Sugestão 0 de 0')
        self.review_position.setStyleSheet('color:#ffab66;font-weight:750;')
        navigation.addWidget(self.review_position,1)
        self.previous_button=QPushButton('‹ Anterior')
        self.previous_button.clicked.connect(lambda:self._navigate(-1))
        navigation.addWidget(self.previous_button)
        self.next_button=QPushButton('Próxima ›')
        self.next_button.clicked.connect(lambda:self._navigate(1))
        navigation.addWidget(self.next_button)
        root.addLayout(navigation)

        card=QFrame();card.setObjectName('suggestionReviewCard')
        card.setStyleSheet('QFrame#suggestionReviewCard{background:#202329;border:1px solid #454b54;'
                           'border-left:3px solid #f5822b;border-radius:6px;}')
        card_layout=QVBoxLayout(card);card_layout.setContentsMargins(10,8,10,8);card_layout.setSpacing(4)
        interval_label=QLabel('INTERVALO SUGERIDO')
        interval_label.setStyleSheet('color:#aab2bd;font-size:9px;font-weight:800;letter-spacing:.7px;')
        card_layout.addWidget(interval_label)
        self.review_interval=QLabel('');self.review_interval.setWordWrap(True)
        self.review_interval.setStyleSheet('color:#f2f4f7;font-weight:750;font-size:13px;')
        card_layout.addWidget(self.review_interval)
        self.review_reason=QLabel('');self.review_reason.setWordWrap(True)
        self.review_reason.setTextFormat(Qt.TextFormat.PlainText)
        self.review_reason.setStyleSheet('color:#bac2cc;')
        card_layout.addWidget(self.review_reason)
        self.evidence_toggle=QToolButton()
        self.evidence_toggle.setText('Ver evidências')
        self.evidence_toggle.setCheckable(True)
        self.evidence_details=QPlainTextEdit()
        self.evidence_details.setReadOnly(True)
        self.evidence_details.setMaximumHeight(110)
        self.evidence_details.hide()
        self.evidence_toggle.toggled.connect(self.evidence_details.setVisible)
        card_layout.addWidget(self.evidence_toggle)
        card_layout.addWidget(self.evidence_details)
        self.preview_button=QPushButton('▶  Ver trecho no monitor')
        self.preview_button.setToolTip('Busca o trecho na timeline e reproduz pela prévia principal do projeto.')
        self.preview_button.clicked.connect(self._preview_current)
        card_layout.addWidget(self.preview_button)
        decision_row=QHBoxLayout()
        self.keep_button=QPushButton('✓ Manter')
        self.keep_button.setToolTip('Retira esta sugestão da seleção de cortes.')
        self.keep_button.setStyleSheet('QPushButton{background:#292e34;border:1px solid #505660;'
                                       'color:#e6ebf0;font-weight:700;padding:6px 12px;}')
        self.keep_button.clicked.connect(lambda:self._set_current(False))
        decision_row.addWidget(self.keep_button)
        self.cut_button=QPushButton('✂ Aplicar ação')
        self.cut_button.setToolTip('Inclui esta sugestão na seleção de edições a aplicar.')
        self.cut_button.setStyleSheet('QPushButton{background:#ff8126;border:1px solid #ff9a4e;'
                                      'color:#24170f;font-weight:800;padding:6px 12px;}')
        self.cut_button.clicked.connect(lambda:self._set_current(True))
        decision_row.addWidget(self.cut_button)
        card_layout.addLayout(decision_row);root.addWidget(card)

        bulk_info=QLabel('TODAS AS SUGESTÕES  ·  escolha por item ou use a seleção em massa')
        bulk_info.setStyleSheet('color:#ffad70;font-size:10px;font-weight:800;')
        root.addWidget(bulk_info)
        filters=QHBoxLayout()
        filters.addWidget(QLabel('Tipo:'))
        self.filter_type=QComboBox()
        self.filter_type.addItem('Todos os tipos','all')
        type_labels={'silencio':'Silêncio · Silero','speedup':'Gameplay sem fala · acelerar',
                     'contexto':'Contexto · análise local',
                     'repeticao':'Repetições','filler':'Vícios de fala',
                     'misto':'Corte combinado · análise local'}
        types=sorted({str(f.get('type') or 'outro') for f in findings})
        for kind in types:
            self.filter_type.addItem(type_labels.get(kind,kind.capitalize()),kind)
        filters.addWidget(self.filter_type)
        self.filter_search=QLineEdit()
        self.filter_search.setPlaceholderText('Buscar clipe, motivo ou texto…')
        self.filter_search.setClearButtonEnabled(True)
        filters.addWidget(self.filter_search,1)
        root.addLayout(filters)
        self.filter_count=QLabel('')
        self.filter_count.setObjectName('suggestionFilterCount')
        root.addWidget(self.filter_count)
        scroll=QScrollArea();scroll.setWidgetResizable(True)
        inside=QWidget();lay=QVBoxLayout(inside)
        self.checks=[]
        for f in findings:
            note=f.get('note','Silêncio detectado')
            score=(f"  |  Nota sugerida: {f['score']}/100" if f.get('type')=='contexto' and
                   f.get('score') is not None else '')
            action=('⚡ 2×' if f.get('type')=='speedup' else '✂ cortar')
            c=QCheckBox(f"{action}  {f['title']}  {f['a']:.2f}–{f['b']:.2f}s  {note}{score}")
            c.setStyleSheet('QCheckBox{spacing:8px;}')
            flags=list(f.get('risk_flags') or [])
            if f.get('requires_individual_review'):
                c.setText(c.text()+'  ·  revisar individualmente')
                flags.append('Não entra em aprovação em massa; confirme este item isoladamente.')
            if flags:c.setText(c.text()+'  ·  risco')
            c.setToolTip('Tempos relativos ao bloco selecionado, nunca ao vídeo inteiro.'+
                (('\nRiscos: '+'; '.join(str(flag) for flag in flags)) if flags else ''))
            c.setChecked(f.get('checked',False))
            lay.addWidget(c);self.checks.append(c)
        lay.addStretch();scroll.setWidget(inside);root.addWidget(scroll)
        bulk=QHBoxLayout()
        select_visible=QPushButton('✓ Marcar visíveis')
        select_visible.setToolTip('Marca todas as sugestões elegíveis nos filtros atuais. '
                                   'Mantém as marcações manuais e as de outros filtros.')
        select_visible.clicked.connect(lambda:self._set_visible(True))
        bulk.addWidget(select_visible)
        clear_visible=QPushButton('Desmarcar visíveis')
        clear_visible.clicked.connect(lambda:self._set_visible(False))
        bulk.addWidget(clear_visible)
        root.addLayout(bulk)
        bulk=QHBoxLayout()
        select_all=QPushButton('✓ Selecionar TODOS')
        select_all.setToolTip('Marca todas as sugestões elegíveis, inclusive as ocultas pelo filtro.')
        select_all.clicked.connect(lambda:self._set_all(True))
        bulk.addWidget(select_all)
        self.approve_all_button=QPushButton('✓ Aprovar e aplicar TODOS')
        self.approve_all_button.setObjectName('approveAllCuts')
        self.approve_all_button.setToolTip(
            'Aplica os cortes e as acelerações elegíveis, incluindo as marcações manuais. '
            'A edição continua reversível por Undo.')
        self.approve_all_button.setEnabled(bool(self.findings))
        self.approve_all_button.clicked.connect(self._approve_all)
        bulk.addWidget(self.approve_all_button)
        deselect=QPushButton('Desmarcar todos')
        deselect.clicked.connect(lambda:self._set_all(False))
        bulk.addWidget(deselect)
        root.addLayout(bulk)
        self.counter=QLabel('')
        self.counter.setStyleSheet('color:#a2c8ff;font-weight:bold;')
        root.addWidget(self.counter)
        self.current_index=0
        for index,cb in enumerate(self.checks):
            cb.stateChanged.connect(lambda _state,i=index:self._select_changed(i))
        self.filter_type.currentIndexChanged.connect(self._apply_filters)
        self.filter_search.textChanged.connect(self._apply_filters)
        self._apply_filters()
        self._update_count()
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|
                                  QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Aplicar apenas os marcados')
        if planning:
            buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Calcular com os marcados')
            self.approve_all_button.hide()
            select_all.hide()
            select_visible.hide()
        skip=buttons.addButton('Pular edições',QDialogButtonBox.ButtonRole.ActionRole)
        skip.setToolTip('Preserva transcrição e legendas solicitadas, sem aplicar cortes ou acelerações.')
        skip.clicked.connect(lambda:self.done(2))
        if planning:
            skip.setText('Calcular sem estas falas')
            skip.setToolTip('Calcula a duração preservando as falas que exigem revisão.')
        buttons.accepted.connect(self.accept);buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _approve_all(self):
        if not self.findings:return
        self._set_all(True)
        if self.accepted_findings():
            self.accept()

    def _preview_current(self):
        if not self.findings:return
        finding=self.findings[self.current_index]
        self.preview_requested.emit(str(finding.get('clip_id','')),
                                    float(finding.get('a',0)),float(finding.get('b',0)))

    def _set_all(self, checked: bool):
        self._set_bulk(range(len(self.checks)), checked)

    @staticmethod
    def _bulk_safe(finding):
        return (not finding.get('requires_individual_review') and not finding.get('_review_block_reason') and
                'overlaps another module suggestion' not in (finding.get('risk_flags') or []))

    def _set_visible(self,checked: bool):
        self._set_bulk(self._visible_indices(), checked)

    def _set_bulk(self, indices, checked):
        for index in indices:
            if checked and not self._bulk_safe(self.findings[index]):
                continue
            box = self.checks[index]
            box.blockSignals(True)
            box.setChecked(checked)
            box.blockSignals(False)
        self._update_count()

    def _apply_filters(self,*_):
        kind=self.filter_type.currentData()
        query=self.filter_search.text().strip().casefold()
        visible=[]
        for index,(finding,box) in enumerate(zip(self.findings,self.checks)):
            matches_type=kind=='all' or str(finding.get('type') or 'outro')==kind
            text=' '.join(str(finding.get(key,'')) for key in
                          ('title','note','a','b','text','evidence')).casefold()
            matches_text=not query or query in text
            shown=matches_type and matches_text
            box.setVisible(shown)
            if shown:visible.append(index)
        self.filter_count.setText(f'{len(visible)} de {len(self.checks)} sugestões visíveis')
        if visible and self.current_index not in visible:
            self.current_index=visible[0]
        self._update_current()

    def _visible_indices(self):
        return [index for index,box in enumerate(self.checks) if not box.isHidden()]

    def _select_changed(self,index):
        self.current_index=index
        self._update_count()

    def _navigate(self,delta):
        visible=self._visible_indices()
        if not visible:return
        current=visible.index(self.current_index) if self.current_index in visible else 0
        self.current_index=visible[(current+delta)%len(visible)]
        self._update_current()

    def _set_current(self,checked):
        if not self.checks:return
        box=self.checks[self.current_index]
        box.blockSignals(True);box.setChecked(checked);box.blockSignals(False)
        self._update_count()

    def _update_count(self, *args):
        n=sum(c.isChecked() for c in self.checks)
        visible = self._visible_indices()
        pending = sum(not self.checks[index].isChecked() and not self._bulk_safe(self.findings[index])
                      for index in visible)
        summary = f'{n} de {len(self.checks)} edições selecionadas · {len(visible)} visíveis'
        if pending:
            summary += f' · {pending} fora da seleção em massa'
        self.counter.setText(summary)
        self._update_current()

    def _update_current(self):
        total=len(self.checks)
        visible=self._visible_indices()
        if not visible:
            self.review_position.setText('Nenhuma sugestão visível')
            self.review_interval.setText('Altere os filtros para mostrar sugestões.')
            self.review_reason.setText('')
            self.evidence_toggle.hide()
            self.evidence_details.hide()
            self.previous_button.setEnabled(False);self.next_button.setEnabled(False)
            self.keep_button.setEnabled(False);self.cut_button.setEnabled(False)
            return
        if self.current_index not in visible:self.current_index=visible[0]
        finding=self.findings[self.current_index]
        if len(visible)==total:
            position=f'Sugestão {visible.index(self.current_index)+1} de {total}'
        else:
            position=(f'Sugestão {visible.index(self.current_index)+1} de '
                      f'{len(visible)} visíveis · {total} total')
        self.review_position.setText(position)
        start,end=finding.get('a',0),finding.get('b',0)
        project=getattr(self.parent(),'project',None)
        clip=project.clip(finding.get('clip_id')) if project else None
        if clip and clip.speed>0:
            left=clip.timeline_start+start/clip.speed
            right=clip.timeline_start+end/clip.speed
            interval=f"{finding.get('title','Trecho')} · {left:.2f}–{right:.2f} s na timeline"
        else:
            interval=f"{finding.get('title','Trecho')}  ·  {start:.2f}–{end:.2f}s"
        self.review_interval.setText(interval)
        blocked_reason=finding.get('_review_block_reason')
        if blocked_reason:
            self.review_reason.setText(f'Aplicação bloqueada · {blocked_reason}')
        else:
            self.review_reason.setText('Motivo da sugestão · '+str(finding.get('note','Revisão manual solicitada.')))
        details=list(dict.fromkeys(str(value) for value in
                      (*(finding.get('evidence') or ()),*(finding.get('risk_flags') or ()),
                       finding.get('_review_block_reason')) if value))
        self.evidence_details.setPlainText('\n'.join('• '+value for value in details))
        self.evidence_toggle.setVisible(bool(details))
        self.evidence_details.setVisible(bool(details) and self.evidence_toggle.isChecked())
        if finding.get('type')=='speedup':
            speed=float(finding.get('speed',2.0))
            self.cut_button.setText(f'⚡ Acelerar {speed:g}×')
            self.cut_button.setToolTip('Aplica a velocidade somente ao intervalo sem fala e reduz a duração da timeline.')
        else:
            self.cut_button.setText('✂ Cortar')
            self.cut_button.setToolTip('Inclui esta sugestão de corte na seleção a aplicar.')
        self.previous_button.setEnabled(len(visible)>1);self.next_button.setEnabled(len(visible)>1)
        self.keep_button.setEnabled(True);self.cut_button.setEnabled(True)

    def accepted_findings(self):
        return [f for f,c in zip(self.findings,self.checks) if c.isChecked()]


class TranscriptDialog(QDialog):
    def __init__(self, reports, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Transcricao - tempos das palavras salvos no projeto')
        self.resize(750, 510)
        layout=QVBoxLayout(self)
        message=QLabel('Transcricao dos blocos selecionados. Os tempos sao relativos a cada bloco. '
                       'O cache e persistente e a legenda SRT usa os tempos da timeline apos cortes.')
        message.setWordWrap(True)
        layout.addWidget(message)
        edit=QTextEdit(self)
        edit.setReadOnly(True)
        sections=[]
        for r in reports:
            lines=[f"[{w['start']:.2f}-{w['end']:.2f}] {w['text']}" for w in r['words']]
            sections.append(f"=== {r['title']} - {len(r['words'])} palavras ===\n" + '\n'.join(lines))
        edit.setPlainText('\n\n'.join(sections) or '(Nenhuma palavra reconhecida)')
        layout.addWidget(edit)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class MainWindow(QMainWindow,FxActions):
    def __init__(self):
        super().__init__()
        install_wheel_policy(QApplication.instance())
        _register_windows_ui_fonts()
        self.project=Project()
        self.history=[]
        self.future=[]
        self._clip_clipboard=[]
        self._voice_adjustment_clipboard=None
        self.selected_ids=[]
        self._voice_eq_snapshot_pending=False
        self.active_track_id=self.project.tracks[0].id
        self.workers=set()
        self._autosave_task=None
        self._recovery_id=uuid4().hex
        self._recovery_state=None
        self._recovery_origin=('',None)
        self._recovery_serial=0
        self._recovery_pool=QThreadPool(self)
        self._recovery_pool.setMaxThreadCount(1)
        self._project_io_lock=threading.Lock()
        self._closing=False
        self._open_error_dialogs=set()
        self._ai_busy=False
        self.active_task=None
        self._clipper_dialog=None
        self._clipper_task=None
        self.media_cache={}
        self.active_clip_id=None
        self._pending_source_ms=None
        self._preview_token=0
        self._render_seq=0
        self._preview_files=[]
        self._playback_snapshot = None
        self._playback_settings = (640, 24)
        self._preview_next_pending = False
        self._review_preview_end = None
        # Sugestões permanecem disponíveis para revisão manual se o diálogo
        # for fechado; o passo Revisar do fluxo legado pode reabri-las.
        self._pending_review_findings = copy.deepcopy(self.project.review_queue) or None
        self._pending_review_title = self.project.review_title
        self._auto_key=True
        self._selected_keyfield='scale' 
        self.setWindowTitle(f'BerofelStudio — Studio {__version__} · Prévia Contínua')
        # Usa a area real DISPONIVEL do monitor em coordenadas Qt/DPI,
        # em vez de fixar uma resolucao que pode sair das bordas.
        screen=QApplication.primaryScreen()
        if screen:
            available=screen.availableGeometry()
            w=max(1,available.width()-18)
            h=max(1,available.height()-18)
            self._screen_available_width=w
            self.resize(min(1360,w),min(850,h))
            self.setMinimumSize(min(630,w),min(490,h))
        else:
            self._screen_available_width=1200
            self.resize(1200,760)
            self.setMinimumSize(630,490)
        self._build()
        self._hide_auxiliary_scrollbars()
        self._restore_ui_state()
        self.live=LivePreview(self)
        self.live.frame_ready.connect(self._live_frame)
        self.live.position_changed.connect(self._live_position)
        self.live.playing_changed.connect(self._live_state)
        self.live.status_changed.connect(self.statusBar().showMessage)
        self.live.failed.connect(self._live_error)
        self.live.voice_control_failed.connect(self._live_voice_control_error)
        self.live.reached_end.connect(lambda:self.statusBar().showMessage('Fim da timeline.'))
        self.live.next_requested.connect(self._prepare_next_preview_window)
        self._frame_debounce=QTimer(self)
        self._frame_debounce.setSingleShot(True)
        self._frame_debounce.setInterval(230)
        self._frame_debounce.timeout.connect(self._render_static_on_seek)
        self._theme()
        self._fit_timeline_toolbar()
        self._shortcuts()
        self.refresh()
        self.autosave=QTimer(self)
        self.autosave.timeout.connect(self._autosave)
        self.autosave.start(10_000)
        self._recovery_debounce=QTimer(self)
        self._recovery_debounce.setSingleShot(True)
        self._recovery_debounce.timeout.connect(self._autosave)

    def _hide_auxiliary_scrollbars(self):
        """Keep content scrollable while reserving visible bars for the timeline."""
        for area in self.findChildren(QAbstractScrollArea):
            if area in (self.timeline.view,self.props_scroll):
                continue
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def _pane_minimum(self,preferred):
        # Reserva handles e margens mesmo em telas pequenas/DPI alto.
        budget=max(80,int((self._screen_available_width-32)/3))
        return min(int(preferred),budget)

    def resizeEvent(self,event):
        super().resizeEvent(event)
        tabs=getattr(self,'side_tabs',None)
        if tabs is not None:
            minimum=self._pane_minimum(150)
            if tabs.minimumWidth()!=minimum:tabs.setMinimumWidth(minimum)
            self._apply_compact_tabs(event.size().width()<1180)

    def _apply_compact_tabs(self,compact):
        if not hasattr(self,'side_tabs'):return
        labels=('IA','Clipes','Voz','Leg.') if compact else (
            'Assistente IA','Propriedades','🎙 Narração','Legendas')
        full=('Assistente IA','Propriedades','Narração','Legendas')
        for index,(label,name) in enumerate(zip(labels,full)):
            self.side_tabs.setTabText(index,label)
            self.side_tabs.setTabToolTip(index,name)
            self.side_tabs.setTabWhatsThis(index,name)

    def _build(self):
        root=QWidget();self.setCentralWidget(root)
        outer=QVBoxLayout(root)
        outer.setContentsMargins(7,7,7,7)
        outer.setSpacing(5)
        self.header=StudioHeader(__version__,self)
        self.project_name=self.header.project_name
        self.header.project_action.connect(self._header_project_action)
        self.header.stage_requested.connect(self._header_stage_action)
        self.process_panel=ProcessPanel(self.header,compact=True)
        self.header.set_task_widget(self.process_panel)
        outer.addWidget(self.header)

        actions=[('Importar',self.import_media),('+ Bloco',self.add_media),
                 ('+ Texto',self.add_title),('+ Camada',self.add_track),
                 ('Dividir [Ctrl+K]',self.split_at_cursor),('Excluir [Del]',self.delete_clips),
                 ('Desfazer',self.undo),('Refazer',self.redo),
                 ('Ajustar timeline',self.fit_timeline),
                 ('Marcador [M]',self.add_marker),
                 ('Fechar lacunas por camada…',self.choose_gap_layer),
                 ('Ripple excluir',self.ripple_delete_selected),
                 ('Roll · ajustar emenda',self.roll_edit_selected),
                 ('Dissolvência',self.make_transition),
                 ('Agrupar',self.group_selected),('Separar áudio',self.separate_audio),
                 ('Vincular seleção ao Chroma Key',self.link_selected_chroma_fill),
                 ('Criar proxies',self.create_proxies),
                 ('⚙ Ações IA · escolher alcance',self.open_actions),
                 ('▶ Edição completa · marcar funções',self.open_actions),
                 ('Somente transcrever',self.transcribe_selected),
                 ('Somente silêncios · Silero',self.analyze_intelligent),
                 ('Vícios de linguagem · análise local',self.analyze_semantic),
                 ('Legenda automática',lambda:self.execute_modular('subtitles')),
                 ('Exportar SRT do alcance',lambda:self.execute_modular('srt')),
                 ('Exportar WAV da timeline',self.export_audio),
                 ('Silêncios FFmpeg · alternativo',self.analyze_silence),
                 ('Quadro final',self.render_current_frame),
                 ('Prévia MP4 (reserva)',self.preview_mp4_fallback),
                 ('🎨 Cor e recorte',self.open_color_controls),
                 ('🎙 Narração Qwen3 Base',self.open_narration)]
        self.tools=InfiniteTools(actions)
        outer.addWidget(self.tools)
        self.tools.setVisible(False)

        self.workspace_splitter=QSplitter(Qt.Orientation.Vertical)
        self.workspace_splitter.setObjectName('workspaceSplitter')
        self.workspace_splitter.setChildrenCollapsible(False)
        self.workspace_splitter.setHandleWidth(6)
        outer.addWidget(self.workspace_splitter,1)
        editor_area=QWidget()
        editor_layout=QVBoxLayout(editor_area)
        editor_layout.setContentsMargins(0,0,0,0)
        editor_layout.setSpacing(5)

        self.horizontal=QSplitter(Qt.Orientation.Horizontal)
        self.horizontal.setChildrenCollapsible(False)
        self.horizontal.setHandleWidth(5)
        editor_layout.addWidget(self.horizontal,1)

        self.tool_scroll=QScrollArea()
        self.tool_scroll.setObjectName('timelineToolScroll')
        self.tool_scroll.setWidgetResizable(True)
        self.tool_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tool_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tool_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tool_scroll.setFixedHeight(38)
        self.timeline_tool_holder=QWidget()
        self.timeline_tool_layout=QHBoxLayout(self.timeline_tool_holder)
        self.timeline_tool_layout.setContentsMargins(2,0,2,0)
        self.timeline_tool_layout.setSpacing(3)
        self.timeline_tool_buttons=[]
        self.tool_scroll.setWidget(self.timeline_tool_holder)
        self.tool_rail=self.tool_scroll  # compatibilidade com atalhos/temas antigos

        # Biblioteca lateral: categorias e filtros ficam na UI; arquivos e
        # operações editoriais permanecem no projeto canônico atual.
        self.library=LibraryDock(self)
        self.library.setMinimumWidth(self._pane_minimum(160))
        self.media_list=self.library.media_list
        self.library.import_requested.connect(self.import_media)
        self.library.relink_requested.connect(self.relink_selected_media)
        self.library.marker_activated.connect(self.seek_to)
        self.media_list.itemDoubleClicked.connect(lambda _:self.add_media())
        self.library.add_nav_button('actions','Ações','⚙',self.open_actions)
        self.library.add_nav_button('narration','Narração','🎙',self.open_narration)
        self.library.add_nav_button('captions','Legendas','T',self.open_captions)
        self.library.add_nav_button('transitions','Transições','⇄',self.open_transitions)
        self.library.add_nav_button('fx','FX','✦',self.open_fx)
        self.library.transition_requested.connect(self.make_transition)
        self.library.fx.requested.connect(self.apply_fx)
        self.library.fx.preview_requested.connect(self.preview_library_fx)
        self.library.fx.vulkan.clicked.connect(self.enable_vulkan_fx)
        self.horizontal.addWidget(self.library)

        # Preview central: stream composto (FFmpeg + Qt); MP4 é só fallback.
        center=QWidget();cl=QVBoxLayout(center);cl.setContentsMargins(5,5,5,5)
        preview_heading=self._section('PRÉVIA')
        preview_heading.setObjectName('previewHeading')
        preview_heading.setWordWrap(False)
        preview_top=QHBoxLayout()
        preview_top.addWidget(preview_heading,1)
        preview_top.addWidget(QLabel('Formato'))
        self.aspect_ratio=QComboBox()
        self.aspect_ratio.setObjectName('projectAspectRatio')
        self._aspect_sizes=(
            ('16:9 · 1920×1080',(1920,1080)),('9:16 · 1080×1920',(1080,1920)),
            ('16:9 · 1280×720',(1280,720)),('9:16 · 720×1280',(720,1280)),
            ('1:1 · 1080×1080',(1080,1080)),('4:5 · 1080×1350',(1080,1350)),
            ('16:9 · 2560×1440',(2560,1440)),('16:9 · 3840×2160',(3840,2160)),
            ('4:3 · 1440×1080',(1440,1080)),('21:9 · 2560×1080',(2560,1080)),
        )
        for label,size in self._aspect_sizes:self.aspect_ratio.addItem(label,size)
        self.aspect_ratio.addItem('Personalizado…',None)
        self.aspect_ratio.activated.connect(self.set_project_aspect)
        preview_top.addWidget(self.aspect_ratio)
        cl.addLayout(preview_top)
        self.preview_stack=QStackedWidget()
        self.preview_image=PreviewImage()
        self.preview_image.import_requested.connect(self.import_media)
        self.preview_image.transformed.connect(self.move_in_preview)
        self.preview_image.resized.connect(self.zoom_in_preview)
        self.preview_image.color_sampled.connect(self._accept_chroma_sample)
        self.preview_image.region_selected.connect(self._accept_chroma_region)
        self.preview_image.region_cancelled.connect(self._cancel_chroma_tracking)
        self.preview_image.caption_background_requested.connect(self._prepare_caption_background)
        self.video=QVideoWidget()
        self.preview_stack.addWidget(self.preview_image)
        self.preview_stack.addWidget(self.video)
        self.preview_stack.setCurrentWidget(self.preview_image)
        cl.addWidget(self.preview_stack,1)
        self.transport=PreviewTransport(self)
        self.transport.play_requested.connect(self.toggle_play)
        self.transport.seek_requested.connect(self._transport_seek)
        self.transport.frame_step_requested.connect(self.step_frame)
        self.transport.final_frame_requested.connect(self.render_current_frame)
        self.transport.volume_changed.connect(self.set_preview_volume)
        cl.addWidget(self.transport)
        # Aliases preservam o contrato interno da janela e do modo reserva.
        self.play_button=self.transport.play_button
        self.preview_quality=self.transport.quality
        self.final_frame=self.transport.final_frame_button
        self.time_label=self.transport.time_label
        self.player=QMediaPlayer(self)
        self.audio=QAudioOutput(self)
        self.audio.setVolume(.85)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        center.setMinimumWidth(self._pane_minimum(180))
        self.horizontal.addWidget(center)

        # Propriedades fixas na direita. Conteudo interno quebra verticalmente.
        self.props_scroll=QScrollArea()
        self.props_scroll.setWidgetResizable(True)
        self.props_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.props_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.props_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.props_inner=QWidget()
        self.props_layout=QVBoxLayout(self.props_inner)
        self.props_layout.setContentsMargins(7,5,7,5)
        self.props_layout.setSpacing(7)
        self.props_scroll.setWidget(self.props_inner)
        self.props_scroll.setMinimumWidth(0)
        self.side_tabs=QTabWidget()
        self.actions_panel=ActionsPanel(self)
        self.actions_panel.on_execute=self.execute_modular
        self.actions_panel.on_execute_plan=lambda actions:self.execute_automatic_cleanup(actions,direct_apply=True)
        self.actions_panel.on_clipper=self.open_clipper
        target_button=QPushButton('Prévia por duração-alvo…')
        target_button.clicked.connect(self._open_duration_preview)
        self.actions_panel.widget().layout().insertWidget(4,target_button)
        self.side_tabs.addTab(self.actions_panel, 'Assistente IA')
        self.side_tabs.addTab(self.props_scroll, 'Propriedades')
        self.narration_panel=NarrationPanel(self)
        self.narration_panel.on_generate=self.generate_narration_ui
        self.narration_panel.on_add_last_to_timeline=self.add_last_narration_to_timeline
        self.narration_panel.multivoice_panel.on_generate=self.generate_multivoice_ui
        self.narration_panel.multivoice_panel.on_regenerate=self.regenerate_multivoice_line
        self.narration_panel.multivoice_panel.on_script_changed=self.update_multivoice_script
        self.narration_panel.multivoice_panel.on_export=self.export_multivoice_script
        self.narration_panel.on_prepare_voice=self.prepare_narration_voice
        self.narration_panel.on_transcribe_reference=self.transcribe_narration_reference
        self.narration_panel.on_verify_last=self.verify_last_narration
        self.narration_panel.on_compare_identity=self.compare_last_narration_identity
        self.narration_panel.on_regenerate_segment=self.regenerate_narration_segment_ui
        self.narration_panel.on_use_transcript=self.use_selected_transcript
        self.narration_panel.on_voice_eq_begin=self.begin_voice_eq_edit
        self.narration_panel.on_voice_eq_change=self.apply_voice_eq_edit
        self.narration_panel.on_voice_speed_change=self.set_narration_speed
        self.narration_panel.on_copy_voice_adjustments=self.copy_voice_adjustments
        self.narration_panel.on_paste_voice_adjustments=self.paste_voice_adjustments
        self.side_tabs.addTab(self.narration_panel, '🎙 Narração')
        self.captions_panel=CaptionPanel(self)
        self.captions_panel.caption_selected.connect(self.select_caption_from_panel)
        self.captions_panel.add_requested.connect(self.add_caption_from_panel)
        self.captions_panel.apply_text_requested.connect(self.apply_caption_text)
        self.captions_panel.property_changed.connect(self.change_caption_property)
        self.captions_panel.preview_text_changed.connect(self.preview_caption_text)
        self.captions_panel.preset_requested.connect(self.apply_caption_preset)
        self.captions_panel.preset_all_requested.connect(self.apply_caption_preset_all)
        self.side_tabs.addTab(self.captions_panel, 'Legendas')
        self.director_panel=DirectorPanel(self)
        self.side_tabs.addTab(self.director_panel,'Diretor')
        self.install_fx_stack()
        self._apply_compact_tabs(self.width()<1180)
        self.narration_panel.setMinimumWidth(0)
        self.narration_panel.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Expanding)
        self.side_tabs.setMinimumWidth(self._pane_minimum(150))
        self.side_tabs.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Expanding)
        self.horizontal.addWidget(self.side_tabs)
        self.horizontal.setSizes([250,720,320])
        # Nenhum painel troca de posicao ao reduzir janela.

        # O progresso compacto vive no cabeçalho; não reduz altura do preview
        # nem altera o espaço reservado à timeline.
        self.workspace_splitter.addWidget(editor_area)

        # A timeline e uma area independente, horizontal linear e multilinha.
        timeline_box=QWidget()
        bl=QVBoxLayout(timeline_box)
        bl.setContentsMargins(2,2,2,2)
        bl.setSpacing(4)
        bar=QHBoxLayout()
        timeline_heading=self._section('TIMELINE | CAMADAS LIVRES')
        timeline_heading.setObjectName('timelineHeading')
        timeline_heading.setWordWrap(False)
        bar.addWidget(timeline_heading)
        bar.addWidget(self.tool_scroll,1)
        close_gaps_button=QPushButton('Fechar lacunas')
        close_gaps_button.setToolTip('Escolha uma camada para fechar as lacunas. Shift+J usa a seleção.')
        close_gaps_button.clicked.connect(self.choose_gap_layer)
        bar.addWidget(close_gaps_button)
        bar.addStretch()
        self.track_combo=QComboBox()
        self.track_combo.setMinimumWidth(92)
        self.track_combo.currentIndexChanged.connect(self._choose_active_track)
        bar.addWidget(QLabel('Inserir em:'))
        bar.addWidget(self.track_combo)
        plus=QPushButton('+ Camada')
        plus.clicked.connect(self.add_track)
        bar.addWidget(plus)
        add=QPushButton('+ Texto')
        add.clicked.connect(self.add_title)
        bar.addWidget(add)
        bl.addLayout(bar)
        # Ferramentas compactas ficam ao lado do cabeçalho da timeline.
        self.select_tool_btn=QToolButton();self.select_tool_btn.setText('↖ V')
        self.select_tool_btn.setObjectName('timelineSelectTool')
        self.select_tool_btn.setCheckable(True);self.select_tool_btn.setChecked(True)
        self.select_tool_btn.setToolTip('Selecionar e mover clipes ou ajustar suas bordas [V]')
        self.select_tool_btn.setAccessibleName('Selecionar [V]')
        self.select_tool_btn.clicked.connect(self.activate_select)
        self._add_timeline_tool(self.select_tool_btn)
        self.blade_tool_btn=QToolButton();self.blade_tool_btn.setText('✂ B')
        self.blade_tool_btn.setObjectName('timelineBladeTool')
        self.blade_tool_btn.setCheckable(True)
        self.blade_tool_btn.setToolTip('Ativar a lâmina; clique num clipe para dividir [B]')
        self.blade_tool_btn.setAccessibleName('Lâmina [B]')
        self.blade_tool_btn.clicked.connect(self.activate_blade)
        self._add_timeline_tool(self.blade_tool_btn)
        self.slide_tool_btn=QToolButton();self.slide_tool_btn.setText('↔ G')
        self.slide_tool_btn.setObjectName('timelineSlideTool')
        self.slide_tool_btn.setCheckable(True)
        self.slide_tool_btn.setToolTip('Arraste um clipe entre vizinhos contíguos; mantém a sequência [G]')
        self.slide_tool_btn.setAccessibleName('Slide [G]')
        self.slide_tool_btn.clicked.connect(self.activate_slide)
        self._add_timeline_tool(self.slide_tool_btn)
        self.snap_btn=QToolButton();self.snap_btn.setText('🧲')
        self.snap_btn.setCheckable(True);self.snap_btn.setChecked(True)
        self.snap_btn.setToolTip('Encaixar na cabeça de reprodução, cortes e marcadores [S]')
        self.snap_btn.setAccessibleName('Ímã de encaixe [S]')
        self.snap_btn.toggled.connect(self.toggle_snapping)
        self._add_timeline_tool(self.snap_btn)
        tool_specs=[
            ('✂ Dividir','✂',self.split_at_cursor),
            ('Ripple apagar','RIP',self.ripple_delete_selected),
            ('Roll emenda','ROL',self.roll_edit_selected),
            ('Slide numérico ±s','±s',self.slide_edit_selected),
            ('Slip da fonte','SLP',self.slip_selected),
            ('Keyframe','KF',self.add_keyframe),
            ('Dissolvência','DIS',self.make_transition),
            ('Marcador','M',self.add_marker),
            ('Agrupar','AGR',self.group_selected),
            ('Desagrupar','DES',self.ungroup_selected),
            ('Vincular ao Chroma Key','CK',self.link_selected_chroma_fill),
            ('Fechar lacunas por camada','J',self.choose_gap_layer),
            ('Separar áudio','A/V',self.separate_audio),
            ('Proxy leve','PRX',self.create_proxies),
            ('Reduzir zoom','−',lambda:self.zoom_timeline(1/1.25)),
            ('Aumentar zoom','+',lambda:self.zoom_timeline(1.25)),
            ('Página anterior','‹',lambda:self.pan_timeline_page(-1)),
            ('Próxima página','›',lambda:self.pan_timeline_page(1)),
            ('Ajustar timeline [F]','F',self.fit_timeline),
        ]
        for title,label,fn in tool_specs:
            btn=QToolButton();btn.setText(label)
            if title=='Página anterior':
                btn.setToolTip('Rolar a timeline uma página para a esquerda')
                btn.setAccessibleName('Rolar timeline para a esquerda')
            elif title=='Próxima página':
                btn.setToolTip('Rolar a timeline uma página para a direita')
                btn.setAccessibleName('Rolar timeline para a direita')
            else:
                btn.setToolTip(title)
                btn.setAccessibleName(title)
            if title=='Slide numérico ±s':
                btn.setObjectName('timelineSlideNumeric')
                btn.setToolTip('Slide numérico em segundos: move o clipe entre os vizinhos e preserva a duração da sequência.')
                btn.setAccessibleName('Ajustar Slide numericamente em segundos')
            elif title=='Vincular ao Chroma Key':
                btn.setToolTip('Vincular dois blocos sobrepostos ao Chroma Key [Ctrl+Shift+K]')
            btn.clicked.connect(fn)
            self._add_timeline_tool(btn)
        self.timeline_tool_layout.addStretch(1)
        hint2=QLabel('V Selecionar  ·  B Cortar  ·  Ctrl+clique Seleção múltipla  ·  +/− na barra: Zoom')
        hint2.setToolTip('Roda para rolar na vertical. Ctrl+roda para rolar na horizontal. '
                         'J/K/L: voltar, pausar e reproduzir. Vírgula/ponto: quadro anterior/próximo.')
        hint2.setWordWrap(True)
        hint2.setObjectName('hint')
        bl.addWidget(hint2)
        self.timeline=TimelineWidget()
        self.timeline.selected_changed.connect(self.selection_changed)
        self.timeline.transition_dropped.connect(self._drop_transition)
        self.timeline.transition_resized.connect(self._resize_fx_transition)
        self.timeline.effect_dropped.connect(self.drop_effect)
        self.timeline.director_dropped.connect(self._drop_director_preset)
        self.timeline.seek_requested.connect(lambda at:self.seek_to(at,allow_beyond=True))
        queued=Qt.ConnectionType.QueuedConnection
        self.timeline.clip_move_requested.connect(self.move_clip,queued)
        self.timeline.clip_trim_requested.connect(self.trim_clip,queued)
        self.timeline.slide_requested.connect(self._slide_dragged,queued)
        self.timeline.split_requested.connect(self.split_on_blade,queued)
        self.timeline.media_dropped.connect(self.on_media_drop)
        self.timeline.track_change_requested.connect(self.track_action)
        self.timeline.mode_changed.connect(self._mode_status)
        self.timeline.context_action_requested.connect(self.timeline_context_action)
        self.timeline.batch_move_requested.connect(self.batch_move,queued)
        self.timeline.volume_keyframe_changed.connect(self.move_volume_keyframe,queued)
        self.timeline.volume_keyframe_delete_requested.connect(self.delete_volume_keyframe_at,queued)
        self.timeline.audio_fade_changed.connect(self.set_audio_fade,queued)
        self.timeline.keyframe_time_changed.connect(self.move_keyframe_time,queued)
        self.timeline.keyframe_delete_requested.connect(self.delete_keyframe_at,queued)
        self.timeline.play_toggle_requested.connect(self.toggle_play)
        bl.addWidget(self.timeline,1)
        self.workspace_splitter.addWidget(timeline_box)
        self.workspace_splitter.setStretchFactor(0,3)
        self.workspace_splitter.setStretchFactor(1,2)
        self.workspace_splitter.setSizes([420,320])
        self.statusBar().showMessage('Pronto. ▶ reproduz todas as camadas; use 640px para melhor desempenho.')

    def _transport_seek(self,value):
        if value==float('inf'):
            self.seek_to(self.project.duration)
        elif value==0:
            self.seek_to(0.)
        else:
            self.nudge_playhead(value)

    def set_preview_volume(self,value):
        value=max(0.,min(1.,float(value)))
        self.audio.setVolume(value)
        if hasattr(self,'live'):self.live.set_volume(value)

    def _header_project_action(self,action):
        callback={'new':self.new_project,'open':self.open_project,'save':self.save_project,
                  'recovery':self.manage_project_recovery,
                  'reset_layout':self.restore_default_layout}.get(action)
        if callback:callback()

    def restore_default_layout(self):
        """Recupera proporções usáveis sem tocar no conteúdo do projeto."""
        self.horizontal.setSizes([250,720,320])
        self.workspace_splitter.setSizes([420,320])
        self.side_tabs.setCurrentIndex(0)
        self.timeline.view.pps=21.0
        self.timeline.view.update()
        self._save_ui_state()
        self.statusBar().showMessage('Layout padrão restaurado. O conteúdo do projeto não foi alterado.',5000)

    def _header_stage_action(self,stage):
        self.header.set_stage(stage)
        if stage=='import':
            self.import_media()
        elif stage=='analyze':
            self.open_actions()
        elif stage=='review':
            if self._pending_review_findings:
                self._show_pending_review()
            else:
                self.open_actions()
                self.header.set_stage('review')
                self.statusBar().showMessage(
                    'As sugestões são revisadas antes de aplicar cortes. Não há cortes pendentes; '
                    'escolha uma ação na aba Ações IA para analisar.')
        elif stage=='export':
            self.export_video()

    def _preview_review_finding(self,clip_id,source_start,source_end):
        """Audiciona uma sugestão no player canônico sem abrir outro decoder."""
        clip=self.project.clip(clip_id)
        if clip is None or clip.speed<=0:
            self.statusBar().showMessage('O bloco desta sugestão não está mais na timeline.')
            return
        self.selected_ids=[clip.id]
        self.refresh(self.selected_ids)
        # A margem ajuda a avaliar a fala que antecede o trecho marcado.
        source_offset=max(0.,min(clip.end-clip.start,float(source_start)-.65))
        timeline_position=clip.timeline_start+source_offset/clip.speed
        self.seek_to(timeline_position)
        self.toggle_play()
        source_end_offset=max(0.,min(clip.end-clip.start,float(source_end)))
        self._review_preview_end=clip.timeline_start+source_end_offset/clip.speed
        self.statusBar().showMessage(
            f'Prévia da sugestão · {max(0.,source_end-source_start):.2f}s · '
            'reprodução pela composição principal. Use Espaço para pausar.')

    def _theme(self):
        self.setStyleSheet('''
        QWidget{background:#181b20;color:#eef0f3;font-family:'Segoe UI';font-size:12px;}
        QMainWindow,QSplitter{background:#101216;}
        QLabel#brand{font-size:17px;font-weight:900;color:#ff9a4c;}
        QLabel#hint{color:#8b9db3;font-size:11px;}
        QPushButton,QToolButton{background:#272b31;border:1px solid #42474f;border-radius:5px;padding:5px 7px;}
        QPushButton:hover,QToolButton:hover{background:#383d45;border-color:#e17b35;}
        QToolButton#timelineSelectTool:checked,QToolButton#timelineBladeTool:checked,
        QToolButton#timelineSlideTool:checked{
            background:#38271b;color:#ffb370;border-color:#f5822b;font-weight:750;}
        QPushButton:pressed{background:#493321;}
        QListWidget{background:#121519;border:1px solid #383d45;border-radius:5px;}
        QListWidget::item{padding:7px 5px;}
        QListWidget::item:selected{background:#653c21;}
        QScrollBar:horizontal{background:transparent;height:0px;margin:0;border:0;}
        QScrollBar:vertical{background:transparent;width:0px;margin:0;border:0;}
        QScrollBar#narrationPanelVerticalScrollBar:vertical{
            background:#14181e;width:10px;margin:1px;border:1px solid #30343b;}
        QScrollBar#narrationPanelVerticalScrollBar::handle:vertical{
            background:#59616b;border:1px solid #6b737e;border-radius:4px;min-height:28px;}
        QScrollBar#narrationPanelVerticalScrollBar::handle:vertical:hover{background:#77818d;}
        QScrollBar#timelineHorizontalScrollBar:horizontal{background:#14181e;height:12px;}
        QScrollBar#timelineVerticalScrollBar:vertical{background:#14181e;width:12px;}
        QScrollBar::handle:horizontal,QScrollBar::handle:vertical{
            background:#454b54;border:1px solid #59616b;border-radius:4px;min-width:24px;min-height:24px;}
        QScrollBar::handle:horizontal:hover,QScrollBar::handle:vertical:hover{background:#626b77;}
        QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal,
        QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{
            background:#202329;border:0;width:12px;height:12px;}
        QScrollBar::add-page:horizontal,QScrollBar::sub-page:horizontal,
        QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:#171a1f;}
        QScrollArea{border:0;}
        QSlider::groove:horizontal{height:5px;background:#41464e;}
        QSlider::handle:horizontal{background:#ff8126;width:12px;margin:-5px 0;}
        QProgressBar{text-align:center;border:1px solid #494e56;border-radius:4px;}
        QProgressBar::chunk{background:#f5822b;}
        QSplitter::handle{background:#383d45;}
        QFrame#processDock{background:#202329;border:1px solid #42474f;border-radius:6px;}
        QFrame#processDock QLabel{background:transparent;}
        QFrame#timelineToolRail{background:#14181e;border:1px solid #30343b;border-radius:6px;}
        QLabel#timelineToolHeading{color:#aeb5bf;font-size:9px;font-weight:800;letter-spacing:.4px;}
        QToolButton#timelineToolScroll{background:transparent;}
        QWidget#taskProgressSlot{background:transparent;}

        QWidget#studioHeader{background:#111720;border:1px solid #283443;border-radius:6px;}
        QLabel#brandMark{background:#151b1e;border:1px solid #33404a;border-radius:8px;padding:0;}
        QLabel#brandName{color:#f3f6fa;font-size:14px;font-weight:900;letter-spacing:1px;}
        QLabel#brandVersion{color:#8e9baa;font-size:9px;font-weight:700;letter-spacing:.6px;}
        QLabel#projectName{color:#e1e8f0;font-weight:650;}
        QLabel#localStatus{color:#a8edc2;background:#183628;border:1px solid #356649;
            border-radius:9px;padding:4px 9px;font-size:10px;font-weight:700;}
        QWidget#studioHeader QPushButton#workflowStage{background:transparent;color:#9daaba;
            border:1px solid #303b49;border-radius:13px;padding:2px 12px;font-weight:700;}
        QWidget#studioHeader QPushButton#workflowStage:hover{color:#fff1e6;border-color:#db7528;background:#30251d;}
        QWidget#studioHeader QPushButton#workflowStage:checked{color:#ffb370;border-color:#f5822b;background:#38271b;}
        QWidget#studioHeader QPushButton#workflowStage[stageState="complete"]{
            color:#d9e3ed;border-color:#566879;background:#202a36;}
        QFrame#workflowConnector{background:#3c4654;border:0;}
        QFrame#workflowConnector[completed="true"]{background:#ff8126;}
        QWidget#studioHeader QPushButton#quietAction{background:#202a36;border:1px solid #364454;
            border-radius:5px;padding:4px 9px;}
        QWidget#studioHeader QPushButton#quietAction:hover{border-color:#ed8c45;}
        QWidget#studioHeader QPushButton#primaryAction{background:#ff8126;color:#24170f;
            border:1px solid #ff9a4e;border-radius:5px;padding:4px 15px;font-weight:800;}
        QWidget#studioHeader QPushButton#primaryAction:hover{background:#ffa04d;}
        QWidget#studioHeader QToolButton#projectMenu{background:transparent;border:1px solid #364454;
            border-radius:5px;padding:4px 9px;}
        QWidget#studioHeader QToolButton#projectMenu:hover{border-color:#ed8c45;background:#202a36;}

        QWidget#previewTransport{background:#202329;border:1px solid #383d45;border-radius:5px;}
        QWidget#previewTransport QPushButton#transportButton{background:transparent;border:1px solid transparent;
            border-radius:4px;padding:2px 7px;min-height:28px;color:#d7dbe1;font-weight:650;}
        QWidget#previewTransport QPushButton#transportButton:hover{background:#30343a;border-color:#5c626a;}
        QWidget#previewTransport QPushButton#playPrimary{background:#ff8126;color:#24170f;
            border:1px solid #ff9a4e;border-radius:18px;min-height:34px;min-width:38px;
            padding:0;font-size:15px;font-weight:900;}
        QWidget#previewTransport QPushButton#playPrimary:hover{background:#ffa04d;}
        QLabel#transportTime{background:transparent;color:#ffab66;font-family:'Cascadia Mono','Consolas';
            font-size:12px;font-weight:750;}
        QLabel#volumeLabel{background:transparent;color:#aeb5bf;font-size:9px;font-weight:700;}
        QWidget#previewTransport QComboBox#previewQuality{min-height:27px;padding:1px 5px;}
        QWidget#previewTransport QSlider#previewVolume::handle:horizontal{width:11px;background:#ff8126;}

        QWidget#inspectorGroup{background:#202329;border:1px solid #383d45;border-radius:5px;}
        QToolButton#inspectorGroupButton{background:#24282e;color:#f0f2f5;border:0;
            border-radius:4px;text-align:left;padding:6px 8px;font-weight:750;}
        QToolButton#inspectorGroupButton:hover{background:#30343a;color:#ffb370;}
        QWidget#inspectorGroupBody{background:transparent;border:0;}

        QFrame#libraryDock{background:#171a1f;border:1px solid #30343b;border-radius:6px;}
        QFrame#libraryRail{background:#121519;border-right:1px solid #30343b;}
        QToolButton#libraryNavButton{background:transparent;color:#aeb5bf;border:1px solid transparent;
            border-radius:5px;padding:4px 1px;font-size:9px;font-weight:650;}
        QToolButton#libraryNavButton:hover{background:#282d34;color:#fff;border-color:#474d56;}
        QToolButton#libraryNavButton:checked{background:#38271b;color:#ffad70;border-color:#f5822b;}
        QLabel#libraryHeading{color:#ffad70;font-size:11px;font-weight:800;letter-spacing:.6px;}
        QLabel#libraryHint{color:#9da5af;font-size:10px;}
        QLabel#libraryCount{color:#9da5af;font-size:10px;}
        QPushButton#libraryPrimary{background:#ff8126;color:#24170f;border:1px solid #ff9a4e;
            border-radius:5px;padding:5px 7px;font-weight:750;}
        QPushButton#libraryPrimary:hover{background:#ffa04d;}
        QTabWidget::pane{background:#181b20;border:1px solid #30343b;border-radius:4px;}
        QTabBar::tab{background:#202329;color:#aeb5bf;border:1px solid #30343b;
            padding:6px 9px;min-height:24px;}
        QTabBar::tab:hover{color:#f4f5f6;border-color:#8a542e;}
        QTabBar::tab:selected{background:#38271b;color:#ffb370;border-bottom:2px solid #f5822b;font-weight:750;}

        QLineEdit,QDoubleSpinBox,QSpinBox,QComboBox,QTextEdit{
            border:1px solid #494e56;border-radius:4px;padding:4px;background:#121519;}
        ''')

    @staticmethod
    def _section(text):
        label=QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet('color:#ffad70;font-weight:800;')
        return label

    def _fit_timeline_toolbar(self):
        # A barra é horizontal e compacta; texto completo permanece no tooltip.
        for button in self.timeline_tool_buttons:
            button.setMinimumWidth(0)
            button.setMaximumWidth(36)
            button.setFixedSize(32,30)
        self.timeline_tool_holder.adjustSize()

    def _add_timeline_tool(self, button):
        button.setFixedSize(32,30)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.timeline_tool_layout.addWidget(button)
        self.timeline_tool_buttons.append(button)

    @staticmethod
    def _ui_settings():
        return QSettings(QSettings.Format.IniFormat,QSettings.Scope.UserScope,
                         'Berofel','BerofelStudio')

    def set_project_aspect(self,index):
        index=int(index)
        if not 0<=index<self.aspect_ratio.count():return
        size=self.aspect_ratio.itemData(index)
        if size is None:
            width,ok=QInputDialog.getInt(self,'Formato personalizado','Largura (px):',
                int(self.project.width),16,8192,1)
            if not ok:return
            height,ok=QInputDialog.getInt(self,'Formato personalizado','Altura (px):',
                int(self.project.height),16,8192,1)
            if not ok:return
            size=(width,height)
        width,height=map(int,size)
        if (width,height)==(self.project.width,self.project.height):return
        self.snapshot()
        self.project.width,self.project.height=width,height
        self.refresh(self.selected_ids)
        self.statusBar().showMessage(
            f'Formato do projeto atualizado para {width}×{height}; mídia e timeline preservadas. Ctrl+Z desfaz.')

    def _restore_ui_state(self):
        settings=self._ui_settings()
        geometry=settings.value('ui/window_geometry')
        if geometry:
            try:self.restoreGeometry(geometry)
            except (TypeError,RuntimeError):pass
        raw=settings.value('ui/panel_sizes',[])
        if isinstance(raw,str):raw=raw.split(',')
        try:sizes=[int(value) for value in raw]
        except (TypeError,ValueError):sizes=[]
        if len(sizes)==4 and any(value>0 for value in sizes):
            sizes=sizes[1:]  # migra proporções salvas antes da remoção da faixa lateral
        if len(sizes)==3 and any(value>0 for value in sizes):
            self.horizontal.setSizes(sizes)
        raw_workspace=settings.value('ui/workspace_sizes',[])
        if isinstance(raw_workspace,str):raw_workspace=raw_workspace.split(',')
        try:workspace_sizes=[int(value) for value in raw_workspace]
        except (TypeError,ValueError):workspace_sizes=[]
        if len(workspace_sizes)==2 and any(value>0 for value in workspace_sizes):
            self.workspace_splitter.setSizes(workspace_sizes)
        try:
            quality=int(settings.value('ui/preview_quality',0))
            if 0<=quality<self.preview_quality.count():
                self.preview_quality.setCurrentIndex(quality)
            tab=int(settings.value('ui/inspector_tab',0))
            if 0<=tab<self.side_tabs.count():
                self.side_tabs.setCurrentIndex(tab)
            volume=max(0,min(100,int(settings.value('ui/preview_volume',85))))
            self.transport.volume.setValue(volume)
            zoom=float(settings.value('ui/timeline_zoom',21.0))
            if .2<=zoom<=TIMELINE_MAX_ZOOM:
                self.timeline.view.pps=zoom
            raw_snap=settings.value('ui/timeline_snapping',True)
            snapping=(raw_snap if isinstance(raw_snap,bool)
                      else str(raw_snap).strip().casefold() not in ('0','false','off','no'))
            self.snap_btn.setChecked(snapping)
        except (TypeError,ValueError):
            pass

    def _save_ui_state(self):
        settings=self._ui_settings()
        settings.setValue('ui/window_geometry',self.saveGeometry())
        settings.setValue('ui/panel_sizes',self.horizontal.sizes())
        settings.setValue('ui/workspace_sizes',self.workspace_splitter.sizes())
        settings.setValue('ui/preview_quality',self.preview_quality.currentIndex())
        settings.setValue('ui/preview_volume',self.transport.volume.value())
        settings.setValue('ui/inspector_tab',self.side_tabs.currentIndex())
        settings.setValue('ui/timeline_zoom',self.timeline.view.pps)
        settings.setValue('ui/timeline_snapping',self.snap_btn.isChecked())
        settings.sync()

    def _shortcuts(self):
        shortcuts=[('Ctrl+I',self.import_media),('Ctrl+S',self.save_project),
                   ('Ctrl+O',self.open_project),('Ctrl+N',self.new_project),
                   ('Ctrl+C',self.copy_selected_clips),('Ctrl+X',self.cut_selected_clips),
                   ('Ctrl+V',self.paste_clips),
                   ('Ctrl+Z',self.undo),('Ctrl+Y',self.redo),
                   ('Delete',self.delete_clips),
                   ('Ctrl+K',self.split_at_cursor),
                   ('Ctrl+Shift+Delete',self.ripple_delete_selected),
                   ('Shift+J',self.close_selected_gaps),
                   ('Ctrl+G',self.group_selected),('Ctrl+Shift+G',self.ungroup_selected),
                   ('Ctrl+Shift+K',self.link_selected_chroma_fill),
                   ('M',self.add_marker),('F',self.fit_timeline),
                   ('S',lambda:self.snap_btn.setChecked(not self.snap_btn.isChecked())),
                   ('J',lambda:self.nudge_playhead(-2)),('K',self.pause_playback),
                   ('L',self.play_forward),(',',lambda:self.step_frame(-1)),
                   ('.',lambda:self.step_frame(1))]
        editing_shortcuts={'Ctrl+C','Ctrl+X','Ctrl+V','Ctrl+Z','Ctrl+Y','Delete','Ctrl+K',
                           'Ctrl+Shift+Delete','Shift+J','Ctrl+G','Ctrl+Shift+G','Ctrl+Shift+K'}
        self._shortcut_actions={}
        for text,fn in shortcuts:
            action=QAction(self)
            action.setObjectName('shortcut_'+text.replace('+','_').replace(',','comma').replace('.','period'))
            action.setShortcut(QKeySequence(text))
            edit_command=text in editing_shortcuts
            def dispatch(_checked=False,callback=fn,guard_edit=edit_command):
                if guard_edit:
                    focus=QApplication.focusWidget()
                    if focus and any(focus.inherits(name) for name in
                            ('QLineEdit','QTextEdit','QPlainTextEdit','QAbstractSpinBox','QComboBox')):
                        return
                callback()
            action.triggered.connect(dispatch)
            self._shortcut_actions[text]=action
            if text in ('J','K','L',',','.','M','F','S','Ctrl+C','Ctrl+X','Ctrl+V','Shift+J'):
                action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
                self.timeline.addAction(action)
            else:
                self.addAction(action)

    def open_actions(self):
        self.actions_panel.set_context(self.project,self.selected_ids,self.active_track_id,
                                       self.timeline.view.cursor_time)
        self.side_tabs.setCurrentWidget(self.actions_panel)
        self.header.set_stage('analyze')

    def open_narration(self):
        self.side_tabs.setCurrentWidget(self.narration_panel)

    def open_captions(self):
        self.captions_panel.set_context(self.project,self.selected_ids)
        self.side_tabs.setCurrentWidget(self.captions_panel)
        self.library.show_page('media')
        self.statusBar().showMessage('Painel de legendas aberto: selecione uma legenda ou escreva uma nova.')

    def open_transitions(self):
        self.library.show_page('transitions')
        self.statusBar().showMessage('Arraste uma transição da biblioteca para a timeline.')

    def select_caption_from_panel(self,clip_id):
        clip=self.project.clip(str(clip_id))
        if not clip or clip.kind!='text':return
        self.selected_ids=[clip.id]
        self.refresh([clip.id])
        self.side_tabs.setCurrentWidget(self.captions_panel)

    def add_caption_from_panel(self,text):
        if not str(text).strip():
            self.statusBar().showMessage('Escreva o texto da legenda no painel antes de adicionar.')
            self.captions_panel.text_edit.setFocus()
            return
        at=max(0.,self.timeline.view.cursor_time)
        self.snapshot()
        clip=create_manual_caption(self.project,str(text),at,at+3.0)
        preset_index=int(self._ui_settings().value('captions/default_preset', 0) or 0)
        if 0 < preset_index <= len(CAPTION_PRESETS):
            self._apply_caption_style_to_clip(clip, preset_index, snapshot=False)
        self.refresh([clip.id])
        self.side_tabs.setCurrentWidget(self.captions_panel)
        self.statusBar().showMessage('Legenda adicionada no playhead; Ctrl+Z para desfazer.')

    def apply_caption_text(self,clip_id,text):
        clip=self.project.clip(str(clip_id))
        if not clip or clip.kind!='text':return
        if clip.id not in self.selected_ids:
            self.selected_ids=[clip.id]
        self.change_prop('text',str(text))
        self.side_tabs.setCurrentWidget(self.captions_panel)

    def change_caption_property(self,clip_id,field,value):
        clip=self.project.clip(str(clip_id))
        if not clip or clip.kind!='text':return
        if clip.id not in self.selected_ids:
            self.selected_ids=[clip.id]
        self.change_prop(str(field),value)
        self.side_tabs.setCurrentWidget(self.captions_panel)

    def preview_caption_text(self,clip_id,text):
        if self.selected_ids==[str(clip_id)]:
            self.preview_image.set_preview_text(str(text))

    def apply_caption_preset(self,index):
        index=int(index)
        if not 1 <= index <= len(CAPTION_PRESETS):return
        self._ui_settings().setValue('captions/default_preset', index)
        if len(self.selected_ids)!=1:
            self.statusBar().showMessage(
                f'Estilo padrão definido: {CAPTION_PRESETS[index-1][0]}. Será usado em novas legendas.')
            return
        clip=self.project.clip(self.selected_ids[0])
        if not clip or clip.kind!='text' or not self.project.track_is_editable(clip.track_id):return
        self.snapshot()
        self._apply_caption_style_to_clip(clip, index, snapshot=False)
        self.refresh([clip.id])
        self.side_tabs.setCurrentWidget(self.captions_panel)

    def apply_caption_preset_all(self,index):
        index=int(index)
        if not 1<=index<=len(CAPTION_PRESETS):return
        captions=[clip for clip in self.project.clips
                  if clip.kind=='text' and self.project.track_is_editable(clip.track_id)]
        self._ui_settings().setValue('captions/default_preset',index)
        if not captions:
            self.statusBar().showMessage('Não há legendas em faixas editáveis para estilizar.')
            return
        self.snapshot()
        for clip in captions:self._apply_caption_style_to_clip(clip,index)
        self.refresh([clip.id for clip in captions])
        self.side_tabs.setCurrentWidget(self.captions_panel)
        self.statusBar().showMessage(
            f'Estilo {CAPTION_PRESETS[index-1][0]} aplicado a {len(captions)} legenda(s). Ctrl+Z desfaz.')

    @staticmethod
    def _apply_caption_style_to_clip(clip, index, snapshot=False):
        apply_style(clip,int(index))

    def use_selected_transcript(self):
        """Extrai apenas palavras dos clipes selecionados, conforme tempo atual."""
        selected=set(self.selected_ids)
        # O escopo da aba Ações IA pode ser faixa ou projeto, sem seleção.
        # O texto livre de narração continua independente de qualquer escopo.
        try:
            _, targets = self.actions_panel.selection()
            words_for_scope=scoped_cues(self.project,targets)
            text=' '.join(cue[2] for cue in words_for_scope)
        except ValueError:
            text=''
        if not text:
            words=[w for w in timeline_words(self.project) if w['clip_id'] in selected]
            text=' '.join(w['text'] for w in words)
        else:
            words=text.split()
        if not words:
            QMessageBox.information(self,'Texto da transcrição',
                'Não há transcrição nesses blocos. Use Transcrever IA primeiro, ou digite o texto livremente.')
            return
        self.narration_panel.set_text(text)
        self.open_narration()
        self.statusBar().showMessage(f'{len(words)} palavras da transcrição carregadas na narração.')

    def generate_narration_ui(self, request: NarrationRequest, add_to_timeline: bool):
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Batata Quente',
                'Já há um processo de IA em andamento. Gere a narração após sua conclusão.')
            return
        try:
            validate_request(request.text, request.voice, request.language, request.consent)
        except (ValueError, FileNotFoundError, PermissionError) as exc:
            QMessageBox.warning(self,'Narração Qwen3-TTS',str(exc))
            return
        from dataclasses import replace
        request=replace(request,project_path=self.project.path)
        position=self.timeline.view.cursor_time
        self._ai_busy=True
        self.narration_panel.busy(True)
        engine_label=({'qwen3-tts-native-q4':'Qwen Turbo Q4 · 6 threads experimental',
                       'qwen3-tts-native-q4-balanced':'Qwen Equilibrado Q4 · 8 threads experimental',
                       'qwen3-tts-purec-mixed':f'Qwen Turbo Pure C Mixer (mixed CPU) · {request.thread_count or 6} threads experimental',
                       'qwen3-tts-purec-int8':'Qwen Equilibrado Pure C INT8 · 6 threads experimental'}
                      .get(request.engine,'Qwen3-TTS Base local'))
        self.statusBar().showMessage(f'Batata Quente: {engine_label} gerando em processo isolado...')
        def ready(result):
            path=result['path']
            duration=result['duration']
            conditioning_mode=result.get('conditioning_mode')
            if conditioning_mode is None and request.engine in (
                    'qwen3-tts-purec-mixed','qwen3-tts-purec-int8',
                    'qwen3-tts-native-q4','qwen3-tts-native-q4-balanced'):
                conditioning_mode='speaker-embedding-only'
            self.narration_panel.set_result(path,duration,result['cache_hit'],
                result.get('engine',''),result.get('threads'),result.get('title',''),
                result.get('reference_window'),conditioning_mode,
                result.get('source_text',''),result.get('spoken_text',''),
                request.voice,request.consent,request,
                narrative_interpretation=result.get('narrative_interpretation'),
                bvi_result=result)
            self._register_narration_media(path)
            if add_to_timeline:
                self.add_last_narration_to_timeline(path,duration,result['title'],position)
            else:
                self.statusBar().showMessage('Narração WAV salva. Clique em Ouvir para conferir.')
        task=self._task(generate_narration,ready,request,label=f'{engine_label} · narração')
        if task is None:
            self._ai_busy=False
            self.narration_panel.busy(False)
            return
        def finish():
            self._ai_busy=False
            self.narration_panel.busy(False)
        task.signals.finished.connect(finish)

    def regenerate_narration_segment_ui(self, audio_path: str,
                                        request: NarrationRequest,
                                        segment_index: int):
        """Regenerate one manifest-verified narration span without touching the source WAV."""
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Regenerar trecho',
                'Aguarde o processamento atual antes de regenerar um trecho.')
            self.narration_panel.busy(False)
            return
        from berofel.services.narration_service import regenerate_narration_segment
        panel=self.narration_panel
        prior_text=panel.last_spoken_text
        prior_title=panel.last_title
        self._ai_busy=True
        panel.busy(True)

        def ready(result):
            path=result['path']
            panel.set_result(path,result['duration'],False,request.engine,
                request.thread_count,f'{prior_title} · trecho {segment_index + 1} regenerado',
                conditioning_mode=('speaker-embedding-only'
                    if request.engine in ('qwen3-tts-purec-mixed','qwen3-tts-purec-int8',
                                          'qwen3-tts-native-q4','qwen3-tts-native-q4-balanced')
                    else 'audio+transcript'),
                source_text=request.text,spoken_text=prior_text,
                voice_reference_path=request.voice,voice_consent=request.consent,
                request=request,
                narrative_interpretation=(result.get('generated_segment') or {}).get(
                    'narrative_interpretation'),
                bvi_result=result.get('generated_segment'))
            self._register_narration_media(path)
            panel.status.setText(
                f'Trecho {segment_index + 1} regenerado. As demais amostras foram preservadas. '
                'O WAV original continua disponível; a nova versão foi salva separadamente.')
            self.statusBar().showMessage('Trecho regenerado em um novo WAV, sem substituir o original.')

        task=self._task(regenerate_narration_segment,ready,audio_path,request,
            segment_index,label='Qwen3-TTS · regeneração seletiva de narração')
        if task is None:
            self._ai_busy=False
            panel.busy(False)
            return
        task.signals.finished.connect(lambda:(setattr(self,'_ai_busy',False),panel.busy(False)))

    def verify_last_narration(self, audio_path: str, expected_text: str):
        """Explicitly verify a completed narration with local Parakeet TDT."""
        panel=self.narration_panel
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Verificar narração',
                'Aguarde a tarefa atual terminar antes de verificar o áudio com Parakeet.')
            panel.set_quality_check_busy(False)
            return
        from berofel.services.voice_intelligence.quality_inspector import (
            inspect_generated_wav_with_parakeet,
        )
        def inspect(path,text,control=None,stage=None):
            return inspect_generated_wav_with_parakeet(
                path,text,control=control,stage=stage,threads=4)
        def ready(result):
            panel.set_quality_result(result)
            self.statusBar().showMessage(
                f"Verificação Parakeet concluída · WER {result['word_error_rate']:.1%} · "
                f"CER {result['character_error_rate']:.1%}; revise a transcrição e o áudio.")
        task=self._task(inspect,ready,audio_path,expected_text,
            label='Verificar texto da narração · Parakeet TDT v3 ONNX INT8/CPU',
            finish_before_success=True)
        if task is None:
            panel.set_quality_check_busy(False)
            return
        task.signals.finished.connect(lambda:panel.set_quality_check_busy(False))

    def compare_last_narration_identity(self, audio_path: str, reference_path: str,
                                        engine: str, threads: int | None,
                                        consent: bool):
        """Run an explicit Pure C x-vector diagnostic and restore its server."""
        panel=self.narration_panel
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Comparar identidade vocal',
                'Aguarde a tarefa atual terminar antes de comparar as vozes.')
            panel.set_identity_check_busy(False)
            return
        if engine not in ('qwen3-tts-purec-mixed','qwen3-tts-purec-int8'):
            panel.set_identity_check_busy(False)
            QMessageBox.information(self,'Comparar identidade vocal',
                'A comparação exige uma narração gerada pelo backend Pure C selecionado.')
            return
        from berofel.services.qwen3_purec_tts import compare_generated_voice_identity
        def compare(path, reference, selected_engine, thread_count, authorized,
                    control=None, stage=None):
            result=compare_generated_voice_identity(
                reference, path, consent=authorized, engine=selected_engine,
                thread_count=thread_count, control=control, stage=stage)
            try:
                from berofel.services.voice_intelligence.bvi34_integration import diagnose_pair
                result['bvi34_diagnostic']=diagnose_pair(
                    reference,path,cosine_similarity=result.get('cosine_similarity'))
            except Exception as exc:
                # BVI 3.4 is an optional read-only diagnostic. Its failure must
                # not discard the existing Pure C comparison or change audio.
                result['bvi34_diagnostic']={
                    'status':'unavailable','calibration_status':'pending',
                    'reason':type(exc).__name__, 'audio_modified':False,
                    'profile_modified':False, 'autoplay':False}
            return result
        def ready(result):
            panel.set_identity_result(result)
            self.statusBar().showMessage(
                'Diagnóstico BVI 3.4 concluído; calibração pendente. '
                'O escore x-vector é auxiliar e não calibrado.')
        task=self._task(compare,ready,audio_path,reference_path,engine,threads,consent,
            label='Comparar x-vectors · Qwen3 Pure C · CPU')
        if task is None:
            panel.set_identity_check_busy(False)
            return
        task.signals.finished.connect(lambda:panel.set_identity_check_busy(False))

    def _refresh_media_library(self):
        """Refresh visible media references without stopping the transport."""
        if not hasattr(self,'library'):
            return
        library=[];seen=set()
        for source in [*self.project.media,*(clip.source for clip in self.project.clips if clip.source)]:
            key=str(Path(source).resolve()).casefold()
            if key not in seen:
                seen.add(key);library.append(source)
        self.library.set_media(library)

    def _register_narration_media(self,path):
        """Keep a completed WAV in the project's media bin, even before insertion."""
        source=str(Path(path).resolve())
        if not any(str(Path(item).resolve()).casefold()==source.casefold()
                   for item in self.project.media):
            self.project.media.append(source)
        self._refresh_media_library()
        return source

    def add_last_narration_to_timeline(self,path,duration,title=None,position=None):
        """Insert an existing generated WAV; this path never invokes the TTS engine."""
        source=Path(str(path))
        if not source.is_file():
            QMessageBox.warning(self,'Adicionar narração','O WAV da última narração não está disponível.')
            return
        try:
            duration=float(duration)
        except (TypeError,ValueError):
            duration=0.0
        if duration<=0:
            import wave
            try:
                with wave.open(str(source),'rb') as wav:
                    duration=wav.getnframes()/max(1,wav.getframerate())
            except (OSError,wave.Error):
                QMessageBox.warning(self,'Adicionar narração','Não foi possível ler a duração do WAV.')
                return
        if position is None:
            position=max(0.0,float(self.timeline.view.cursor_time))
        self.snapshot()
        narration_track=next((track for track in self.project.tracks
                              if track.name=='Narração' and not track.locked),None)
        if narration_track is None:
            narration_track=self.project.add_track('Narração',0)
        self.active_track_id=narration_track.id
        source_path=str(source.resolve())
        clip=Clip(source=source_path,start=0,end=duration,title=title or source.stem,
                  track_id=narration_track.id,timeline_start=float(position),
                  kind='audio',include_audio=True,source_length=duration)
        self.project.add_clip(clip)
        self._register_narration_media(source_path)
        self.refresh([clip.id])
        self.open_narration()
        self.statusBar().showMessage(f'Narração existente adicionada à timeline ({duration:.1f}s); nenhuma nova síntese foi executada.')

    def generate_multivoice_ui(self, script):
        """Queue one script serially by voice and place its WAVs in narrative order."""
        panel = self.narration_panel.multivoice_panel
        if not self.project.path:
            self.save_project()
            if not self.project.path:
                return
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self, 'Batata Quente',
                                    'Aguarde o processo atual antes de gerar este roteiro.')
            return
        if not self.project.narration_script_is_editable(script.id):
            QMessageBox.information(self, 'Gerar roteiro',
                                    'Desbloqueie as camadas deste roteiro antes de gerar ou inserir as falas.')
            return
        try:
            from berofel.services.multivoice_narration import profile_ids_used_by_script
            used_profile_ids = profile_ids_used_by_script(script)
            profiles = {profile_id: panel.voice_profiles.get(profile_id)
                        for profile_id in used_profile_ids}
        except (OSError, ValueError, KeyError, PermissionError) as exc:
            QMessageBox.warning(self, 'Perfis de voz', str(exc))
            return
        from berofel.services.multivoice_narration import (
            MultiVoiceScript, save_script_checkpoint, script_generation_fingerprint,
        )
        is_resume = any(item.get('id') == script.id for item in self.project.narration_scripts)
        script.title = script.title or 'Roteiro multivozes'
        if not is_resume:
            script.timeline_start = max(0.0, float(self.timeline.view.cursor_time))
        script_path = self.project.path
        if script_path:
            from berofel.services.narration_service import persistent_folder
            output_root = persistent_folder(script_path) / 'roteiros' / script.id
            script.checkpoint_path = str(output_root / 'roteiro.json')
            try:
                save_script_checkpoint(script, script_path)
            except OSError as exc:
                QMessageBox.warning(self, 'Salvar roteiro',
                                    f'Não foi possível preparar o checkpoint do roteiro: {exc}')
                return
        generation_script = MultiVoiceScript.from_dict(script.to_dict())
        generation_fingerprint = script_generation_fingerprint(generation_script)
        from uuid import uuid4
        run_checkpoint = (output_root / 'runs' /
                          f'{generation_fingerprint}_{uuid4().hex}.json')
        self.snapshot()
        self.project.narration_scripts = [item for item in self.project.narration_scripts
                                          if item.get('id') != script.id]
        self.project.narration_scripts.append(script.to_dict())
        if self.project.path:
            self._save_at(self.project.path)
        self._ai_busy = True
        self.narration_panel.busy(True)
        panel.set_busy(True)
        panel.status.setText('Preparando fila agrupada por personagem…')
        def run(progress=None, control=None, stage=None):
            return generate_script_audio(generation_script, profiles, script_path, control=control,
                                         progress=progress, stage=stage,
                                         checkpoint_path=str(run_checkpoint))
        def ready(result):
            latest_data = next((item for item in self.project.narration_scripts
                                if item.get('id') == result.id), None)
            if latest_data is None:
                raise RuntimeError('O roteiro foi removido enquanto a IA trabalhava. '
                                   'Os WAVs já gerados permanecem no cache e não foram inseridos.')
            latest_script = MultiVoiceScript.from_dict(latest_data)
            if script_generation_fingerprint(latest_script) != generation_fingerprint:
                raise RuntimeError('O roteiro ou as vozes mudaram durante a geração. '
                                   'O resultado antigo não foi aplicado; revise e gere novamente.')
            script_clips = [clip for clip in self.project.clips
                            if clip.narration_script_id == result.id]
            if any(not self.project.track_is_editable(clip.track_id)
                   for clip in script_clips):
                raise RuntimeError('Uma camada do roteiro foi bloqueada durante a geração. '
                                   'Desbloqueie-a e tente inserir os WAVs concluídos.')
            self.snapshot()
            track_id = latest_script.track_id or (script_clips[0].track_id if script_clips else '')
            track = self.project.track(track_id) if track_id else None
            if track is None:
                track = self.project.add_track(f'Diálogo · {result.title}', 0)
            if track.locked:
                raise RuntimeError('A camada do roteiro está bloqueada; os WAVs concluídos '
                                    'foram mantidos, mas não inseridos na timeline.')
            result.title = latest_script.title
            result.voices = copy.deepcopy(latest_script.voices)
            result.track_id = track.id
            result.timeline_start = latest_script.timeline_start
            cursor = result.timeline_start
            clips = []
            line_by_id = {line.id: line for line in result.lines}
            gaps = result.gaps_after()
            for line in sorted(result.lines, key=lambda item: item.number):
                if line.status != 'generated' or not Path(line.audio_path).is_file():
                    continue
                existing = next((item for item in script_clips
                                 if item.narration_line_id == line.id), None)
                if existing:
                    old_start = existing.timeline_start
                    old_end = existing.timeline_end
                    delta = line.duration - existing.duration
                    if (abs(delta) > .001 and
                            not self.project.reflow_narration_script_after_replacement(
                                result.id, existing.id, old_start, old_end, delta)):
                        raise RuntimeError('Não foi possível ajustar as falas seguintes com segurança.')
                    insert_at = old_start
                else:
                    insert_at = cursor
                    insertion_delta = line.duration + gaps[line.id]
                    if (insertion_delta > 0 and
                            not self.project.reflow_narration_script_after_replacement(
                                result.id, '', insert_at, insert_at, insertion_delta)):
                        raise RuntimeError('Não foi possível abrir espaço para esta fala na timeline.')
                clip, _created = self.project.upsert_narration_line_clip(
                    script_id=result.id, line_id=line.id, source=line.audio_path,
                    duration=line.duration,
                    title=f'{line.number:03d} · {line.character_name or line.voice_id}',
                    track_id=track.id, timeline_start=insert_at, voice_id=line.voice_id)
                if clip is None:
                    raise RuntimeError('A camada de uma fala foi bloqueada durante a inserção.')
                line.clip_id = clip.id
                if line.audio_path not in self.project.media:
                    self.project.media.append(line.audio_path)
                clips.append(clip)
                cursor = clip.timeline_end + gaps[line.id]
            result.lines = [line_by_id[line.id] for line in sorted(result.lines, key=lambda item:item.number)]
            checkpoint_warning = ''
            if self.project.path:
                try:
                    save_script_checkpoint(result, self.project.path)
                except OSError as exc:
                    checkpoint_warning = f' · checkpoint pendente: {exc}'
            self.project.narration_scripts = [item for item in self.project.narration_scripts
                                              if item.get('id') != result.id]
            self.project.narration_scripts.append(result.to_dict())
            self.refresh([clips[0].id] if clips else [])
            if self.project.path:
                self._save_at(self.project.path)
            panel.set_active_script(result)
            generated_audio = sum(line.synthesized_seconds for line in result.lines)
            inference_seconds = sum(line.generation_seconds for line in result.lines)
            rtf = (f'RTF de síntese {inference_seconds / generated_audio:.2f}' if generated_audio
                   else 'fila atendida pelo cache')
            used_profiles = {result.voices[line.voice_id]['profile_id']
                             for line in result.lines if line.voice_id in result.voices}
            telemetry = (f' · {result.engine_id} · {rtf} · primeira fala disponível '
                         f'{result.first_audio_ready_seconds:.1f}s · fila {result.total_seconds:.1f}s')
            if result.engine_id in ('qwen3-tts-native-q4','qwen3-tts-native-q4-balanced'):
                telemetry += (f' · perfis preparados {result.profile_preparation_seconds:.1f}s'
                              f' · carga única {result.model_load_seconds:.1f}s')
            panel.status.setText(f'{len(clips)} falas geradas em {len(used_profiles)} perfil(is). '
                                 'Os WAVs estão separados e ordenados na timeline.' + telemetry +
                                 checkpoint_warning)
            self.statusBar().showMessage(f'Roteiro concluído: {len(clips)} falas em {track.name}.')
        task = self._task(run, ready, label=f'Qwen3 · roteiro multivozes · {script.engine_id}')
        if task is None:
            self._ai_busy = False
            self.narration_panel.busy(False)
            panel.set_busy(False)
            return
        task.signals.progress.connect(lambda done, total: panel.show_progress(int(done), int(total)))
        task.signals.stage.connect(lambda stage: panel.status.setText(str(stage)))
        def finish():
            self._ai_busy = False
            self.narration_panel.busy(False)
            panel.set_busy(False)
        task.signals.finished.connect(finish)

    def regenerate_multivoice_line(self, script, line_id: str, new_text: str):
        panel = self.narration_panel.multivoice_panel
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self, 'Batata Quente',
                                    'Aguarde o processo atual antes de regenerar esta fala.')
            return
        current_data = next((item for item in self.project.narration_scripts
                             if item.get('id') == script.id), None)
        if not current_data:
            QMessageBox.warning(self, 'Editar fala', 'O roteiro não está salvo neste projeto.')
            return
        from berofel.services.multivoice_narration import (
            MultiVoiceScript, update_line_text, generate_script_audio,
            save_script_checkpoint,
        )
        from berofel.services.narration_service import persistent_folder
        from uuid import uuid4
        import copy as _copy
        current = MultiVoiceScript.from_dict(current_data)
        original = next((line for line in current.lines if line.id == line_id), None)
        clip = next((item for item in self.project.clips
                     if item.narration_script_id == current.id and
                     item.narration_line_id == line_id), None)
        if original is None:
            QMessageBox.warning(self, 'Editar fala',
                                'Não encontrei essa fala no roteiro salvo.')
            return
        anchor_start = (clip.timeline_start if clip else
                        self._multivoice_line_position(current, line_id))
        old_end = clip.timeline_end if clip else anchor_start
        if (clip and not self.project.track_is_editable(clip.track_id)) or (
                not clip and current.track_id and
                not self.project.track_is_editable(current.track_id)):
            QMessageBox.information(self, 'Editar fala',
                                    'A camada desta fala está bloqueada. Desbloqueie-a para regenerar.')
            return
        if not self.project.can_reflow_narration_script(
                current.id, clip.id if clip else '', anchor_start, old_end):
            QMessageBox.information(self, 'Editar fala',
                                    'Uma fala seguinte está em camada bloqueada; desbloqueie as camadas do roteiro para manter a sequência.')
            return
        work = MultiVoiceScript.from_dict(current.to_dict())
        line = next(item for item in work.lines if item.id == line_id)
        update_line_text(work, line_id, new_text)
        work.lines = [line]
        # Isolate only this run's checkpoint. Keep the script ID so synthesis
        # cache entries stay in the canonical script folder and can be reused.
        run_root = persistent_folder(self.project.path) / 'roteiros' / current.id / 'runs'
        run_checkpoint = run_root / f'regenerate_{line_id}_{uuid4().hex}.json'
        profile_id = work.voices[line.voice_id]['profile_id']
        profiles = {profile_id: panel.voice_profiles.get(profile_id)}
        panel.set_busy(True)
        self._ai_busy = True
        def run(progress=None, control=None, stage=None):
            return generate_script_audio(work, profiles, self.project.path,
                                         control=control, progress=progress, stage=stage,
                                         checkpoint_path=str(run_checkpoint))
        def ready(result):
            nonlocal clip, current, current_data, original
            replacement = result.lines[0]
            if replacement.status != 'generated' or not Path(replacement.audio_path).is_file():
                raise RuntimeError('A nova fala não passou na validação; o áudio anterior foi mantido.')
            current_data = next((item for item in self.project.narration_scripts
                                 if item.get('id') == current.id), None)
            if not current_data:
                raise RuntimeError('O roteiro foi removido enquanto a fala era gerada; '
                                   'o áudio aprovado foi mantido.')
            latest = MultiVoiceScript.from_dict(current_data)
            latest_line = next((item for item in latest.lines if item.id == line_id), None)
            if (latest_line is None or latest_line.text != original.text
                    or latest_line.voice_id != original.voice_id
                    or latest.engine_id != work.engine_id
                    or latest.reading_mode != work.reading_mode
                    or latest.sampling_profile != work.sampling_profile
                    or latest.voices.get(latest_line.voice_id, {}).get('profile_id')
                    != work.voices.get(latest_line.voice_id, {}).get('profile_id')):
                raise RuntimeError('O texto, a voz ou o perfil mudou durante a geração. '
                                   'O resultado antigo não foi aplicado; gere novamente com os dados atuais.')
            current = latest
            original = latest_line
            original.leading_quiet = replacement.leading_quiet
            original.trailing_quiet = replacement.trailing_quiet
            clip = next((item for item in self.project.clips
                         if item.narration_script_id == current.id
                         and item.narration_line_id == line_id), None)
            old_start = clip.timeline_start if clip else anchor_start
            if not clip:
                old_start = self._multivoice_line_position(current, line_id)
            old_end = clip.timeline_end if clip else old_start
            old_duration = clip.duration if clip else 0.0
            delta = replacement.duration - old_duration
            if not self.project.can_reflow_narration_script(
                    current.id, clip.id if clip else '', old_start, old_end):
                raise RuntimeError('A sequência do roteiro foi bloqueada durante a geração. '
                                    'Desbloqueie as camadas e tente novamente; o áudio anterior foi mantido.')
            if (clip is None and current.track_id
                    and not self.project.track_is_editable(current.track_id)):
                raise RuntimeError('A camada do roteiro foi bloqueada durante a geração. '
                                    'Desbloqueie-a e tente novamente; o áudio anterior foi mantido.')
            self.snapshot()
            if clip is None:
                lane = self.project.track(current.track_id) if current.track_id else None
                if lane is None:
                    lane = self.project.add_track(f'Diálogo · {current.title}', 0)
                    current.track_id = lane.id
                clip = Clip(source=replacement.audio_path, start=0.0,
                            end=replacement.duration, title=f'{original.number:03d} · {original.voice_id}',
                            track_id=lane.id, timeline_start=old_start, kind='audio',
                            include_audio=True, source_length=replacement.duration,
                            narration_script_id=current.id, narration_line_id=line_id,
                            narration_voice_id=original.voice_id)
                self.project.add_clip(clip)
                delta += current.gaps_after()[line_id]
            clip.source = replacement.audio_path
            clip.start = 0.0
            clip.end = replacement.duration
            clip.source_length = replacement.duration
            if not self.project.reflow_narration_script_after_replacement(
                    current.id, clip.id, old_start, old_end, delta):
                raise RuntimeError('Não foi possível reposicionar as falas seguintes com segurança.')
            original.text = new_text.strip()
            original.status = 'generated'
            original.audio_path = replacement.audio_path
            original.duration = replacement.duration
            original.cache_key = replacement.cache_key
            original.error = ''
            original.clip_id = clip.id
            original.generation_seconds = replacement.generation_seconds
            original.synthesized_seconds = replacement.synthesized_seconds
            original.leading_quiet = replacement.leading_quiet
            original.trailing_quiet = replacement.trailing_quiet
            original.model_load_seconds = replacement.model_load_seconds
            original.profile_prepare_seconds = replacement.profile_prepare_seconds
            original.first_audio_seconds = replacement.first_audio_seconds
            original.cache_hit = replacement.cache_hit
            current.total_seconds = result.total_seconds
            current.first_audio_ready_seconds = result.first_audio_ready_seconds
            current.profile_preparation_seconds = result.profile_preparation_seconds
            current.model_load_seconds = result.model_load_seconds
            current_data_index = self.project.narration_scripts.index(current_data)
            self.project.narration_scripts[current_data_index] = current.to_dict()
            checkpoint_warning = ''
            try:
                save_script_checkpoint(current, self.project.path)
            except OSError as exc:
                checkpoint_warning = f' O checkpoint de retomada não foi atualizado: {exc}'
            if replacement.audio_path not in self.project.media:
                self.project.media.append(replacement.audio_path)
            self.refresh([clip.id])
            panel.set_active_script(current, line_id)
            panel.status.setText(f'Fala regenerada · {replacement.duration:.2f}s. '
                                 'Os demais WAVs foram mantidos.' + checkpoint_warning)
            if self.project.path:
                self._save_at(self.project.path)
            try:
                run_checkpoint.unlink(missing_ok=True)
            except OSError:
                pass
        task = self._task(run, ready, label=f'Regenerar fala {original.number:03d}')
        if task is None:
            self._ai_busy = False
            panel.set_busy(False)
            return
        task.signals.finished.connect(lambda: (setattr(self, '_ai_busy', False),
                                               panel.set_busy(False)))

    def _multivoice_line_position(self, script, line_id: str) -> float:
        cursor = script.timeline_start
        gaps = script.gaps_after()
        for line in sorted(script.lines, key=lambda item: item.number):
            if line.id == line_id:
                return cursor
            clip = next((item for item in self.project.clips
                         if item.narration_script_id == script.id and
                         item.narration_line_id == line.id), None)
            if clip:
                cursor = clip.timeline_end + gaps[line.id]
            else:
                cursor += gaps[line.id]
        return cursor

    def export_multivoice_script(self, script):
        if not script or not script.lines:
            return
        if any(line.status != 'generated' or not Path(line.audio_path).is_file()
               for line in script.lines):
            QMessageBox.information(self, 'Exportar roteiro',
                                    'Gere ou regenere todas as falas antes de exportar o roteiro completo.')
            return
        clips = [clip for clip in self.project.clips
                 if clip.narration_script_id == script.id]
        if len(clips) != len(script.lines):
            QMessageBox.warning(self, 'Exportar roteiro',
                                'Nem todas as falas estão inseridas na timeline. Retome o roteiro primeiro.')
            return
        track = self.project.track(script.track_id)
        if track is None:
            QMessageBox.warning(self, 'Exportar roteiro', 'A camada do roteiro não foi encontrada.')
            return
        destination, _ = QFileDialog.getSaveFileName(
            self, 'Exportar roteiro WAV', f'{script.title}.wav', 'WAV PCM (*.wav)')
        if not destination:
            return
        if not destination.lower().endswith('.wav'):
            destination += '.wav'
        start = min(item.timeline_start for item in clips)
        render_project = Project(name=script.title, media=list(self.project.media),
                                 tracks=[copy.deepcopy(track)],
                                 clips=copy.deepcopy(clips), width=self.project.width,
                                 height=self.project.height, fps=self.project.fps)
        for clip in render_project.clips:
            clip.timeline_start = max(0.0, clip.timeline_start - start)
        self._task(lambda progress=None, control=None, stage=None:
                   export_audio_wav(render_project, destination, control=control, stage=stage),
                   lambda path: self.statusBar().showMessage('WAV do roteiro exportado: '+str(path)),
                   label='Exportar roteiro multivozes · WAV PCM 24-bit')

    def update_multivoice_script(self, script):
        """Persist visual edits and reflow only clips owned by that script."""
        from berofel.services.multivoice_narration import (
            MultiVoiceScript, save_script_checkpoint,
        )
        if script is None:
            return
        existing = next((item for item in self.project.narration_scripts
                         if item.get('id') == script.id), None)
        if not self.project.narration_script_is_editable(script.id):
            QMessageBox.information(self, 'Editar roteiro',
                                    'Uma camada deste roteiro está bloqueada. '
                                    'Desbloqueie-a para editar ou reorganizar as falas.')
            if existing:
                self.narration_panel.multivoice_panel.set_active_script(
                    MultiVoiceScript.from_dict(existing))
            return
        self.snapshot()
        old_ids = {line.get('id') for line in (existing or {}).get('lines', [])}
        new_ids = {line.id for line in script.lines}
        removed = old_ids - new_ids
        self.project.clips = [clip for clip in self.project.clips
                              if not (clip.narration_script_id == script.id and
                                      clip.narration_line_id in removed)]
        if not script.lines:
            self.project.narration_scripts = [item for item in self.project.narration_scripts
                                              if item.get('id') != script.id]
            self.refresh(self.selected_ids)
            if self.project.path:
                self._save_at(self.project.path)
            return
        available = {clip.narration_line_id: clip for clip in self.project.clips
                     if clip.narration_script_id == script.id}
        for line in script.lines:
            clip = available.get(line.id)
            if clip:
                clip.narration_voice_id = line.voice_id
                clip.title = f'{line.number:03d} · {line.character_name or line.voice_id}'
        if all(line.id in available for line in script.lines):
            cursor = script.timeline_start
            gaps = script.gaps_after()
            for line in sorted(script.lines, key=lambda item: item.number):
                clip = available[line.id]
                clip.timeline_start = cursor
                cursor += clip.duration + gaps[line.id]
        self.project.narration_scripts = [item for item in self.project.narration_scripts
                                          if item.get('id') != script.id]
        if self.project.path:
            try:
                save_script_checkpoint(script, self.project.path)
            except OSError as exc:
                QMessageBox.warning(self, 'Checkpoint do roteiro',
                                    f'O projeto será salvo, mas o checkpoint não pôde ser atualizado: {exc}')
        self.project.narration_scripts.append(script.to_dict())
        self.refresh(self.selected_ids)
        if self.project.path:
            self._save_at(self.project.path)

    def transcribe_narration_reference(self,reference: str):
        """Draft an exact-window transcript locally so PT-BR can use Qwen ICL."""
        from berofel.services.voice_reference_transcription import transcribe_voice_reference
        panel=self.narration_panel
        def ready(result):
            panel.set_reference_transcript(result)
            self.statusBar().showMessage(
                'Transcrição local pronta para revisão; confira se corresponde à gravação selecionada.')
        task=self._task(transcribe_voice_reference,ready,reference,
                        label='Transcrever referência vocal · Parakeet TDT v3 local')
        if task is None:
            panel.set_reference_transcription_busy(False)
            return
        task.signals.finished.connect(
            lambda:panel.set_reference_transcription_busy(False))

    def prepare_narration_voice(self,reference: str,reference_text: str,name: str='',
                                thread_count: int | None = None,
                                profile_id: str | None = None):
        """Warm the shared Base model and prepare a reusable profile prompt."""
        if self._ai_busy or self.active_task is not None:
            self.narration_panel.status.setText(
                'Perfil salvo. A preparação será feita na próxima narração, pois a fila de IA está ocupada.')
            return
        engine=self.narration_panel.clone_engine.currentData()
        if engine in ('qwen3-tts-native-q4','qwen3-tts-native-q4-balanced'):
            from berofel.services.qwen3_native_tts import (
                is_ready, prepare_native_voice_profile,
            )
            if not is_ready():
                self.narration_panel.status.setText(
                    'Perfil salvo. Instale o runtime Qwen Turbo Q4 para preparar o embedding nativo.')
                return
            self._ai_busy=True
            self.narration_panel.busy(True)
            def native_ready(result):
                cached='já estava preparado' if result.get('embedding_cache_hit') else 'preparado e armazenado localmente'
                warmed='modelo já estava carregado' if result.get('model_load_seconds',0)==0 else 'modelo carregado e mantido nesta sessão'
                self.narration_panel.status.setText(
                    f'Perfil Native Q4 {cached}; {warmed}. A transcrição de referência não é usada por este modo x-vector.')
            def prepare_native(progress=None,control=None,stage=None):
                return prepare_native_voice_profile(
                    reference,reference_text,engine=engine,control=control,
                    progress=progress,stage=stage)
            task=self._task(prepare_native,native_ready,
                            label='Preparar perfil Native Q4'+(f' · {name}' if name else ''))
            if task is None:
                self._ai_busy=False;self.narration_panel.busy(False);return
            task.signals.finished.connect(
                lambda:(setattr(self,'_ai_busy',False),self.narration_panel.busy(False)))
            return
        if engine in ('qwen3-tts-purec-mixed','qwen3-tts-purec-int8'):
            from berofel.services.qwen3_purec_tts import is_ready,prepare_voice_profile
            if not is_ready():
                self.narration_panel.status.setText(
                    'Perfil salvo. Configure o executável Pure C, runtime MSYS2/OpenBLAS e Qwen3 Base local para preparar esse modo.')
                return
            self._ai_busy=True
            self.narration_panel.busy(True)
            def purec_ready(result):
                if profile_id and result.get('path'):
                    try:
                        self.narration_panel.voice_profiles.bind_purec_fingerprint(
                            profile_id,result['path'],engine=engine,
                            source_sha256=result.get('voice_sha256',''),
                            model_key=result.get('model_key',''))
                    except (OSError,ValueError,KeyError):
                        # The existing voice cache remains usable; profile
                        # metadata is descriptive and must not block narration.
                        pass
                cached='já estava preparado' if result.get('cache_hit') else 'preparado e armazenado localmente'
                self.narration_panel.status.setText(
                    f'Perfil Pure C {cached}. A voz será reutilizada enquanto o modelo estiver ativo.')
            def prepare_purec(progress=None,control=None,stage=None):
                return prepare_voice_profile(reference,reference_text,True,
                    control=control,stage=stage,engine=engine,
                    thread_count=thread_count)
            task=self._task(prepare_purec,purec_ready,
                            label='Preparar perfil Pure C'+(f' · {name}' if name else ''))
            if task is None:
                self._ai_busy=False;self.narration_panel.busy(False);return
            task.signals.finished.connect(
                lambda:(setattr(self,'_ai_busy',False),self.narration_panel.busy(False)))
            return
        from berofel.services.qwen3_tts_local import is_ready,prepare_local_voice_prompt
        if not is_ready():
            self.narration_panel.status.setText(
                'Perfil salvo. Instale o Qwen3-TTS Base para preparar sua voz localmente.')
            return
        self._ai_busy=True
        self.narration_panel.busy(True)
        def ready(result):
            cached='já preparado' if result.get('prompt_cache_hit') else 'preparado e salvo no cache local'
            self.narration_panel.status.setText(
                f'Perfil de voz {cached}. O modelo Qwen3 permanece carregado nesta sessão.')
        task=self._task(prepare_local_voice_prompt,ready,reference,reference_text,
                        label='Preparar perfil Qwen3'+(f' · {name}' if name else ''))
        if task is None:
            self._ai_busy=False;self.narration_panel.busy(False);return
        task.signals.finished.connect(
            lambda:(setattr(self,'_ai_busy',False),self.narration_panel.busy(False)))

    def _unavailable(self,feature):
        QMessageBox.information(self,feature,f'{feature} esta identificado na interface, '
                                 'mas ainda nao foi conectado ao motor de edicao. '
                                 'A versao 0.4 prioriza timeline e IA sequencial.')

    def open_color_controls(self):
        """Abre os ajustes visuais canônicos do clipe selecionado no inspetor."""
        if len(self.selected_ids)!=1:
            QMessageBox.information(self,'Cor e recorte',
                'Selecione um vídeo ou uma imagem para ajustar cor e recorte.')
            return
        clip=self.project.clip(self.selected_ids[0])
        if not clip or clip.kind not in ('video','image'):
            QMessageBox.information(self,'Cor e recorte',
                'Os ajustes de cor e recorte estão disponíveis para vídeo e imagem.')
            return
        self.side_tabs.setCurrentWidget(self.props_scroll)
        group=next((item for item in self.props_scroll.findChildren(InspectorGroup)
                    if item.toggle.text().endswith('Cor e recorte')),None)
        if group is None:
            self._update_properties()
            group=next((item for item in self.props_scroll.findChildren(InspectorGroup)
                        if item.toggle.text().endswith('Cor e recorte')),None)
        if group is not None:
            group.toggle.setChecked(True)
            self.props_scroll.ensureWidgetVisible(group)
            self.statusBar().showMessage('Ajustes de cor e recorte do clipe selecionado.')

    def toggle_tools(self):
        self.tool_rail.setFocus()
        self.statusBar().showMessage('Ferramentas da timeline disponíveis na faixa vertical ao lado da biblioteca.',4000)

    def snapshot(self):
        self.history.append(self._copy_edit_state(self.history[-1] if self.history else None))
        if len(self.history)>80: self.history.pop(0)
        self.future.clear()
        self._request_recovery()

    def _copy_edit_state(self,previous):
        # Undo and recovery snapshots are never edited. Reuse their large,
        # unchanged word lists instead of cloning them on every timeline edit.
        memo={}
        if previous is not None:
            for field in ('transcripts','ai_coverage'):
                current=getattr(self.project,field)
                cached=getattr(previous,field)
                if current==cached:
                    memo[id(current)]=cached
        return copy.deepcopy(self.project,memo)

    def undo(self):
        if self.history:
            self.future.append(self._copy_edit_state(self.history[-1]))
            self.project=copy.deepcopy(self.history.pop())
            self._restore_pending_review()
            self.active_track_id=self.project.tracks[0].id
            self.refresh()

    def redo(self):
        if self.future:
            self.history.append(self._copy_edit_state(self.future[-1]))
            self.project=copy.deepcopy(self.future.pop())
            self._restore_pending_review()
            self.active_track_id=self.project.tracks[0].id
            self.refresh()

    def _restore_pending_review(self):
        self._pending_review_findings=copy.deepcopy(self.project.review_queue) or None
        self._pending_review_title=self.project.review_title

    def copy_selected_clips(self):
        selected=set(self.selected_ids)
        if not selected:
            self.statusBar().showMessage('Selecione clipes na timeline para copiar.')
            return
        groups={clip.group_id for clip in self.project.clips
                if clip.id in selected and clip.group_id}
        selected.update(clip.id for clip in self.project.clips
                        if clip.group_id in groups)
        selected.update(clip.id for clip in self.project.clips
                        if clip.kind=='text' and clip.caption_anchor_clip_id in selected)
        self._clip_clipboard=copy.deepcopy([clip for clip in self.project.clips
                                           if clip.id in selected])
        self.statusBar().showMessage(
            f'{len(self._clip_clipboard)} clipe(s) copiados, incluindo vínculos e legendas ancoradas. Ctrl+V para colar.')

    def cut_selected_clips(self):
        """Recorta para o clipboard mantendo lacunas, como o comando convencional."""
        if not self.selected_ids:return
        self.copy_selected_clips()
        if self._clip_clipboard:self.delete_clips()

    def paste_clips(self):
        if not self._clip_clipboard:
            self.statusBar().showMessage('Copie clipes antes de colar.')
            return
        eligible=[clip for clip in self._clip_clipboard
                  if self.project.track(clip.track_id)
                  and self.project.track_is_editable(clip.track_id)]
        eligible_ids={clip.id for clip in eligible}
        eligible=[clip for clip in eligible
                  if not clip.caption_anchor_clip_id or clip.caption_anchor_clip_id in eligible_ids]
        if not eligible:
            QMessageBox.information(self,'Colar clipes',
                'As camadas de origem não existem ou estão bloqueadas neste projeto.')
            return
        origin=min(clip.timeline_start for clip in eligible)
        delta=self.timeline.view.cursor_time-origin
        id_map={clip.id:new_id() for clip in eligible}
        group_map={group:new_id() for group in {clip.group_id for clip in eligible if clip.group_id}}
        clones=[]
        for source in eligible:
            clip=copy.deepcopy(source)
            clip.id=id_map[source.id]
            clip.director_source_id=''
            clip.director_occurrence_id=''
            clip.placed_transition={}
            clip.timeline_start=max(0.,round(source.timeline_start+delta,4))
            if clip.group_id:clip.group_id=group_map[clip.group_id]
            if clip.caption_anchor_clip_id in id_map:
                clip.caption_anchor_clip_id=id_map[clip.caption_anchor_clip_id]
            clones.append(clip)
        self.snapshot()
        pasted=[]
        try:
            for clip in clones:
                self.project.add_clip(clip)
                pasted.append(clip)
                if clip.source and clip.source not in self.project.media:
                    self.project.media.append(clip.source)
        except Exception as exc:
            self.undo()
            QMessageBox.warning(self,'Colar clipes',str(exc))
            return
        self.refresh([clip.id for clip in pasted])
        self.statusBar().showMessage(
            f'{len(pasted)} clipe(s) colados no playhead. Ctrl+Z para desfazer.')

    def refresh(self,selection=None):
        self._request_recovery()
        if hasattr(self,'live'):
            self.stop_playback()
        if hasattr(self,'aspect_ratio'):
            current=(int(self.project.width),int(self.project.height))
            match=next((i for i in range(self.aspect_ratio.count())
                        if self.aspect_ratio.itemData(i)==current),-1)
            self.aspect_ratio.blockSignals(True)
            self.aspect_ratio.setCurrentIndex(match if match>=0 else self.aspect_ratio.count()-1)
            self.aspect_ratio.blockSignals(False)
        selected=self.selected_ids if selection is None else list(selection)
        self.project_name.setText(self.project.name)
        self.transport.set_time(self.timeline.view.cursor_time,self.project.duration,self.project.fps)
        library=[];seen=set()
        for p in [*self.project.media,*(c.source for c in self.project.clips if c.source)]:
            key=str(Path(p).resolve()).casefold()
            if key not in seen:
                seen.add(key);library.append(p)
        self.library.set_media(library)
        self.library.set_markers(self.project.markers)
        if hasattr(self,'captions_panel'):
            self.captions_panel.set_context(self.project,selected)
        self.track_combo.blockSignals(True)
        self.track_combo.clear()
        for t in self.project.tracks:
            self.track_combo.addItem(t.name,t.id)
        if not self.project.track(self.active_track_id):
            self.active_track_id=self.project.tracks[0].id
        for i in range(self.track_combo.count()):
            if self.track_combo.itemData(i)==self.active_track_id:
                self.track_combo.setCurrentIndex(i);break
        self.track_combo.blockSignals(False)
        with QSignalBlocker(self.timeline):
            self.timeline.set_project(self.project,selected)
        selected=self.timeline.view.selected_ids()
        self.selected_ids=selected
        self.fx_context(selected)
        chosen=self.project.clip(selected[0]) if len(selected)==1 else None
        visual_selection=(chosen if chosen and chosen.kind in ('video','image','text') else None)
        self.preview_image.set_selection(visual_selection,self.project.width,self.project.height,
                                         self.timeline.view.cursor_time-(chosen.timeline_start if chosen else 0))
        if hasattr(self,'narration_panel'):
            lane=self.project.track(chosen.track_id) if chosen else None
            self.narration_panel.set_clip(chosen,editable=bool(lane and not lane.locked))
        self._update_properties()
        self.actions_panel.set_context(self.project,selected,self.active_track_id,
                                       self.timeline.view.cursor_time)
        self._hide_auxiliary_scrollbars()
        if hasattr(self,'_frame_debounce') and self.project.clips:
            # Mostra a composição estática após o usuário editar um bloco.
            self._frame_debounce.start()

    def _reveal_ai_edit_result(self,new_targets,approved):
        """Keep AI cut results highlighted and bring their range into view."""
        targets=list(new_targets or ())
        if approved and targets:
            selection=list(dict.fromkeys(str(target.original_id) for target in targets
                                         if getattr(target,'original_id',None)))
        else:
            selection=list(self.selected_ids)
        self.refresh(selection)
        if approved and targets:
            start=min(float(target.timeline_start) for target in targets)
            end=max(float(target.timeline_end) for target in targets)
            self.timeline.view.reveal_time_range(start,end)

    def _choose_active_track(self,index):
        new=self.track_combo.itemData(index)
        if new:
            self.active_track_id=new
            self.actions_panel.set_context(self.project,self.selected_ids,self.active_track_id,
                                           self.timeline.view.cursor_time)

    def track_action(self,track_id,action):
        self.active_track_id=track_id
        track=self.project.track(track_id)
        if not track:return
        if action=='activate':
            self.refresh(self.selected_ids);return
        if action=='mix':
            self.edit_track_mix(track);return
        if action=='rename':
            name,ok=QInputDialog.getText(self,'Renomear camada','Novo nome:',text=track.name)
            if not ok or not name.strip() or name==track.name:return
            self.snapshot();track.name=name.strip()
        elif action=='remove':
            if len(self.project.tracks)<=1 or any(c.track_id==track_id for c in self.project.clips):
                QMessageBox.information(self,'Camada','Remova ou mova os blocos antes de excluir esta camada. '
                                        'Pelo menos uma camada deve existir.')
                return
            self.snapshot()
            self.project.delete_track(track_id)
        elif action in ('up','down'):
            idx=next((i for i,t in enumerate(self.project.tracks) if t.id==track_id),-1)
            if idx<0 or not 0<=idx+(-1 if action=='up' else 1)<len(self.project.tracks):return
            self.snapshot();self.project.move_track(track_id,-1 if action=='up' else 1)
        elif action in ('hide','mute','solo','lock'):
            self.snapshot()
            attr={'hide':'hidden','mute':'muted','solo':'solo','lock':'locked'}[action]
            setattr(track,attr,not getattr(track,attr))
        self.refresh(self.selected_ids)

    def edit_track_mix(self,track):
        dialog=QDialog(self)
        dialog.setWindowTitle('Mixagem · '+track.name)
        layout=QVBoxLayout(dialog)
        gain=self._gain_control(track.volume)
        gain.setParent(dialog)
        gain.setObjectName('trackGainDb')
        gain.valueChanged.connect(lambda _:gain.setProperty('gainEdited',True))
        pan=QDoubleSpinBox(dialog);pan.setRange(-1.,1.);pan.setDecimals(2)
        pan.setObjectName('trackPan')
        pan.setSingleStep(.1);pan.setValue(max(-1.,min(1.,float(track.pan))))
        pan.setToolTip('−1 = esquerda · 0 = centro · +1 = direita')
        layout.addWidget(QLabel('Volume da faixa'))
        layout.addWidget(gain)
        layout.addWidget(QLabel('Balanço estéreo (−1 esquerda · +1 direita)'))
        layout.addWidget(pan)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|
                                 QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept);buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        new_gain=self._linear_gain(gain) if gain.property('gainEdited') else track.volume
        if (abs(track.volume-new_gain)<1e-6 and
                abs(track.pan-pan.value())<1e-6):return
        self.snapshot()
        track.volume=new_gain;track.pan=pan.value()
        self.refresh(self.selected_ids)
        self.statusBar().showMessage(
            f'Mixagem de {track.name} · {gain.text()} · balanço {track.pan:+.2f}.')

    def add_track(self):
        name,ok=QInputDialog.getText(self,'Nova camada universal',
                  'Nome (aceita video, imagem, texto e audio):',
                  text=f'Camada {len(self.project.tracks)+1}')
        if not ok:return
        idx=next((i for i,t in enumerate(self.project.tracks) if t.id==self.active_track_id),0)
        self.snapshot()
        track=self.project.add_track(name,idx)
        self.active_track_id=track.id
        self.refresh()
        self.statusBar().showMessage(f'Camada {track.name} adicionada acima da atual.')

    def import_media(self):
        paths,_=QFileDialog.getOpenFileNames(self,'Importar arquivos','',MEDIA_FILTER)
        if paths:
            self.snapshot()
            self.project.media.extend(p for p in paths if p not in self.project.media)
            self.refresh(self.selected_ids)
            self.header.set_stage('analyze')
            self.statusBar().showMessage(f'{len(paths)} arquivo(s) importado(s).')

    def relink_selected_media(self):
        item=self.media_list.currentItem()
        if item is None:
            QMessageBox.information(self,'Relink mídia','Selecione uma mídia na biblioteca.')
            return
        old_path=item.data(Qt.ItemDataRole.UserRole)
        new_path,_=QFileDialog.getOpenFileName(
            self,'Localizar mídia · '+Path(old_path).name,'',MEDIA_FILTER)
        if not new_path:return
        if not Path(new_path).is_file():
            QMessageBox.warning(self,'Relink mídia','O arquivo escolhido não existe mais.')
            return
        try:
            self.snapshot()
            updated=self.project.relink_media(old_path,new_path)
            if not updated:
                QMessageBox.warning(self,'Relink mídia',
                    'Nenhuma referência do projeto corresponde ao arquivo selecionado.')
                return
            self.refresh(self.selected_ids)
            self.statusBar().showMessage(
                f'Mídia relinkada em {updated} referência(s). Salve o projeto para persistir a alteração.')
        except Exception as ex:
            QMessageBox.warning(self,'Relink mídia',str(ex))

    def add_media(self):
        item=self.media_list.currentItem()
        if not item:
            QMessageBox.information(self,'Biblioteca','Selecione um arquivo na biblioteca.');return
        self.insert_path(item.data(Qt.ItemDataRole.UserRole),self.active_track_id,
                         self.timeline.view.cursor_time)

    def on_media_drop(self,path,track_id,at):
        self.insert_path(path,track_id,at)

    def insert_path(self,path,track_id,at):
        try:
            extension=Path(path).suffix.lower()
            if not Path(path).is_file(): raise FileNotFoundError(path)
            if extension in IMAGES:
                kind='image';duration=5.0;has_audio=False
            else:
                if path not in self.media_cache:
                    self.media_cache[path]=media_info(path)
                duration,has_video,has_audio=self.media_cache[path]
                kind='video' if has_video else 'audio'
                if duration<=.08:
                    raise ValueError('Nao foi possivel identificar uma duracao valida.')
            self.snapshot()
            c=Clip(source=path,start=0,end=duration,title=Path(path).stem,
                   track_id=track_id,timeline_start=round(max(0,at),3),
                   kind=kind,include_audio=has_audio,source_length=duration)
            self.project.add_clip(c)
            if path not in self.project.media:self.project.media.append(path)
            self.active_track_id=track_id
            self.refresh([c.id])
            self.timeline.set_cursor(c.timeline_start)
            self.statusBar().showMessage(f'{kind.upper()} colocado em {self.project.track(track_id).name}. '
                                         'Arraste para alterar a camada ou a posicao.')
        except Exception as ex:
            QMessageBox.warning(self,'Inserir arquivo',str(ex))

    def add_title(self):
        text,ok=QInputDialog.getMultiLineText(self,'Adicionar texto','Texto sobre o video:')
        if not ok or not text.strip():return
        self.snapshot()
        c=Clip(source='',start=0,end=5,title=text.strip().splitlines()[0][:30],
               track_id=self.active_track_id,timeline_start=self.timeline.view.cursor_time,
               kind='text',text=text.strip())
        self.project.add_clip(c)
        self.refresh([c.id])

    def selection_changed(self,ids):
        self.selected_ids=ids
        self.fx_context(ids)
        selected_clip=self.project.clip(ids[0]) if len(ids)==1 else None
        if hasattr(self,'preview_image'):
            self.preview_image.set_selection(selected_clip,self.project.width,self.project.height,
                                             self.timeline.view.cursor_time-(selected_clip.timeline_start if selected_clip else 0))
        if hasattr(self,'narration_panel'):
            lane=self.project.track(selected_clip.track_id) if selected_clip else None
            self.narration_panel.set_clip(selected_clip,editable=bool(lane and not lane.locked))
            if selected_clip and selected_clip.narration_script_id:
                self.narration_panel.mode_tabs.setCurrentWidget(
                    self.narration_panel.multivoice_panel)
                data=next((item for item in self.project.narration_scripts
                           if item.get('id')==selected_clip.narration_script_id),None)
                if data:
                    from berofel.services.multivoice_narration import MultiVoiceScript
                    try:
                        script=MultiVoiceScript.from_dict(data)
                        self.narration_panel.multivoice_panel.set_active_script(
                            script,selected_clip.narration_line_id)
                    except ValueError:
                        pass
        if hasattr(self,'captions_panel'):
            self.captions_panel.set_context(self.project,ids)
        self._update_properties()
        if ids and self.side_tabs.currentWidget()!=self.fx_stack:
            self.side_tabs.setCurrentWidget(self.props_scroll)
            self.props_scroll.verticalScrollBar().setValue(0)
        if hasattr(self,'actions_panel'):
            self.actions_panel.set_context(self.project,self.selected_ids,self.active_track_id,
                                           self.timeline.view.cursor_time)

    def _property_row(self,label,widget):
        holder=QWidget()
        lay=QVBoxLayout(holder)
        lay.setSpacing(2);lay.setContentsMargins(0,0,0,0)
        name=QLabel(label);name.setWordWrap(True)
        lay.addWidget(name)
        lay.addWidget(widget)
        target=getattr(self,'_property_target_layout',None)
        (target if target is not None else self.props_layout).addWidget(holder)

    def _property_group(self,title):
        group=InspectorGroup(title)
        self.props_layout.addWidget(group)
        return group

    def _numeric_prop(self,clip,field,label,minv,maxv,step=0.05,decimals=2,integer=False):
        spin=QSpinBox() if integer else QDoubleSpinBox()
        spin.setRange(minv,maxv)
        if not integer:
            spin.setDecimals(decimals)
            spin.setSingleStep(step)
        at=self.timeline.view.cursor_time-clip.timeline_start
        current=value_at(clip,field,max(0,at)) if field in ANIMATABLE and clip.keyframes.get(field) else getattr(clip,field)
        spin.setValue(current)
        spin.editingFinished.connect(lambda f=field,s=spin:self.change_prop(f,s.value()))
        self._property_row(label,spin)

    @staticmethod
    def _gain_control(gain):
        spin=QDoubleSpinBox()
        spin.setRange(-61.,20*math.log10(4.))
        spin.setDecimals(2)
        spin.setSingleStep(1.)
        spin.setSpecialValueText('Mudo')
        spin.setSuffix(' dB')
        spin.setValue(max(-60.,20*math.log10(gain)) if gain>0 else -61.)
        spin.setToolTip('0 dB mantém o nível original. Valores negativos reduzem o volume.')
        return spin

    @staticmethod
    def _linear_gain(spin):
        return 0. if spin.value()==spin.minimum() else min(4.,10**(spin.value()/20))

    def _update_properties(self):
        if not hasattr(self,'props_layout'):return
        while self.props_layout.count():
            item=self.props_layout.takeAt(0)
            w=item.widget()
            if w:w.deleteLater()
        self._property_target_layout=None
        self.props_layout.addWidget(self._section('PROPRIEDADES'))
        ids=self.selected_ids
        note=QLabel(f'{len(ids)} bloco(s) selecionado(s)')
        note.setWordWrap(True)
        self.props_layout.addWidget(note)
        if len(ids)!=1:
            selected=[self.project.clip(cid) for cid in ids if self.project.clip(cid)]
            editable=[c for c in selected if self.project.track_is_editable(c.track_id)]
            compatible=[c for c in editable if c.kind in ('audio','video')]
            if len(ids)>1 and compatible:
                group=self._property_group('Aplicar propriedades à seleção')
                self._property_target_layout=group.body_layout
                values={round(c.volume,6) for c in compatible}
                volume=self._gain_control(next(iter(values)) if len(values)==1 else 1.)
                if len(values)>1:
                    mixed=QLabel('Volume atual: Valores diferentes')
                    self._property_target_layout.addWidget(mixed)
                self._property_row(f'Volume geral · {len(compatible)} com áudio',volume)
                apply_volume=QPushButton('Aplicar volume a compatíveis')
                apply_volume.clicked.connect(lambda _,w=volume:self.apply_volume_many(
                    [c.id for c in compatible],self._linear_gain(w)))
                self._property_target_layout.addWidget(apply_volume)
                speeds=[c for c in editable if c.kind in ('audio','video')]
                speed=QDoubleSpinBox();speed.setRange(.25,10);speed.setSingleStep(.25)
                speed.setDecimals(2);speed.setSuffix('×')
                if speeds and len({round(c.speed,6) for c in speeds})==1:
                    speed.setValue(speeds[0].speed)
                else:
                    speed.setValue(1.)
                    mixed_speed=QLabel('Velocidade atual: Valores diferentes')
                    self._property_target_layout.addWidget(mixed_speed)
                self._property_row(f'Velocidade absoluta · {len(speeds)} AV',speed)
                reflow=QCheckBox('Fechar lacunas elegíveis após aplicar')
                reflow.setChecked(False);self._property_target_layout.addWidget(reflow)
                apply_speed=QPushButton('Aplicar velocidade')
                apply_speed.clicked.connect(lambda _,w=speed,r=reflow:self.apply_speed_many(
                    [c.id for c in speeds],w.value(),r.isChecked()))
                self._property_target_layout.addWidget(apply_speed)
                self.props_layout.addWidget(QLabel(
                    f'{len(selected)} selecionado(s) · {len(compatible)} compatível(is) com áudio · '
                    f'{len(selected)-len(editable)} em faixa(s) bloqueada(s). Valores só mudam ao aplicar.'))
            else:
                t=QLabel('Selecione clipes compatíveis para editar propriedades em lote.')
                t.setWordWrap(True);self.props_layout.addWidget(t)
            self.props_layout.addStretch();return
        c=self.project.clip(ids[0])
        if not c:return
        text=QLabel(f'{c.kind.upper()}  ·  {Path(c.source).name if c.source else "Texto criado no editor"}\n'
                    f'Intervalo de origem: {c.start:.2f}–{c.end:.2f}s\n'
                    f'Camada: {self.project.track(c.track_id).name}')
        text.setWordWrap(True)
        text.setStyleSheet('color:#bec5ce;background:#202329;border-left:3px solid #f5822b;padding:7px 8px;')
        self.props_layout.addWidget(text)

        if c.kind in ('video','image') and self.project.track_is_editable(c.track_id):
            transition=QPushButton('Transição para o próximo clipe…')
            transition.clicked.connect(lambda:self.make_transition())
            self.props_layout.addWidget(transition)

        if c.kind in ('video','audio') and c.include_audio:
            at=max(0.,self.timeline.view.cursor_time-c.timeline_start)
            gain=self._gain_control(value_at(c,'volume',at))
            gain.setObjectName('clipGainDb')
            gain.setEnabled(self.project.track_is_editable(c.track_id))
            gain.valueChanged.connect(lambda _:gain.setProperty('gainEdited',True))
            gain.editingFinished.connect(lambda: self.change_prop('volume',self._linear_gain(gain))
                                         if gain.property('gainEdited') and self.selected_ids==[c.id] else None)
            self._property_row('Volume do clipe',gain)

        basic=self._property_group('Bloco e tempo')
        self._property_target_layout=basic.body_layout
        title=QLineEdit(c.title)
        title.editingFinished.connect(lambda:self.change_prop('title',title.text()))
        self._property_row('Nome do bloco',title)
        combo=QComboBox()
        for tr in self.project.tracks: combo.addItem(tr.name,tr.id)
        combo.setCurrentIndex(next((i for i in range(combo.count()) if combo.itemData(i)==c.track_id),0))
        combo.currentIndexChanged.connect(lambda index:self.move_clip(c.id,combo.itemData(index),c.timeline_start))
        self._property_row('Mover para camada (frente ou fundo)',combo)
        self._numeric_prop(c,'timeline_start','Inicio na timeline (segundos)',0,360000,step=.1)
        self._numeric_prop(c,'stack_order','Ordem dentro da camada (maior = na frente)',0,100000,integer=True)

        visual_kind=c.kind in ('video','image','text')
        audio_kind=c.kind in ('video','audio')
        motion=self._property_group('Movimento e velocidade')
        self._property_target_layout=motion.body_layout
        if c.kind in ('video','audio'):
            self._numeric_prop(c,'speed','Velocidade (0,25× a 10×)',.25,10,step=.25)
            speed_presets=QComboBox()
            for label,num in [('Velocidade predefinida',''),('0,25×',.25),('0,5×',.5),
                              ('1×',1.),('2×',2.),('3×',3.),('4×',4.),('10×',10.)]:
                speed_presets.addItem(label,num)
            speed_presets.currentIndexChanged.connect(lambda index:self.set_speed(c.id,speed_presets.itemData(index))
                                                       if index>0 else None)
            self._property_row('Aplicar velocidade rápida',speed_presets)
        if visual_kind:
            self._numeric_prop(c,'opacity','Opacidade da imagem (0–1)',0,1,step=.05)
            self._numeric_prop(c,'scale','Escala da imagem (0,05–3)',.05,3,step=.05)
            self._numeric_prop(c,'pos_x','Posicao horizontal (px)',-4000,4000,integer=True)
            self._numeric_prop(c,'pos_y','Posicao vertical (px)',-4000,4000,integer=True)
            self._numeric_prop(c,'rotation','Rotação (graus)',-360,360,step=5)

        if c.kind in ('video','image'):
            color=self._property_group('Cor e recorte')
            self._property_target_layout=color.body_layout
            self._numeric_prop(c,'brightness','Brilho (-1 a 1)',-1,1,step=.05)
            self._numeric_prop(c,'contrast','Contraste (0 a 2)',0,2,step=.05)
            self._numeric_prop(c,'saturation','Saturação (0 a 3)',0,3,step=.1)
            for fld,description in [('crop_left','Recorte à esquerda'),('crop_right','Recorte à direita'),
                                    ('crop_top','Recorte em cima'),('crop_bottom','Recorte embaixo')]:
                self._numeric_prop(c,fld,description+' (fração)',0,.45,step=.02)
            chroma_title=QLabel('Chroma Key')
            chroma_title.setStyleSheet('color:#ffad70;font-weight:750;padding-top:5px;')
            self._property_target_layout.addWidget(chroma_title)
            enabled=QCheckBox('Ativar Chroma Key')
            enabled.setChecked(c.chroma_enabled)
            enabled.setToolTip('Torna a cor escolhida transparente e revela o clipe que está atrás.')
            enabled.toggled.connect(lambda value:self.change_prop('chroma_enabled',value))
            self._property_target_layout.addWidget(enabled)
            presets=QComboBox()
            for label,color in [('Cor personalizada',None),('Verde','#00FF00'),('Azul','#0000FF'),
                                ('Branco','#FFFFFF'),('Preto','#000000')]:presets.addItem(label,color)
            current=presets.findData(c.chroma_color)
            presets.setCurrentIndex(max(0,current))
            presets.currentIndexChanged.connect(lambda index:self.change_prop(
                'chroma_color',presets.currentData()) if presets.currentData() else None)
            self._property_row('Cor a remover',presets)
            sample_color=QPushButton('Conta-gotas no clipe selecionado…')
            sample_color.setToolTip('Mostra um quadro isolado do clipe selecionado. Clique na cor que deseja remover.')
            sample_color.clicked.connect(lambda:self._start_chroma_sample(c.id))
            self._property_target_layout.addWidget(sample_color)
            choose_color=QPushButton('Escolher cor personalizada…')
            choose_color.clicked.connect(lambda:self._choose_chroma_color(c.id))
            self._property_target_layout.addWidget(choose_color)
            self._numeric_prop(c,'chroma_similarity','Tolerância da cor removida',0,1,step=.01)
            self._numeric_prop(c,'chroma_softness','Suavidade da transição na borda',0,1,step=.01)
            shadows=QCheckBox('Compensar sombras do fundo verde ou azul')
            shadows.setChecked(c.chroma_shadows)
            shadows.setEnabled(supports_filter('lut2') and self.project.track_is_editable(c.track_id))
            shadows.setToolTip('Remove variações claras e escuras do mesmo tom. '
                               'Desmarque para restringir o recorte à cor amostrada.')
            shadows.toggled.connect(lambda value:self.change_prop('chroma_shadows',value))
            self._property_target_layout.addWidget(shadows)
            select_area=QPushButton('Delimitar área do Chroma Key…' if not c.chroma_region
                                    else 'Redefinir área do Chroma Key…')
            select_area.setToolTip('Arraste um retângulo na imagem original. O recorte afeta somente essa área.')
            select_area.setEnabled(self.project.track_is_editable(c.track_id))
            select_area.clicked.connect(lambda:self._start_chroma_region(c.id))
            self._property_target_layout.addWidget(select_area)
            if c.chroma_region:
                from berofel.services.chroma_key import supports_contour
                method=QComboBox()
                method.addItem('Só cor', 'color')
                if supports_contour(supports_filter):
                    method.addItem('Cor + contorno', 'color_edges')
                    method.addItem('Só contorno', 'edges')
                method.setCurrentIndex(max(0,method.findData(c.chroma_region_method)))
                method.currentIndexChanged.connect(
                    lambda _:self.change_prop('chroma_region_method',method.currentData()))
                self._property_row('Recorte na área',method)
                if method.currentData()!='color':
                    self._numeric_prop(c,'chroma_edge_level','Nível de realce das bordas',1,100,integer=True)
                clear_area=QPushButton('Aplicar Chroma Key ao quadro inteiro')
                clear_area.clicked.connect(lambda:self.change_prop('chroma_region',[]))
                self._property_target_layout.addWidget(clear_area)
            if c.chroma_enabled:
                show_alpha=QPushButton('Ver transparência')
                show_alpha.setToolTip('Mostra um quadro com fundo quadriculado onde não há imagem atrás.')
                show_alpha.clicked.connect(lambda:self.render_current_frame(checkerboard=True))
                self._property_target_layout.addWidget(show_alpha)
            self._numeric_prop(c,'chroma_spill','Redução de reflexo',0,1,step=.05)
            reset_key=QPushButton('Restaurar tolerância e bordas')
            reset_key.clicked.connect(lambda:self._reset_chroma_tuning(c.id))
            self._property_target_layout.addWidget(reset_key)
            linked=self.project.clip(c.chroma_fill_clip_id) if c.chroma_fill_clip_id else None
            hosts=[host for host in self.project.clips if host.chroma_fill_clip_id==c.id]
            if hosts:
                names=', '.join(host.title or Path(host.source).name for host in hosts)
                note=QLabel(f'Bloco de preenchimento do Chroma Key de {names}. '
                            'Ajuste a escala e a posição na prévia ou em Movimento e velocidade.')
                note.setTextFormat(Qt.TextFormat.PlainText)
                note.setWordWrap(True)
                self._property_target_layout.addWidget(note)
            if c.chroma_fill_clip_id:
                title=(linked.title or Path(linked.source).name) if linked else 'Bloco ausente'
                note=QLabel(f'Bloco vinculado: {title}')
                note.setTextFormat(Qt.TextFormat.PlainText)
                note.setWordWrap(True)
                self._property_target_layout.addWidget(note)
                if linked:
                    adjust=QPushButton('Ajustar bloco vinculado')
                    adjust.clicked.connect(lambda:self._select_chroma_fill(c,linked))
                    self._property_target_layout.addWidget(adjust)
                unlink=QPushButton('Desvincular bloco')
                unlink.setEnabled(self.project.track_is_editable(c.track_id))
                unlink.clicked.connect(lambda:self._set_chroma_fill(c.id,''))
                self._property_target_layout.addWidget(unlink)
            fill_button=QPushButton('Trocar imagem ou vídeo do recorte…' if c.chroma_fill_source
                                    else 'Adicionar imagem ou vídeo ao recorte…')
            fill_button.setEnabled(self.project.track_is_editable(c.track_id))
            fill_button.setToolTip('Enquadra a mídia no clipe e mostra apenas a área da cor removida. '
                                   'O vídeo repete sem áudio até o fim do clipe.')
            fill_button.clicked.connect(lambda:self._choose_chroma_fill(c.id))
            self._property_target_layout.addWidget(fill_button)
            if c.chroma_fill_source:
                fill_path=Path(c.chroma_fill_source)
                name=QLabel(fill_path.name if fill_path.is_file() else f'Mídia ausente · {fill_path.name}')
                name.setTextFormat(Qt.TextFormat.PlainText)
                name.setWordWrap(True)
                self._property_target_layout.addWidget(name)
                remove_fill=QPushButton('Remover preenchimento do recorte')
                remove_fill.setEnabled(self.project.track_is_editable(c.track_id))
                remove_fill.clicked.connect(lambda:self._set_chroma_fill(c.id,''))
                self._property_target_layout.addWidget(remove_fill)
            if c.kind=='video' and c.chroma_enabled:
                track_screen_button=QPushButton('Rastrear movimento em outra camada…')
                track_screen_button.setEnabled(self.project.track_is_editable(c.track_id))
                track_screen_button.clicked.connect(lambda:self._choose_chroma_tracking(c.id))
                self._property_target_layout.addWidget(track_screen_button)

        if visual_kind:
            appearance=self._property_group('Aparência e duração')
            self._property_target_layout=appearance.body_layout
            self._numeric_prop(c,'fade_in','Fade visual de entrada (s)',0,max(.1,c.duration),step=.1)
            self._numeric_prop(c,'fade_out','Fade visual de saída (s)',0,max(.1,c.duration),step=.1)
            if c.kind in ('text','image'):
                spin=QDoubleSpinBox();spin.setRange(.1,360000)
                spin.setValue(c.duration);spin.setSuffix(' s')
                spin.editingFinished.connect(lambda:self.change_prop('duration',spin.value()))
                self._property_row('Duração na timeline',spin)
            if c.kind=='text':
                self._numeric_prop(c,'font_size','Tamanho da letra (px)',12,200,integer=True)
                edit=QTextEdit();edit.setPlainText(c.text);edit.setMinimumHeight(90)
                edit.textChanged.connect(lambda e=edit:self.preview_image.set_preview_text(e.toPlainText()))
                self._property_row('Texto da legenda (prévia imediata)',edit)
                apply=QPushButton('Aplicar texto')
                apply.clicked.connect(lambda:self.change_prop('text',edit.toPlainText()))
                self._property_target_layout.addWidget(apply)
                family=QComboBox()
                for name in ('Arial','Calibri','Segoe UI','Verdana','Georgia'):
                    family.addItem(name)
                family.setCurrentText(c.font_family)
                family.currentTextChanged.connect(lambda value:self.change_prop('font_family',value))
                self._property_row('Fonte',family)
                color=QLineEdit(c.font_color);color.setMaxLength(7)
                color.setPlaceholderText('#FFFFFF')
                color.editingFinished.connect(lambda field=color:self.change_prop('font_color',field.text()))
                self._property_row('Cor do texto (hexadecimal)',color)
                stroke=QSpinBox();stroke.setRange(0,12);stroke.setValue(c.stroke_width)
                stroke.valueChanged.connect(lambda value:self.change_prop('stroke_width',value))
                self._property_row('Contorno da legenda',stroke)
                templates=QComboBox()
                for name in ('Modelo de legenda','Clássica','Compacta','Destaque','Discreta'):
                    templates.addItem(name)
                templates.activated.connect(lambda index:self.apply_caption_preset(index) if index else None)
                self._property_row('Estilo pronto',templates)
                reveal=QComboBox()
                for label,mode in (('Sem revelação','none'),('Por palavra','word'),('Por letra','letter')):
                    reveal.addItem(label,mode)
                reveal.setCurrentIndex(max(0,reveal.findData(c.caption_reveal)))
                reveal.activated.connect(lambda index:self.change_prop('caption_reveal',reveal.itemData(index)))
                self._property_row('Revelação da legenda',reveal)
                if c.caption_reveal!='none':
                    self._numeric_prop(c,'caption_reveal_seconds','Tempo de revelação (s)',.05,10.,step=.1)

        if audio_kind:
            audio=self._property_group('Áudio e limpeza')
            self._property_target_layout=audio.body_layout
            self._numeric_prop(c,'audio_fade_in','Fade de áudio entrada (s)',0,max(.1,c.duration),step=.1)
            self._numeric_prop(c,'audio_fade_out','Fade de áudio saída (s)',0,max(.1,c.duration),step=.1)
            self._numeric_prop(c,'audio_highpass','Filtro passa-altas (Hz; 0 = desligado)',0,20000,integer=True)
            self._numeric_prop(c,'audio_lowpass','Filtro passa-baixas (Hz; 0 = desligado)',0,20000,integer=True)
            pitch=QCheckBox('Preservar tom ao alterar velocidade')
            pitch.setObjectName('preservePitch')
            pitch.setToolTip('Usa time-stretch Rubber Band no mesmo grafo da prévia e da exportação. '
                             'Pode consumir mais CPU; em velocidade 1× não altera o áudio.')
            pitch.setChecked(c.preserve_pitch)
            pitch.toggled.connect(lambda value:self.change_prop('preserve_pitch',value))
            self._property_target_layout.addWidget(pitch)
            noise=QCheckBox('Redução de ruído FFT')
            noise.setChecked(c.audio_denoise)
            noise.toggled.connect(lambda v:self.change_prop('audio_denoise',v))
            self._property_target_layout.addWidget(noise)
            if c.kind=='video':
                check=QCheckBox('Incluir som do arquivo no mix')
                check.setChecked(c.include_audio)
                check.toggled.connect(lambda v:self.change_prop('include_audio',v))
                self._property_target_layout.addWidget(check)

        if c.kind in ('video','image','text','audio'):
            key_group=self._property_group('Keyframes')
            self._property_target_layout=key_group.body_layout
            self.auto_key=QCheckBox('Criar keyframe ao alterar no cursor')
            self.auto_key.setChecked(self._auto_key)
            self.auto_key.toggled.connect(lambda v:setattr(self,'_auto_key',v))
            self._property_target_layout.addWidget(self.auto_key)
            self.key_field_combo=QComboBox()
            fields=[('Posição X','pos_x'),('Posição Y','pos_y'),('Escala','scale'),
                    ('Opacidade','opacity'),('Volume','volume'),('Rotação','rotation')]
            for name,field in fields:
                if field=='volume' and c.kind not in ('audio','video'):continue
                if field=='opacity' and c.kind=='audio':continue
                if field in ('pos_x','pos_y','scale','rotation') and c.kind=='audio':continue
                self.key_field_combo.addItem(name,field)
            self.key_field_combo.setCurrentIndex(max(0,next((i for i in range(self.key_field_combo.count())
                if self.key_field_combo.itemData(i)==self._selected_keyfield),0)))
            self.key_field_combo.currentIndexChanged.connect(self._keyfield_changed)
            self._property_row('Propriedade animada',self.key_field_combo)
            self.ease_combo=QComboBox()
            for name,key in [('Linear','linear'),('Ease in','ease-in'),('Ease out','ease-out'),
                             ('Suave','smooth'),('Bézier suave','bezier'),
                             ('Suave de 5º grau','smoother'),('Acelerar e desacelerar','ease-in-out'),
                             ('Cúbica','cubic'),('Exponencial','exponential'),('Antecipação','back'),
                             ('Rebote','bounce'),('Elástica','elastic')]:
                self.ease_combo.addItem(name,key)
            self._property_row('Curva de animação',self.ease_combo)
            self.ease_combo.currentIndexChanged.connect(self._bezier_curve_visibility)
            self.bezier_controls=QWidget()
            bezier_row=QHBoxLayout(self.bezier_controls)
            bezier_row.setContentsMargins(0,0,0,0);bezier_row.setSpacing(5)
            self.bezier_c1=QDoubleSpinBox();self.bezier_c1.setRange(0,1)
            self.bezier_c1.setSingleStep(.05);self.bezier_c1.setDecimals(2)
            self.bezier_c1.setValue(.1);self.bezier_c1.setPrefix('C1 ')
            self.bezier_c1.setToolTip('Controle vertical inicial da curva, de 0 a 1.')
            self.bezier_c2=QDoubleSpinBox();self.bezier_c2.setRange(0,1)
            self.bezier_c2.setSingleStep(.05);self.bezier_c2.setDecimals(2)
            self.bezier_c2.setValue(.9);self.bezier_c2.setPrefix('C2 ')
            self.bezier_c2.setToolTip('Controle vertical final da curva, de 0 a 1.')
            bezier_row.addWidget(self.bezier_c1);bezier_row.addWidget(self.bezier_c2)
            self._property_row('Controles Bézier',self.bezier_controls)
            self.bezier_controls.setVisible(self.ease_combo.currentData()=='bezier')
            navigation=QHBoxLayout()
            self.key_previous=QPushButton('◀ Anterior')
            self.key_previous.setObjectName('keyframePrevious')
            self.key_previous.setAccessibleName('Ir ao keyframe anterior')
            self.key_previous.clicked.connect(lambda:self.navigate_keyframe(-1))
            self.key_next=QPushButton('Próximo ▶')
            self.key_next.setObjectName('keyframeNext')
            self.key_next.setAccessibleName('Ir ao próximo keyframe')
            self.key_next.clicked.connect(lambda:self.navigate_keyframe(1))
            navigation.addWidget(self.key_previous);navigation.addWidget(self.key_next)
            self._property_target_layout.addLayout(navigation)
            row=QHBoxLayout()
            for label,callback in [('◆ Adicionar',self.add_keyframe),('✕ Apagar',self.delete_keyframe)]:
                button=QPushButton(label);button.clicked.connect(callback);row.addWidget(button)
            self._property_target_layout.addLayout(row)
            self.key_apply_curve=QPushButton('Aplicar curva ao keyframe no cursor')
            self.key_apply_curve.setToolTip('Atualiza a interpolação do keyframe mais próximo; Undo disponível.')
            self.key_apply_curve.clicked.connect(self.apply_keyframe_curve)
            self._property_target_layout.addWidget(self.key_apply_curve)
            existing=sum(len(points) for points in c.keyframes.values())
            frames=QLabel(f'{existing} keyframe(s). Ajuste a propriedade no cursor para animar.')
            frames.setWordWrap(True);self._property_target_layout.addWidget(frames)
            self._update_keyframe_navigation()
            self._load_keyframe_curve_at_cursor()
        self._property_target_layout=None
        self.props_layout.addStretch()

    def _keyfield_changed(self,index):
        self._selected_keyfield=self.key_field_combo.itemData(index)
        self._update_keyframe_navigation()
        self._load_keyframe_curve_at_cursor()

    def _bezier_curve_visibility(self,*_):
        if hasattr(self,'bezier_controls'):
            self.bezier_controls.setVisible(self.ease_combo.currentData()=='bezier')

    def _load_keyframe_curve_at_cursor(self):
        if not hasattr(self,'key_apply_curve'):return
        clip=self.project.clip(self.selected_ids[0]) if len(self.selected_ids)==1 else None
        field=self.key_field_combo.currentData() if hasattr(self,'key_field_combo') else ''
        local=self.timeline.view.cursor_time-clip.timeline_start if clip else 0.
        points=clip.keyframes.get(field,[]) if clip else []
        nearest=min(points,key=lambda point:abs(float(point.get('t',0))-local),default=None)
        if nearest is None or abs(float(nearest.get('t',0))-local)>.035:
            self.key_apply_curve.setEnabled(False)
            return
        self.key_apply_curve.setEnabled(bool(self.project.track_is_editable(clip.track_id)))
        index=self.ease_combo.findData(nearest.get('easing','linear'))
        if index>=0:self.ease_combo.setCurrentIndex(index)
        self.bezier_c1.setValue(float(nearest.get('bezier_c1',.1)))
        self.bezier_c2.setValue(float(nearest.get('bezier_c2',.9)))
        self._bezier_curve_visibility()

    def _update_keyframe_navigation(self):
        if not hasattr(self,'key_previous') or len(self.selected_ids)!=1:return
        clip=self.project.clip(self.selected_ids[0])
        field=self.key_field_combo.currentData() if hasattr(self,'key_field_combo') else ''
        points=clip.keyframes.get(field,[]) if clip else []
        local=self.timeline.view.cursor_time-clip.timeline_start if clip else 0.
        epsilon=1e-4
        self.key_previous.setEnabled(any(float(point.get('t',0))<local-epsilon for point in points))
        self.key_next.setEnabled(any(float(point.get('t',0))>local+epsilon for point in points))

    def navigate_keyframe(self,direction):
        if len(self.selected_ids)!=1:return
        clip=self.project.clip(self.selected_ids[0])
        if not clip:return
        field=self.key_field_combo.currentData()
        local=self.timeline.view.cursor_time-clip.timeline_start
        times=sorted(float(point.get('t',0)) for point in clip.keyframes.get(field,[]))
        candidates=[at for at in times if at<local-1e-4] if direction<0 else [
            at for at in times if at>local+1e-4]
        if not candidates:
            self.statusBar().showMessage('Não há outro keyframe nesta direção para a propriedade escolhida.')
            return
        target=max(candidates) if direction<0 else min(candidates)
        self.seek_to(clip.timeline_start+target)
        self._update_properties()
        self.statusBar().showMessage(f'Cursor no keyframe {field} · {target:.3f}s do bloco.')

    def change_prop(self,field,value):
        if len(self.selected_ids)!=1:return
        c=self.project.clip(self.selected_ids[0])
        if not c or not self.project.track_is_editable(c.track_id):return
        if field in ('font_color','stroke_color') and not QColor(str(value)).isValid():
            self.statusBar().showMessage('Use uma cor hexadecimal válida, por exemplo #FFFFFF.')
            return
        if field=='background_color' and str(value) and not QColor(str(value)).isValid():
            self.statusBar().showMessage('Use uma cor de fundo hexadecimal válida ou deixe o campo vazio.')
            return
        if field=='chroma_enabled' and bool(value):
            from berofel.services.chroma_key import chroma_backend
            backend=chroma_backend(c.chroma_color)
            if not supports_filter(backend):
                QMessageBox.information(self,'Chroma Key indisponível',
                    f'O filtro FFmpeg “{backend}” não está presente no FFmpeg ativo. '
                    'O projeto permanece sem alteração.')
                self._update_properties();return
        if field=='chroma_color' and (not QColor(str(value)).isValid() or len(str(value))!=7):
            self.statusBar().showMessage('Escolha uma cor hexadecimal #RRGGBB.');return
        if field=='speed':
            self.set_speed(c.id,value);return
        if field=='preserve_pitch':
            if c.preserve_pitch==bool(value):return
            if c.kind in ('video','audio') and not self.project.can_edit_linked_av(c.id):
                self.statusBar().showMessage('Desbloqueie todas as faixas AV vinculadas para alterar velocidade/áudio.')
                return
            self.snapshot()
            changed=self.project.set_pitch_preservation(c.id,value)
            self.refresh(changed or [c.id]);return
        if field in ANIMATABLE and self._auto_key and c.keyframes.get(field):
            local_time=self.timeline.view.cursor_time-c.timeline_start
            if 0<=local_time<=c.duration:
                self.snapshot()
                put_keyframe(c,field,local_time,value,self.ease_combo.currentData()
                             if hasattr(self,'ease_combo') else 'linear')
                self.refresh([c.id]);return
        if field=='duration':
            if abs(c.duration-value)<.0001:return
            self.snapshot();c.end=c.start+value*c.speed;c.source_length=max(c.source_length,c.end)
            self.project._sync_auto_captions(c)
        elif field=='timeline_start':
            self.snapshot()
            self.project.move_clip(c.id,c.track_id,value)
        elif field=='chroma_color' and c.chroma_region and c.chroma_region_method=='edges':
            self.snapshot()
            c.chroma_color=value
            c.chroma_region_method='color_edges'
        else:
            if getattr(c,field)==value:return
            self.snapshot();setattr(c,field,value)
        self.refresh([c.id])

    def _choose_chroma_color(self,clip_id):
        clip=self.project.clip(clip_id)
        if not clip:return
        color=QColorDialog.getColor(QColor(clip.chroma_color),self,'Cor a remover')
        if color.isValid():self.change_prop('chroma_color',color.name().upper())

    def _reset_chroma_tuning(self,clip_id):
        clip=self.project.clip(clip_id)
        if clip and self.project.track_is_editable(clip.track_id):
            self.snapshot()
            clip.chroma_similarity=.12
            clip.chroma_softness=.03
            clip.chroma_spill=0.
            clip.chroma_shadows=True
            clip.chroma_edge_level=30
            self.refresh([clip_id])

    def _choose_chroma_fill(self,clip_id):
        clip=self.project.clip(clip_id)
        if not clip or not self.project.track_is_editable(clip.track_id):
            return
        images=' '.join('*'+suffix for suffix in sorted(LibraryDock.IMAGE))
        videos=' '.join('*'+suffix for suffix in sorted(LibraryDock.VIDEO))
        source,_=QFileDialog.getOpenFileName(self,'Imagem ou vídeo para o Chroma Key',
                                            clip.chroma_fill_source,
                                            f'Imagens e vídeos ({images} {videos})')
        if source:
            self._set_chroma_fill(clip_id,source)

    def link_selected_chroma_fill(self):
        from berofel.services.chroma_key import chroma_backend
        try:
            host,fill=self.project.chroma_timeline_pair(self.selected_ids)
            if not supports_filter(chroma_backend(host.chroma_color)):
                raise ValueError('O filtro desta cor não está disponível no FFmpeg.')
            if not Path(fill.source).is_file():
                raise ValueError('O arquivo do bloco de preenchimento não foi encontrado.')
        except ValueError as exc:
            self.statusBar().showMessage(str(exc),7500)
            return
        self.snapshot()
        host.chroma_enabled=True
        host.chroma_fill_clip_id=fill.id
        host.chroma_fill_source=host.chroma_fill_kind=''
        host.chroma_fill_anchor=host.start+(fill.timeline_start-host.timeline_start)*host.speed
        self._select_chroma_fill(host,fill)
        self.statusBar().showMessage('Bloco vinculado. Ajuste o enquadramento pelas alças da prévia.',7500)

    def _select_chroma_fill(self,host,fill):
        self.side_tabs.setCurrentWidget(self.props_scroll)
        self.refresh([fill.id])
        group=next((item for item in self.props_scroll.findChildren(InspectorGroup)
                    if item.toggle.text().endswith('Movimento e velocidade')),None)
        if group:
            group.toggle.setChecked(True)
        lead,_,duration=host.chroma_fill_span(fill)
        start=host.timeline_start+lead
        if duration>0 and not start<=self.timeline.view.cursor_time<start+duration:
            self.seek_to(start+min(duration/2,.5/self.project.fps))

    def _set_chroma_fill(self,clip_id,source):
        clip=self.project.clip(clip_id)
        if (not clip or clip.kind not in ('image','video') or
                not self.project.track_is_editable(clip.track_id)):
            return
        kind=''
        if source:
            from berofel.services.chroma_key import chroma_backend
            path=Path(source)
            if not path.is_file():
                QMessageBox.warning(self,'Preencher o Chroma Key','O arquivo escolhido não foi encontrado.')
                return
            if not supports_filter(chroma_backend(clip.chroma_color)):
                QMessageBox.warning(self,'Preencher o Chroma Key','O filtro de cor não está disponível no FFmpeg.')
                return
            source=str(path.resolve())
            kind='image' if path.suffix.casefold() in LibraryDock.IMAGE else 'video'
            duration,has_video,_=media_info(source)
            if not has_video or (kind=='video' and (not math.isfinite(duration) or duration<=0)):
                QMessageBox.warning(self,'Preencher o Chroma Key',
                                    'Escolha uma imagem válida ou um vídeo com duração conhecida.')
                return
        self.snapshot()
        clip.chroma_fill_clip_id=''
        clip.chroma_fill_source=source
        clip.chroma_fill_kind=kind
        clip.chroma_fill_anchor=clip.start
        if source:
            clip.chroma_enabled=True
            if source not in self.project.media:
                self.project.media.append(source)
        self.refresh([clip_id])

    def _start_chroma_sample(self,clip_id):
        clip=self.project.clip(clip_id)
        if (not clip or clip.kind not in ('video','image') or
                not self.project.track_is_editable(clip.track_id)):
            QMessageBox.information(self,'Conta-gotas','Selecione um clipe de vídeo ou imagem em uma faixa editável.')
            return
        cursor=self.timeline.view.cursor_time
        at=(cursor if clip.timeline_start<=cursor<clip.timeline_end
            else clip.timeline_start+min(.1,clip.duration/2))
        def arm_sample():
            self._chroma_area_target=None
            self._chroma_tracking_request=None
            self.preview_image.region_mode=False
            self.preview_image.color_sample_mode=True
            self.preview_image.setCursor(Qt.CursorShape.CrossCursor)
            self._chroma_sample_clip_id=clip_id
            self.statusBar().showMessage('Clique na cor a remover no quadro isolado.')
        self._show_chroma_source(clip,at,arm_sample)

    def _show_chroma_source(self,clip,at,callback,*,raw=False):
        if not raw:
            isolated=copy.deepcopy(self.project)
            source=isolated.clip(clip.id)
            source.chroma_enabled=False
            source.brightness=0.
            source.contrast=source.saturation=1.
            isolated.clips=[source]
        output=str(Path(tempfile.gettempdir())/
            f'bfs_chroma_sample_{id(self)}_{new_id()}.png')
        self._preview_files.append(output)
        self.stop_playback()
        self._frame_debounce.stop()
        token=self._preview_token
        def render(progress,control=None,stage=None):
            if stage:stage('FFmpeg · quadro isolado do Chroma Key')
            if raw:render_source_frame(clip,at,output,control=control)
            else:render_frame(isolated,at,output,control=control)
            return output
        def ready(path):
            if token==self._preview_token and self.project.clip(clip.id) is clip:
                self.preview_stack.setCurrentWidget(self.preview_image)
                self.preview_image.load(path)
                callback()
        self._ui_task(render,ready,label='Quadro isolado do Chroma Key')

    def _start_chroma_region(self,clip_id):
        clip=self.project.clip(clip_id)
        if not clip or clip.kind not in ('video','image') or not self.project.track_is_editable(clip.track_id):
            return
        cursor=self.timeline.view.cursor_time
        at=cursor if clip.timeline_start<=cursor<clip.timeline_end else clip.timeline_start
        self.seek_to(at)
        def arm_area():
            self._chroma_area_target=clip.id
            self._chroma_tracking_request=None
            self.preview_image.color_sample_mode=False
            self.preview_image.region_mode=True
            self.preview_image.setFocus()
            self.preview_image.setCursor(Qt.CursorShape.CrossCursor)
            self.statusBar().showMessage(
                'Contorne a área com um retângulo, deixando espaço de fundo ao redor do assunto. Esc cancela.')
        self._show_chroma_source(clip,at,arm_area,raw=True)

    def _accept_chroma_region(self,area):
        target=getattr(self,'_chroma_area_target',None)
        if target is None:
            self._track_chroma_region(area)
            return
        self._chroma_area_target=None
        clip=self.project.clip(target)
        if not clip or self.selected_ids!=[target] or not self.project.track_is_editable(clip.track_id):
            return
        from berofel.services.chroma_key import supports_contour, validate_region
        region=validate_region(area)
        self.snapshot()
        if not clip.chroma_enabled:
            clip.chroma_region_method='edges' if supports_contour(supports_filter) else 'color'
        clip.chroma_enabled=True
        clip.chroma_region=list(region)
        self.refresh([clip.id])
        self.statusBar().showMessage('A máscara do Chroma Key está limitada à área marcada.')

    def _accept_chroma_sample(self,color):
        clip_id=getattr(self,'_chroma_sample_clip_id',None)
        self._chroma_sample_clip_id=None
        self.preview_image.unsetCursor()
        clip=self.project.clip(clip_id) if clip_id else None
        if clip and self.project.track_is_editable(clip.track_id):
            from berofel.services.chroma_key import chroma_backend
            if not supports_filter(chroma_backend(color)):
                self.statusBar().showMessage('O filtro para essa cor não está disponível no FFmpeg.')
                self.render_current_frame()
                return
            self.snapshot()
            clip.chroma_color=str(color)
            if clip.chroma_region and clip.chroma_region_method=='edges':
                clip.chroma_region_method='color_edges'
            clip.chroma_enabled=True
            self.refresh([clip.id])
            self.statusBar().showMessage(f'Cor amostrada no clipe selecionado: {color}')
        self.render_current_frame()

    def _choose_chroma_tracking(self,base_id):
        base=self.project.clip(base_id)
        if not base or not base.chroma_enabled:
            return
        track_order={track.id:index for index,track in enumerate(self.project.tracks)}
        overlays=[clip for clip in self.project.clips if clip.kind in ('video','image') and
                  track_order[clip.track_id]>track_order[base.track_id] and
                  not self.project.track(clip.track_id).hidden and
                  self.project.track_is_editable(clip.track_id) and
                  min(base.timeline_end,clip.timeline_end)-max(base.timeline_start,clip.timeline_start)>=.4]
        if not overlays:
            QMessageBox.information(self,'Vincular vídeo',
                'Posicione o vídeo a inserir numa camada abaixo do Chroma Key, com os dois clipes sobrepostos no tempo.')
            return
        labels=[f'{index+1}. {clip.title or Path(clip.source).name} · {self.project.track(clip.track_id).name}'
                for index,clip in enumerate(overlays)]
        label,accepted=QInputDialog.getItem(self,'Vincular vídeo','Vídeo que aparece através do recorte',
                                           labels,0,False)
        if not accepted:
            return
        overlay=overlays[labels.index(label)]
        first=max(base.timeline_start,overlay.timeline_start)
        stop=min(base.timeline_end,overlay.timeline_end)
        cursor=self.timeline.view.cursor_time
        start=cursor if first<=cursor<stop-.4 else first
        fields=('pos_x','pos_y','scale')
        local_start,local_end=start-overlay.timeline_start,stop-overlay.timeline_start
        if any(local_start<=key['t']<local_end for field in fields for key in overlay.keyframes.get(field,())):
            if QMessageBox.question(self,'Substituir movimento no trecho',
                    'O rastreamento substituirá a posição e a escala animadas neste intervalo. Continuar?'
                    )!=QMessageBox.StandardButton.Yes:
                return
        self.seek_to(start)
        revision=project_edit_fingerprint(self.project)
        def arm_tracking():
            self._chroma_area_target=None
            self._chroma_tracking_request=(base.id,overlay.id,start,stop,revision)
            self.preview_image.color_sample_mode=False
            self.preview_image.region_mode=True
            self.preview_image.setFocus()
            self.preview_image.setCursor(Qt.CursorShape.CrossCursor)
            self.statusBar().showMessage('Arraste um retângulo ao redor da tela, com folga para o movimento. Esc cancela.')
        self._show_chroma_source(base,start,arm_tracking)

    def _cancel_chroma_tracking(self):
        self._chroma_area_target=None
        self._chroma_tracking_request=None
        self.render_current_frame()

    def _track_chroma_region(self,area):
        request=getattr(self,'_chroma_tracking_request',None)
        self._chroma_tracking_request=None
        if not request:
            return
        base_id,overlay_id,start,stop,revision=request
        if project_edit_fingerprint(self.project)!=revision:
            self.statusBar().showMessage('O projeto mudou. Marque novamente a área a acompanhar.')
            self.render_current_frame()
            return
        from berofel.services.chroma_tracking import track_screen
        working=copy.deepcopy(self.project)
        base,overlay=working.clip(base_id),working.clip(overlay_id)
        def worker(progress,control=None,stage=None):
            if stage:stage('Acompanhando a área colorida')
            return track_screen(working,base,overlay,area,start,stop,control=control,progress=progress)
        def ready(keys):
            if project_edit_fingerprint(self.project)!=revision:
                self.statusBar().showMessage('O projeto mudou. O movimento calculado ficou sem aplicação.')
                return
            target=self.project.clip(overlay_id)
            local_start,local_end=start-target.timeline_start,stop-target.timeline_start
            self.snapshot()
            for field,points in keys.items():
                others={point['t']:point for point in target.keyframes.get(field,[])
                        if not local_start-1e-6<=point['t']<local_end}
                boundaries=([max(0.,local_start-.001)] if local_start>1e-5 else [])
                if local_end<target.duration-1e-5:
                    boundaries.append(local_end)
                for boundary in boundaries:
                    if not any(abs(t-boundary)<1e-5 for t in others):
                        others[boundary]=dict(t=boundary,value=value_at(target,field,boundary),easing='linear')
                target.keyframes[field]=sorted([*others.values(),*points],key=lambda point:point['t'])
            self.refresh([target.id])
            self.statusBar().showMessage('Posição e escala vinculadas por keyframes. Ctrl+Z desfaz.')
        self.render_current_frame()
        self._task(worker,ready,label='Rastrear tela · Chroma Key')

    def begin_voice_eq_edit(self,clip_id):
        clip=self.project.clip(clip_id)
        if not clip or not self.project.track_is_editable(clip.track_id):
            return
        self.snapshot()
        self._voice_eq_snapshot_pending=True

    def apply_voice_eq_edit(self,clip_id,values,bypass,preset_name):
        clip=self.project.clip(clip_id)
        if (not clip or not self.project.track_is_editable(clip.track_id) or
                clip.kind not in ('audio','video') or not clip.include_audio):
            return
        fields={'voice_eq_bass_db':float(values['bass_db']),
                'voice_eq_mids_db':float(values['mids_db']),
                'voice_eq_treble_db':float(values['treble_db']),
                'voice_pitch_semitones':float(values['pitch_semitones']),
                'voice_dsp_bypass':bool(bypass),
                'voice_dsp_preset':str(preset_name)}
        changed=any(getattr(clip,key)!=value for key,value in fields.items())
        if not changed:
            if self._voice_eq_snapshot_pending and self.history:
                self.history.pop()
            self._voice_eq_snapshot_pending=False
            return
        resume_preview=bool(self.live.active and not self.live.paused)
        resume_at=self.timeline.view.cursor_time
        for key,value in fields.items():setattr(clip,key,value)
        self._voice_eq_snapshot_pending=False
        playback_clip=(self._playback_snapshot.clip(clip.id)
                       if self._playback_snapshot is not None else None)
        if (resume_preview and playback_clip and
                self.live.update_voice_eq(clip.id,fields,bypass)):
            self._playback_snapshot=copy.deepcopy(self.project)
            self._preview_token+=1  # pending prefetched window used stale EQ
            self._preview_next_pending=False
            self.live.discard_prefetch()
            self._refresh_voice_edit_ui(clip.id)
            self.statusBar().showMessage('EQ atualizado durante a reprodução sem reiniciar o TTS nem o FFmpeg.')
            return
        self.refresh([clip.id])
        if resume_preview:
            # FFmpeg's current pipe cannot mutate a filter graph in place. Rebuild
            # from the exact playhead with the new DSP instead of silently leaving
            # playback stopped after the user releases a control.
            self.timeline.set_cursor(resume_at)
            self.transport.set_time(resume_at,self.project.duration,self.project.fps)
            self._frame_debounce.stop()
            QTimer.singleShot(0,self.toggle_play)

    def copy_voice_adjustments(self,clip_id):
        clip=self.project.clip(clip_id)
        if (not clip or not self.project.track_is_editable(clip.track_id) or
                clip.kind not in ('audio','video') or not clip.include_audio):
            return False
        self._voice_adjustment_clipboard={key:copy.deepcopy(getattr(clip,key)) for key in (
            'voice_eq_bass_db','voice_eq_mids_db','voice_eq_treble_db',
            'voice_pitch_semitones','voice_dsp_bypass','voice_dsp_preset',
            'speed','preserve_pitch')}
        self.statusBar().showMessage(f'Ajustes de voz copiados de “{clip.title or "clipe"}”.')
        return True

    def paste_voice_adjustments(self,clip_id):
        values=self._voice_adjustment_clipboard
        clip=self.project.clip(clip_id)
        if not values:
            self.statusBar().showMessage('Copie primeiro os ajustes de outro clipe de áudio.')
            return False
        if (not clip or not self.project.track_is_editable(clip.track_id) or
                clip.kind not in ('audio','video') or not clip.include_audio):
            self.statusBar().showMessage('Selecione um clipe de áudio editável para colar os ajustes.')
            return False
        speed=float(values['speed'])
        copy_speed=.70<=speed<=1.30
        linked=self.project.linked_av_members(clip_id)
        linked_speed_change=(copy_speed and any(abs(member.speed-speed)>1e-6
                                                for member in linked))
        linked_pitch_mode_change=(copy_speed and any(
            member.preserve_pitch!=bool(values['preserve_pitch']) for member in linked))
        if ((linked_speed_change or linked_pitch_mode_change) and
                not self.project.can_edit_linked_av(clip_id)):
            self.statusBar().showMessage('Desbloqueie todas as faixas AV vinculadas para colar a velocidade.')
            return False
        fields={key:copy.deepcopy(values[key]) for key in (
            'voice_eq_bass_db','voice_eq_mids_db','voice_eq_treble_db',
            'voice_pitch_semitones','voice_dsp_bypass','voice_dsp_preset')}
        changed=any(getattr(clip,key)!=value for key,value in fields.items())
        changed=changed or linked_speed_change or linked_pitch_mode_change
        if not changed:return False
        resume_preview=bool(self.live.active and not self.live.paused)
        resume_at=self.timeline.view.cursor_time
        self.snapshot()
        for key,value in fields.items():setattr(clip,key,value)
        if copy_speed:
            self.project.set_speed(clip_id,speed)
            self.project.set_pitch_preservation(clip_id,bool(values['preserve_pitch']))
        self.refresh([clip_id])
        if resume_preview:
            self.timeline.set_cursor(resume_at)
            self.transport.set_time(resume_at,self.project.duration,self.project.fps)
            self._frame_debounce.stop()
            QTimer.singleShot(0,self.toggle_play)
        message='Ajustes de EQ e pitch colados'
        message+=(' com a velocidade do clipe. ' if copy_speed else
                  '; velocidade mantida porque a origem está fora do intervalo do painel. ')
        self.statusBar().showMessage(message+'Ctrl+Z para desfazer.')
        return True

    def _refresh_voice_edit_ui(self,clip_id):
        """Refresh clip/inspector widgets without stopping a live audio graph."""
        self.timeline.set_project(self.project,self.selected_ids)
        chosen=self.project.clip(self.selected_ids[0]) if len(self.selected_ids)==1 else None
        if hasattr(self,'narration_panel'):
            lane=self.project.track(chosen.track_id) if chosen else None
            self.narration_panel.set_clip(chosen,editable=bool(lane and not lane.locked))
        self._update_properties()
        self.actions_panel.set_context(self.project,self.selected_ids,self.active_track_id,
                                       self.timeline.view.cursor_time)

    def move_clip(self,clip_id,track_id,at):
        c=self.project.clip(clip_id)
        if not c or (c.track_id==track_id and abs(c.timeline_start-at)<.02):return
        if not self.project.track_is_editable(c.track_id) or not self.project.track_is_editable(track_id):
            self.refresh(self.selected_ids)
            self.statusBar().showMessage('Desbloqueie as duas camadas para mover o bloco.');return
        self.snapshot()
        self.project.move_clip(clip_id,track_id,at)
        self.active_track_id=track_id
        self.refresh(self.selected_ids or [clip_id])

    def batch_move(self,moves):
        if not moves:return
        if any(not self.project.track_is_editable(self.project.clip(cid).track_id) or
                   not self.project.track_is_editable(tid) for cid,tid,_ in moves if self.project.clip(cid)):
            self.statusBar().showMessage('Uma das camadas está bloqueada.');self.refresh(self.selected_ids);return
        self.snapshot()
        for cid,tid,at in moves:self.project.move_clip(cid,tid,at)
        self.refresh([cid for cid,_,_ in moves])

    def trim_clip(self,clip_id,side,at):
        c=self.project.clip(clip_id)
        if not c:return
        if c.kind in ('video','audio') and not self.project.can_edit_linked_av(clip_id):
            self.statusBar().showMessage('Desbloqueie todas as faixas AV vinculadas para aparar sem dessincronizar.')
            self.refresh(self.selected_ids or [clip_id]);return
        self.snapshot()
        updated=self.project.trim_clip(clip_id,side,at)
        if not updated:self.history.pop()
        self.refresh(self.selected_ids or [clip_id])

    def _mode_status(self,blade):
        slide=self.timeline.view.slide_mode if hasattr(self,'timeline') else False
        if hasattr(self,'select_tool_btn'):
            self.select_tool_btn.setChecked(not blade and not slide)
            self.blade_tool_btn.setChecked(blade)
            self.slide_tool_btn.setChecked(slide)
        message=('Lâmina ativa: clique para dividir blocos.' if blade else
                 'Slide ativo: arraste um clipe entre vizinhos; os limites da sequência ficam preservados.'
                 if slide else 'Selecionar ativo: arraste blocos e bordas.')
        self.statusBar().showMessage(message)

    def activate_select(self):
        self.timeline.view.blade_mode=False
        self.timeline.view.slide_mode=False
        self._mode_status(False)
        self.timeline.view.setFocus()

    def activate_blade(self):
        self.timeline.view.blade_mode=True
        self.timeline.view.slide_mode=False
        self._mode_status(True)
        self.timeline.view.setFocus()

    def activate_slide(self):
        self.timeline.view.blade_mode=False
        self.timeline.view.slide_mode=True
        self._mode_status(False)
        self.timeline.view.setFocus()

    def _slide_dragged(self,clip_id,delta):
        if abs(float(delta))<1e-5:return
        target=self.project.clip(clip_id)
        if target is None:return
        selection=[target.id]
        if target.group_id:
            selection.extend(clip.id for clip in self.project.clips
                if clip.id!=target.id and clip.group_id==target.group_id and
                abs(clip.timeline_start-target.timeline_start)<.001 and
                abs(clip.timeline_end-target.timeline_end)<.001)
        self.snapshot()
        changed=self.project.slide_clip(clip_id,delta)
        if not changed:
            self.history.pop()
            self.refresh(selection)
            self.statusBar().showMessage(
                'Slide recusado: confira os dois vizinhos, as bordas da fonte e o bloqueio das faixas.')
            return
        self.refresh(selection)
        self.statusBar().showMessage(
            f'Slide aplicado: {delta:+.3f}s · sequência e grupos vinculados preservados. Ctrl+Z para desfazer.')

    def split_on_blade(self,clip_id,at):
        c=self.project.clip(clip_id)
        if not c:return
        if not c.timeline_start+.05<at<c.timeline_end-.05:return
        linked={clip_id}
        if c.group_id:
            linked.update(x.id for x in self.project.clips if x.group_id==c.group_id and
                          x.timeline_start+.05<at<x.timeline_end-.05)
            if any(not self.project.track_is_editable(x.track_id)
                   for x in self.project.clips if x.id in linked):
                self.statusBar().showMessage('Corte cancelado: desbloqueie todas as faixas do grupo de áudio/vídeo.')
                return
        if not self.project.track_is_editable(c.track_id):
            self.statusBar().showMessage('Corte cancelado: a camada selecionada está bloqueada.')
            return
        self._split_and_select_right(linked,at)

    def split_at_cursor(self):
        if not self.selected_ids:
            QMessageBox.information(self,'Dividir','Selecione os blocos que deseja dividir.');return
        t=self.timeline.view.cursor_time
        inside=[c for c in self.project.clips if c.id in self.selected_ids and
                c.timeline_start+.05<t<c.timeline_end-.05]
        if not inside:
            QMessageBox.information(self,'Dividir','Posicione o cursor sobre os blocos selecionados.');return
        candidate_groups={c.group_id for c in inside if c.group_id}
        blocked_groups={group for group in candidate_groups if any(
            not self.project.track_is_editable(member.track_id)
            for member in self.project.clips if member.group_id==group and
            member.timeline_start+.05<t<member.timeline_end-.05)}
        ids={c.id for c in inside if self.project.track_is_editable(c.track_id) and
             c.group_id not in blocked_groups}
        groups={self.project.clip(cid).group_id for cid in ids
                if self.project.clip(cid) and self.project.clip(cid).group_id}
        ids.update(c.id for c in self.project.clips if c.group_id in groups and
                   c.group_id not in blocked_groups and c.timeline_start+.05<t<c.timeline_end-.05 and
                   self.project.track_is_editable(c.track_id))
        if not ids:
            self.statusBar().showMessage('Corte cancelado: desbloqueie as faixas dos clipes selecionados e vinculados.')
            return
        if self._split_and_select_right(ids,t) and blocked_groups:
            self.statusBar().showMessage('Grupos em camadas bloqueadas foram preservados; os outros clipes foram divididos.')

    def _split_and_select_right(self,ids,at):
        originals={clip.id:clip for clip in self.project.clips if clip.id in ids}
        existing={clip.id for clip in self.project.clips}
        self.snapshot()
        changed=self.project.split_at_timeline(ids,at)
        if not changed:
            self.history.pop()
            self.statusBar().showMessage('Nenhum clipe pôde ser dividido nesse ponto.')
            return False
        selected_sources={(originals[key].director_source_id or key,originals[key].track_id)
                          for key in changed}
        right=[clip.id for clip in self.project.clips if clip.id not in existing and
               (clip.director_source_id,clip.track_id) in selected_sources and abs(clip.timeline_start-at)<1e-6]
        self._autosave()
        self.refresh(right)
        return True

    def ripple_delete_selected(self):
        if not self.selected_ids:return
        self.snapshot()
        removed=self.project.ripple_delete(set(self.selected_ids))
        if removed:
            self.refresh([])
            self.statusBar().showMessage(f'{removed} blocos removidos; espaço fechado apenas nas faixas afetadas.')
        else:
            self.history.pop()

    def roll_edit_selected(self,anchor_id=None):
        candidates=[self.project.clip(cid) for cid in self.selected_ids]
        candidates=[clip for clip in candidates if clip and clip.kind in ('video','audio')]
        if anchor_id:
            anchor=self.project.clip(anchor_id)
            if anchor:
                candidates=[anchor]
        pair=None
        if len(candidates)>=2:
            candidates=sorted(candidates,key=lambda clip:clip.timeline_start)
            pair=(candidates[0],candidates[1])
        elif candidates:
            anchor=candidates[0]
            neighbors=[clip for clip in self.project.clips if clip.id!=anchor.id and
                       clip.track_id==anchor.track_id and clip.kind in ('video','audio')]
            previous=next((clip for clip in sorted(neighbors,key=lambda item:item.timeline_end,
                             reverse=True) if abs(clip.timeline_end-anchor.timeline_start)<.02),None)
            following=next((clip for clip in sorted(neighbors,key=lambda item:item.timeline_start)
                             if abs(anchor.timeline_end-clip.timeline_start)<.02),None)
            pair=(previous,anchor) if previous else (anchor,following) if following else None
        if not pair or not pair[0] or not pair[1]:
            QMessageBox.information(self,'Roll · ajustar emenda',
                'Selecione dois clipes adjacentes da mesma faixa ou um clipe que toque outro.')
            return
        left,right=pair
        if (left.track_id!=right.track_id or not self.project.track_is_editable(left.track_id)):
            QMessageBox.information(self,'Roll · ajustar emenda',
                'Os dois clipes precisam estar na mesma faixa desbloqueada.')
            return
        delta,ok=QInputDialog.getDouble(self,'Roll · ajustar emenda',
            'Deslocamento da emenda em segundos (positivo estende o clipe da esquerda):',
            0.,-min(left.duration-.1,right.start/max(.25,right.speed)),
            min(right.duration-.1,(left.source_length-left.end)/max(.25,left.speed)
                if left.source_length>left.end else 0.),3)
        if not ok or abs(delta)<1e-7:return
        self.snapshot()
        changed=self.project.roll_edit(left.id,right.id,delta)
        if not changed:
            self.history.pop()
            QMessageBox.information(self,'Roll · ajustar emenda',
                'A emenda não pode avançar além das bordas da mídia ou das faixas vinculadas.')
            return
        self.refresh(changed)
        self.statusBar().showMessage(
            f'Emenda deslocada {delta:+.3f}s; duração externa preservada. Ctrl+Z para desfazer.')

    def slide_edit_selected(self):
        candidates=[self.project.clip(cid) for cid in self.selected_ids]
        candidates=[clip for clip in candidates if clip and clip.kind in ('video','audio','image')]
        if len(candidates)!=1:
            QMessageBox.information(self,'Slide','Selecione exatamente um clipe entre dois vizinhos da faixa.')
            return
        clip=candidates[0]
        delta,ok=QInputDialog.getDouble(self,'Slide · deslocar clipe entre vizinhos',
            'Deslocamento em segundos (positivo move à direita; os vizinhos ajustam):',
            .5,-3600.,3600.,3)
        if not ok or abs(delta)<1e-7:return
        old_start=clip.timeline_start
        self.snapshot()
        changed=self.project.slide_clip(clip.id,delta)
        if not changed:
            self.history.pop()
            QMessageBox.information(self,'Slide indisponível',
                'O clipe precisa ter vizinhos contíguos na faixa. Confira também os limites da fonte '
                'e se todas as faixas do grupo AV estão desbloqueadas.')
            return
        self.refresh(changed)
        moved=self.project.clip(clip.id)
        actual=moved.timeline_start-old_start if moved else delta
        self.statusBar().showMessage(
            f'Slide aplicado: clipe deslocado {actual:+.3f}s; sequência preservada. Ctrl+Z para desfazer.')

    def slip_selected(self):
        candidates=[self.project.clip(cid) for cid in self.selected_ids]
        candidates=[clip for clip in candidates if clip and clip.kind in ('video','audio','image')
                    and self.project.track_is_editable(clip.track_id)]
        if not candidates:
            QMessageBox.information(self,'Slip da fonte',
                'Selecione um clipe editável de vídeo, áudio ou imagem.')
            return
        delta,ok=QInputDialog.getDouble(self,'Slip da fonte',
            'Deslocar o conteúdo dentro do arquivo (segundos). O clipe não muda de posição nem duração:',
            0.,-360000.,360000.,3)
        if not ok or abs(delta)<1e-7:return
        old_start=candidates[0].start
        self.snapshot()
        changed=[];processed=set()
        for clip in candidates:
            if clip.id in processed:continue
            altered=self.project.slip_clip(clip.id,delta)
            processed.update(altered);changed.extend(altered)
        if not changed:
            self.history.pop()
            self.statusBar().showMessage('O deslocamento foi limitado pelo início/fim da mídia.')
            return
        self.refresh(changed)
        actual=self.project.clip(changed[0]).start-old_start
        self.statusBar().showMessage(
            f'Slip aplicado: {actual:+.3f}s na fonte; posição e duração na timeline preservadas. Ctrl+Z para desfazer.')

    def create_proxies(self):
        selected=list({c.source for c in self.project.clips if c.id in self.selected_ids and c.kind=='video'})
        if not selected:
            QMessageBox.information(self,'Proxies','Selecione blocos de vídeo para gerar proxies de prévia.');return
        if self.active_task is not None:
            QMessageBox.information(self,'Batata Quente','Cancele ou finalize a tarefa atual antes.');return
        sources=selected
        def work(progress,control=None,stage=None):
            results=[]
            for i,source in enumerate(sources):
                if control:control.checkpoint()
                def update(cur,total,index=i):
                    if progress:progress(index*100+int(100*cur/max(1,total)),len(sources)*100)
                results.append(create_proxy(source,on_progress=update,control=control,stage=stage))
            return results
        def ready(paths):
            self.statusBar().showMessage(f'{len(paths)} proxy(s) pronto(s). Preview usará os arquivos leves; exportação será original.')
        self._task(work,ready,label=f'Gerar proxy de {len(sources)} vídeo(s)')

    def group_selected(self):
        if len(self.selected_ids)<2:
            self.statusBar().showMessage('Selecione dois ou mais blocos para agrupar (Ctrl+clique).');return
        self.snapshot()
        group=self.project.group_clips(set(self.selected_ids))
        if group:
            self.refresh(self.selected_ids)
            self.statusBar().showMessage('Clipes agrupados. Arraste um para mover todos juntos.')
        else:self.history.pop()

    def ungroup_selected(self):
        if not self.selected_ids:return
        self.snapshot()
        if self.project.ungroup_clips(set(self.selected_ids)):
            self.refresh(self.selected_ids)
        else:self.history.pop()

    def choose_gap_layer(self):
        tracks=[track for track in self.project.tracks if any(
            clip.track_id==track.id for clip in self.project.clips)]
        if not tracks:
            self.statusBar().showMessage('Não há clipes para compactar.')
            return
        labels=[f'{index+1}. {track.name}' for index,track in enumerate(tracks)]
        start=next((index for index,track in enumerate(tracks) if track.id==self.active_track_id),0)
        label,accepted=QInputDialog.getItem(self,'Fechar lacunas','Camada',
                                          labels,start,False)
        if accepted:
            self._close_gaps_in_layer(tracks[labels.index(label)].id)

    def _close_gaps_in_layer(self,track_id):
        ids={clip.id for clip in self.project.clips if clip.track_id==track_id}
        self._apply_close_gaps(ids,primary_track_id=track_id)

    def close_selected_gaps(self):
        ids=set(self.selected_ids)
        if len(ids)<2:
            chosen=self.project.clip(self.selected_ids[0]) if self.selected_ids else None
            track_id=chosen.track_id if chosen else self.active_track_id
            return self._close_gaps_in_layer(track_id)
        self._apply_close_gaps(ids)

    def _apply_close_gaps(self,ids,*,primary_track_id=None):
        before=self._copy_edit_state(self.history[-1] if self.history else None)
        result=self.project.close_gaps(ids,primary_track_id=primary_track_id)
        if result['blocked'] or not result['moved']:
            self.statusBar().showMessage('Nenhuma lacuna fechada; a seleção tem obstáculos, bloqueios ou não contém lacunas.')
            return
        self.history.append(before)
        self.history=self.history[-80:]
        self.future.clear()
        self.refresh(self.selected_ids)
        self.statusBar().showMessage(f'{result["seconds"]:.2f}s de lacunas fechadas em {result["moved"]} clipe(s). Ctrl+Z desfaz.')

    def apply_volume_many(self,ids,value):
        before=len(self.history);self.snapshot()
        changed=self.project.set_volume_many(set(ids),value)
        if not changed:
            if len(self.history)>before:self.history.pop()
            return
        self.refresh(changed)
        self.statusBar().showMessage(f'Volume aplicado a {len(changed)} clipe(s) com áudio; keyframes preservados. Ctrl+Z desfaz.')

    def apply_speed_many(self,ids,value,reflow=False):
        if value is None:
            self.statusBar().showMessage('Escolha uma velocidade antes de aplicar.');return
        before=len(self.history);self.snapshot()
        try:changed=self.project.set_speed_many(set(ids),float(value),reflow=bool(reflow))
        except ValueError as exc:
            if len(self.history)>before:self.history.pop()
            QMessageBox.information(self,'Velocidade em lote',str(exc));return
        if not changed:
            if len(self.history)>before:self.history.pop()
            return
        self.refresh(changed)
        self.statusBar().showMessage(f'Velocidade absoluta {float(value):g}× aplicada a {len(changed)} clipe(s). Ctrl+Z desfaz.')

    def separate_audio(self):
        if len(self.selected_ids)!=1:
            QMessageBox.information(self,'Separar áudio','Selecione um vídeo por vez.');return
        c=self.project.clip(self.selected_ids[0])
        if not c or c.kind!='video' or not c.include_audio or not self.project.track_is_editable(c.track_id):
            QMessageBox.information(self,'Separar áudio','Selecione um vídeo com áudio habilitado e faixa destravada.');return
        _,_,has_audio=media_info(c.source)
        if not has_audio:
            QMessageBox.information(self,'Separar áudio','O arquivo não contém uma faixa de áudio.');return
        self.snapshot()
        index=next((i for i,t in enumerate(self.project.tracks) if t.id==c.track_id),0)+1
        track=self.project.add_track('Áudio separado',index)
        source_track=self.project.track(c.track_id)
        track.volume=source_track.volume
        track.pan=source_track.pan
        track.muted=source_track.muted
        track.solo=source_track.solo
        from berofel.core.project import new_id
        group=c.group_id or new_id()
        c.group_id=group;c.include_audio=False
        audio_clip=Clip(source=c.source,start=c.start,end=c.end,title=c.title+' · áudio',
                        track_id=track.id,timeline_start=c.timeline_start,kind='audio',
                        speed=c.speed,source_length=c.source_length,volume=c.volume,
                        audio_fade_in=c.audio_fade_in,audio_fade_out=c.audio_fade_out,
                        audio_highpass=c.audio_highpass,audio_lowpass=c.audio_lowpass,
                        audio_denoise=c.audio_denoise,preserve_pitch=c.preserve_pitch,
                        keyframes={'volume':copy.deepcopy(c.keyframes.get('volume',[]))},
                        group_id=group)
        self.project.add_clip(audio_clip)
        self.refresh([c.id,audio_clip.id])
        self.statusBar().showMessage('Áudio separado e vinculado ao vídeo. Ctrl+Shift+G desvincula.')

    def add_marker(self):
        self.snapshot()
        t=self.timeline.view.cursor_time
        marker=self.project.add_marker(t,f'Marcador {len(self.project.markers)+1}')
        self.refresh(self.selected_ids)
        self.statusBar().showMessage(f'⚑ Marcador em {marker["time"]:.2f}s. Ctrl+Z para desfazer.')

    def make_transition(self, preset=None):
        candidates=[c for c in self.project.clips if c.id in self.selected_ids and c.kind in ('video','image')]
        if not candidates:
            QMessageBox.information(self,'Dissolvência','Selecione um ou dois blocos visuais da mesma camada.');return
        candidates.sort(key=lambda c:c.timeline_start)
        if len(candidates)==1:
            first=candidates[0]
            successors=sorted((c for c in self.project.clips if c.track_id==first.track_id and
                               c.id!=first.id and c.kind in ('video','image') and
                               c.timeline_start>=first.timeline_start),key=lambda c:c.timeline_start)
            if not successors:
                QMessageBox.information(self,'Dissolvência','Não há próximo bloco nessa camada.');return
            candidates=[first,successors[0]]
        labels=TRANSITION_STYLES
        if preset in labels:
            style=str(preset);kind=labels[style]
        else:
            kind,ok=QInputDialog.getItem(self,'Transição','Efeito:',list(labels.values()),0,False)
            if not ok:return
            style={label:key for key,label in labels.items()}[kind]
        duration,ok=QInputDialog.getDouble(self,'Transição','Duração da transição (segundos):',
                                           .4,.05,10.,2)
        if not ok:return
        self.snapshot()
        if not self.project.transition_overlap(candidates[0].id,candidates[1].id,duration,style=style):
            self.history.pop()
            QMessageBox.information(self,'Dissolvência',
                'Use dois clipes visuais editáveis da mesma camada e desbloqueie as faixas '
                'de áudio vinculadas para manter a transição sincronizada.');return
        self.refresh([c.id for c in candidates[:2]])
        self.statusBar().showMessage(f'{kind} de {duration:.2f}s entre blocos (com crossfade de áudio).')

    def _drop_transition(self,style,track_id,position,owner_id=''):
        owner=self.project.clip(owner_id) if owner_id else None
        suggested=owner.placed_transition.get('duration',.4) if owner else .4
        preset=FX_REGISTRY.get(style)
        if preset:
            try:
                require_fx_filters(preset)
            except (ValueError,OSError) as exc:
                self.statusBar().showMessage(str(exc),7000)
                return
        name=preset.name if preset else TRANSITION_STYLES[style]
        prompt=(name+' · duração em segundos\nUsa o último quadro do clipe anterior, sem mover a timeline.'
                if preset else name+' · duração em segundos')
        if preset and preset.operation=='cut':
            duration,accepted=.4,True
        else:
            duration,accepted=QInputDialog.getDouble(self,'Posicionar transição',prompt,suggested,.05,10.,2)
        if not accepted:
            return
        working=copy.deepcopy(self.project)
        fps=max(1,self.project.fps)
        position=round(position*fps)/fps
        try:
            selected=place_transition(working,track_id,position,duration,style,
                owner_id=owner_id,snap=min(.4,10/self.timeline.view.pps))
        except ValueError as exc:
            self.statusBar().showMessage(str(exc),7000)
            return
        self.snapshot()
        self.project=working
        self.refresh([selected])
        if preset:
            self.library.fx.remember(style)
        self.statusBar().showMessage('Junção atualizada. Use a aba FX para remover a transição.')

    def _resize_fx_transition(self,clip_id,seconds):
        owner=self.project.clip(clip_id)
        if owner is None or owner.placed_transition.get('style') not in FX_REGISTRY:
            return
        working=copy.deepcopy(self.project)
        try:
            place_transition(working,owner.track_id,owner.timeline_start,max(.05,seconds),
                             owner.placed_transition['style'],owner_id=clip_id,snap=.002)
        except ValueError as exc:
            self.statusBar().showMessage(str(exc),6500)
            return
        if working!=self.project:
            self.snapshot()
            self.project=working
            self.refresh([clip_id])

    def set_speed(self,clip_id,value):
        if value is None:return
        c=self.project.clip(clip_id)
        if not c or abs(c.speed-float(value))<1e-6:return
        if c.kind in ('video','audio') and not self.project.can_edit_linked_av(clip_id):
            self.statusBar().showMessage('Desbloqueie todas as faixas AV vinculadas para alterar a velocidade.')
            return
        self.snapshot()
        if not self.project.set_speed(clip_id,float(value)):
            self.history.pop();return
        self.refresh([clip_id])
        self.statusBar().showMessage(f'Velocidade {float(value):g}×; áudio e duração ajustados automaticamente.')

    def set_narration_speed(self,clip_id,value):
        """Change narration speed with pitch preservation when this FFmpeg supports it."""
        if value is None:return
        clip=self.project.clip(clip_id)
        if not clip or abs(clip.speed-float(value))<1e-6 and clip.preserve_pitch:return
        if clip.kind not in ('audio','video') or not self.project.can_edit_linked_av(clip_id):
            self.statusBar().showMessage('Desbloqueie todas as faixas AV vinculadas para alterar velocidade.')
            return
        supports_rubberband=supports_filter('rubberband')
        self.snapshot()
        changed_speed=self.project.set_speed(clip_id,float(value))
        changed_pitch=self.project.set_pitch_preservation(clip_id,True) if supports_rubberband else []
        if not changed_speed and not changed_pitch:
            self.history.pop();return
        self.refresh([clip_id])
        if supports_rubberband:
            self.statusBar().showMessage(
                f'Velocidade {float(value):.2f}× com pitch preservado; duração e legendas atualizadas.')
        else:
            self.statusBar().showMessage(
                'Velocidade aplicada. Este FFmpeg não oferece Rubber Band; o pitch pode mudar.')

    def add_keyframe(self):
        if len(self.selected_ids)!=1:return
        c=self.project.clip(self.selected_ids[0])
        if not c or not self.project.track_is_editable(c.track_id):return
        field=self.key_field_combo.currentData() if hasattr(self,'key_field_combo') else 'scale'
        if field not in ANIMATABLE:return
        at=self.timeline.view.cursor_time-c.timeline_start
        if not 0<=at<=c.duration:
            QMessageBox.information(self,'Keyframe','Coloque o cursor dentro do bloco selecionado.');return
        easing=self.ease_combo.currentData() if hasattr(self,'ease_combo') else 'linear'
        c1=self.bezier_c1.value() if hasattr(self,'bezier_c1') else .1
        c2=self.bezier_c2.value() if hasattr(self,'bezier_c2') else .9
        self.snapshot()
        put_keyframe(c,field,at,value_at(c,field,at),easing,c1,c2)
        self._selected_keyfield=field
        self.refresh([c.id])
        self.statusBar().showMessage(f'◆ Keyframe {field} em {at:.2f}s dentro do bloco.')

    def apply_keyframe_curve(self):
        if len(self.selected_ids)!=1:return
        clip=self.project.clip(self.selected_ids[0])
        if not clip or not self.project.track_is_editable(clip.track_id):return
        field=self.key_field_combo.currentData()
        local=self.timeline.view.cursor_time-clip.timeline_start
        points=clip.keyframes.get(field,[])
        target=min(points,key=lambda point:abs(float(point.get('t',0))-local),default=None)
        if target is None or abs(float(target.get('t',0))-local)>.035:
            self.statusBar().showMessage('Posicione o cursor sobre um keyframe para editar a curva.')
            return
        easing=self.ease_combo.currentData()
        c1=self.bezier_c1.value();c2=self.bezier_c2.value()
        if target.get('easing','linear')==easing and (easing!='bezier' or
                (abs(float(target.get('bezier_c1',.1))-c1)<1e-6 and
                 abs(float(target.get('bezier_c2',.9))-c2)<1e-6)):
            return
        self.snapshot()
        target['easing']=easing
        if easing=='bezier':
            target['bezier_c1']=c1;target['bezier_c2']=c2
        else:
            target.pop('bezier_c1',None);target.pop('bezier_c2',None)
        self.refresh([clip.id])
        self.statusBar().showMessage(f'Curva {easing} aplicada ao keyframe. Desfazer disponível.')

    def delete_keyframe(self):
        if len(self.selected_ids)!=1:return
        c=self.project.clip(self.selected_ids[0]);field=self.key_field_combo.currentData()
        if not c:return
        at=self.timeline.view.cursor_time-c.timeline_start
        self.snapshot()
        if delete_keyframe(c,field,at):self.refresh([c.id])
        else:self.history.pop();self.statusBar().showMessage('Nenhum keyframe próximo do cursor.')

    def move_volume_keyframe(self,clip_id,old_at,new_at,value):
        clip=self.project.clip(clip_id)
        if not clip or not self.project.track_is_editable(clip.track_id):return
        points=clip.keyframes.get('volume',[])
        target=next((point for point in points if abs(float(point.get('t',0))-old_at)<1e-4),None)
        if target is None:return
        new_at=max(0.,min(clip.duration,round(float(new_at),5)))
        if any(point is not target and abs(float(point.get('t',0))-new_at)<1e-4 for point in points):
            self.statusBar().showMessage('Já existe um keyframe de volume nesse instante.')
            self.refresh([clip_id]);return
        if abs(float(target.get('t',0))-new_at)<1e-5 and abs(float(target.get('value',0))-value)<1e-4:return
        self.snapshot()
        target['t']=new_at
        target['value']=max(0.,min(4.,float(value)))
        points.sort(key=lambda point:float(point.get('t',0)))
        self.refresh([clip_id])
        self.statusBar().showMessage(f'Automação de volume ajustada em {new_at:.2f}s · {target["value"]:.2f}×. Desfazer disponível.')

    def delete_volume_keyframe_at(self,clip_id,at):
        clip=self.project.clip(clip_id)
        if not clip or not self.project.track_is_editable(clip.track_id):return
        if not any(abs(float(point.get('t',0))-at)<1e-4
                   for point in clip.keyframes.get('volume',[])):return
        self.snapshot()
        delete_keyframe(clip,'volume',at,tolerance=1e-4)
        self.refresh([clip_id])
        self.statusBar().showMessage(f'Ponto de volume removido em {at:.2f}s. Desfazer disponível.')

    def set_audio_fade(self,clip_id,field,value):
        clip=self.project.clip(clip_id)
        if (field not in ('audio_fade_in','audio_fade_out') or not clip or
                not self.project.track_is_editable(clip.track_id)):return
        value=max(0.,min(clip.duration,float(value)))
        if abs(float(getattr(clip,field))-value)<1e-4:return
        self.snapshot()
        setattr(clip,field,value)
        self.refresh([clip_id])
        label='entrada' if field=='audio_fade_in' else 'saída'
        self.statusBar().showMessage(f'Fade de áudio de {label}: {value:.2f}s. Desfazer disponível.')

    def delete_keyframe_at(self,clip_id,field,at):
        clip=self.project.clip(clip_id)
        if (field not in ANIMATABLE or not clip or
                not self.project.track_is_editable(clip.track_id)):return
        points=clip.keyframes.get(field,[])
        if not any(abs(float(point.get('t',0))-at)<1e-4 for point in points):return
        self.snapshot()
        delete_keyframe(clip,field,at,tolerance=1e-4)
        self.refresh([clip_id])
        self.statusBar().showMessage(f'Keyframe {field} removido em {at:.2f}s. Desfazer disponível.')

    def move_keyframe_time(self,clip_id,field,old_at,new_at):
        clip=self.project.clip(clip_id)
        if (field not in ANIMATABLE or not clip or
                not self.project.track_is_editable(clip.track_id)):return
        points=clip.keyframes.get(field,[])
        target=next((point for point in points if abs(float(point.get('t',0))-old_at)<1e-4),None)
        if target is None:return
        new_at=max(0.,min(clip.duration,round(float(new_at),5)))
        if any(point is not target and abs(float(point.get('t',0))-new_at)<1e-4 for point in points):
            self.statusBar().showMessage(f'Já existe um keyframe {field} nesse instante.')
            self.refresh([clip_id]);return
        if abs(float(target.get('t',0))-new_at)<1e-5:return
        self.snapshot()
        target['t']=new_at
        points.sort(key=lambda point:float(point.get('t',0)))
        self.refresh([clip_id])
        self.statusBar().showMessage(f'Keyframe {field} movido para {new_at:.2f}s. Desfazer disponível.')

    def toggle_snapping(self,enabled):
        self.timeline.view.snapping=enabled
        self.statusBar().showMessage('Ímã ativado.' if enabled else 'Ímã desativado.')

    def zoom_timeline(self,factor):
        self.timeline.view.zoom(factor)

    def pan_timeline_page(self,direction):
        bar=self.timeline.view.horizontalScrollBar()
        page=max(80,bar.pageStep()-48)
        bar.setValue(bar.value()+int(direction)*page)

    def fit_timeline(self):
        self.timeline.view.zoom_to_fit()

    def timeline_context_action(self,action,target):
        if action=='marker':self.add_marker();return
        if isinstance(target,dict):
            clip_id=str(target.get('clip_id') or '')
            requested=tuple(str(cid) for cid in target.get('selected_ids',()))
        else:
            # Compatibility for actions triggered by older integrations/tests.
            clip_id=str(target or '')
            requested=(clip_id,) if clip_id else ()
        c=self.project.clip(clip_id)
        if not c:return
        multi_actions={'copy','group','ungroup','ripple','slip','transition','close_gaps','chroma_link'}
        selected=[cid for cid in requested if self.project.clip(cid)]
        self.selected_ids=(selected if action in multi_actions and clip_id in selected
                            else [clip_id])
        if action=='ripple':
            groups={clip.group_id for clip in (self.project.clip(cid) for cid in self.selected_ids)
                    if clip and clip.group_id}
            self.selected_ids=list(dict.fromkeys(self.selected_ids+[member.id
                for member in self.project.clips if member.group_id in groups]))
        if action=='ripple':self.ripple_delete_selected()
        elif action=='slip':self.slip_selected()
        elif action=='copy':self.copy_selected_clips()
        elif action=='paste':self.paste_clips()
        elif action=='group':self.group_selected()
        elif action=='ungroup':self.ungroup_selected()
        elif action=='chroma_link':self.link_selected_chroma_fill()
        elif action=='close_gaps':self.close_selected_gaps()
        elif action=='separate_audio':self.separate_audio()
        elif action.startswith('speed'):
            self.set_speed(clip_id,float(action[5:]))
        elif action=='fade':
            if not self.project.track_is_editable(c.track_id):return
            self.snapshot()
            c.fade_in=min(.4,c.duration/2);c.fade_out=min(.4,c.duration/2)
            if c.kind in ('video','audio'):
                c.audio_fade_in=c.fade_in;c.audio_fade_out=c.fade_out
            self.refresh([clip_id])
        elif action=='transition':self.make_transition()
        elif action=='roll':self.roll_edit_selected(clip_id)

    def move_in_preview(self,dx,dy):
        if len(self.selected_ids)!=1:return
        c=self.project.clip(self.selected_ids[0])
        if not c or c.kind not in ('video','image','text') or not self.project.track_is_editable(c.track_id):return
        self.snapshot()
        t=self.timeline.view.cursor_time-c.timeline_start
        if self._auto_key and c.keyframes.get('pos_x') and 0<=t<=c.duration:
            put_keyframe(c,'pos_x',t,value_at(c,'pos_x',t)+dx)
            put_keyframe(c,'pos_y',t,value_at(c,'pos_y',t)+dy)
        else:c.pos_x+=dx;c.pos_y+=dy
        self.refresh([c.id])

    def zoom_in_preview(self,factor,dx=0,dy=0):
        if len(self.selected_ids)!=1:return
        c=self.project.clip(self.selected_ids[0])
        if not c or c.kind not in ('video','image','text') or not self.project.track_is_editable(c.track_id):return
        self.snapshot()
        t=self.timeline.view.cursor_time-c.timeline_start
        for field,amount in [('scale',factor), *([('pos_x',dx),('pos_y',dy)] if dx or dy else [])]:
            def transformed(value):
                return max(.05,min(3.,value*amount)) if field=='scale' else value+amount
            points=c.keyframes.get(field)
            if self._auto_key and points and 0<=t<=c.duration:
                put_keyframe(c,field,t,transformed(value_at(c,field,t)))
            else:
                setattr(c,field,transformed(getattr(c,field)))
                if points:
                    for point in points:
                        point['value']=transformed(point['value'])
        self.refresh([c.id])

    def nudge_playhead(self,seconds):
        self.seek_to(self.timeline.view.cursor_time+seconds)

    def step_frame(self,direction):
        fps=max(1,int(self.project.fps))
        current=int(round(self.timeline.view.cursor_time*fps))
        final_frame=max(0,int(round(self.project.duration*fps)))
        target=max(0,min(final_frame,current+(1 if direction>0 else -1)))
        self.seek_to(target/fps)

    def pause_playback(self):
        if self.live.active and not self.live.paused:self.live.pause()

    def play_forward(self):
        if not self.live.active or self.live.paused:self.toggle_play()

    def delete_clips(self):
        if self.selected_ids:
            self.snapshot();self.project.drop_ids(set(self.selected_ids))
            self.stop_playback()
            self.refresh([])

    def stop_playback(self, wait_for_cleanup=False):
        # Invalida preparo async, além de encerrar os 2 pipes de FFmpeg.
        self._review_preview_end=None
        self._preview_token += 1
        self._render_seq += 1
        self._playback_snapshot = None
        self._preview_next_pending = False
        preparation=getattr(self,'_play_prepare_task',None)
        if preparation is not None:
            preparation.control.cancel()
            self._play_prepare_task=None
        if hasattr(self,'preview_image'):
            self.preview_image.caption_background=None
        if hasattr(self,'live'):
            self.live.stop(wait_for_cleanup=wait_for_cleanup)
        if hasattr(self,'player'):
            self.player.stop()
        if hasattr(self,'play_button'):
            self.transport.set_playing(False)

    def seek_to(self,t,*,allow_beyond=False):
        self.stop_playback()
        self._frame_debounce.stop()
        t=max(0.,float(t))
        if not allow_beyond:
            t=min(t,self.project.duration)
        self.timeline.set_cursor(t)
        self._load_keyframe_curve_at_cursor()
        self.transport.set_time(t,self.project.duration,self.project.fps)
        self.actions_panel.playhead=t
        if len(self.selected_ids)==1:
            clip=self.project.clip(self.selected_ids[0])
            if clip:self.preview_image.set_selection(clip,self.project.width,self.project.height,t-clip.timeline_start)
        if self.project.clips and t<=self.project.duration:
            self._frame_debounce.start()

    def _render_static_on_seek(self):
        # Evita iniciar um render por cada pixel do arraste do cursor.
        if self._closing or not self.project.clips or self.live.active:
            return
        self.render_current_frame()

    def _prepare_caption_background(self):
        clip=self.preview_image.selection
        if clip is None or clip.kind!='text':
            return
        if self.live.active:
            self.stop_playback()
        self._frame_debounce.stop()
        revision=self._render_seq
        at=self.timeline.view.cursor_time
        key=(revision,clip.id,at)
        if getattr(self,'_caption_background_pending',None)==key:
            return
        self._caption_background_pending=key
        project=copy.deepcopy(self.project)
        # Keep the timeline extent even when the selected caption is its last clip.
        hidden=project.clip(clip.id)
        hidden.text=''
        hidden.opacity=0.
        hidden.keyframes.pop('opacity',None)
        def render(progress,control=None):
            from PySide6.QtGui import QImage
            with tempfile.TemporaryDirectory(prefix='bfs_caption_drag_') as folder:
                output=Path(folder)/'background.png'
                render_frame(project,at,str(output),control=control)
                return QImage(str(output))
        def ready(image):
            if (self._render_seq==revision and self.preview_image.selection is clip and
                    self.timeline.view.cursor_time==at and not self.live.active and not image.isNull()):
                self.preview_image.caption_background=QPixmap.fromImage(image)
                self.preview_image.update()
        task=self._ui_task(render,ready,label='Prévia da legenda')
        def finished():
            if self._caption_background_pending==key:
                self._caption_background_pending=None
        task.signals.finished.connect(finished)

    def toggle_play(self):
        if self.live.active:
            if self.live.paused:
                self.live.resume()
            else:
                self.live.pause()
            return
        if not self.project.clips:
            QMessageBox.information(self,'Preview','Adicione algum bloco à timeline.');return
        position=self.timeline.view.cursor_time
        if position >= self.project.duration-.01:
            position=0.0
            self.timeline.set_cursor(0.)
        self.stop_playback()
        self._frame_debounce.stop()
        static_task=getattr(self,'_static_preview_task',None)
        if static_task is not None:
            static_task.control.cancel()
        token=self._preview_token
        snapshot=copy.deepcopy(self.project)
        (width,fps)=self.preview_quality.currentData()
        self._playback_snapshot = snapshot
        self._playback_settings = (width,fps)
        self._preview_next_pending = False
        self.preview_stack.setCurrentWidget(self.preview_image)
        self.transport.set_preparing()
        voice_control_clip_id=(self.selected_ids[0] if len(self.selected_ids)==1 else None)
        def prepare(progress,control=None,stage=None):
            if stage:stage('Preparando composição da prévia')
            if control:control.checkpoint()
            tmp=tempfile.TemporaryDirectory(prefix='bfs_preview_')
            try:
                cmd=prepare_commands(snapshot,position,tmp.name,preview_width=width,fps=fps,window=8.,
                                     voice_control_clip_id=voice_control_clip_id)
                if control:control.checkpoint()
                return (token,cmd,tmp)
            except Exception:
                tmp.cleanup()
                raise
        def ready(result):
            serial,commands,tmp=result
            if serial!=self._preview_token:
                tmp.cleanup()
                return
            try:
                self.live.start(commands,tmp,project_end=snapshot.duration)
            except Exception as exc:
                tmp.cleanup()
                self._live_error(str(exc))
        task=self._ui_task(prepare,ready,label='Preparar prévia',priority=1)
        self._play_prepare_task=task
        def clear_preparation():
            if self._play_prepare_task is task:
                self._play_prepare_task=None
        task.signals.finished.connect(clear_preparation)

    def _prepare_next_preview_window(self, position: float):
        """Pré-carrega o próximo trecho sem ocupar a fila das IAs.

        A reprodução e os controles continuam independentes do Batata Quente.
        """
        snapshot=self._playback_snapshot
        if snapshot is None or self._preview_next_pending or position>=snapshot.duration-.02:
            return
        self._preview_next_pending=True
        token=self._preview_token
        width,fps=self._playback_settings
        voice_control_clip_id=(self.selected_ids[0] if len(self.selected_ids)==1 else None)
        def prepare(progress,control=None,stage=None):
            tmp=tempfile.TemporaryDirectory(prefix='bfs_next_')
            try:
                cmd=prepare_commands(snapshot,position,tmp.name,preview_width=width,fps=fps,
                                     voice_control_clip_id=voice_control_clip_id)
                return (cmd,tmp)
            except Exception:
                tmp.cleanup()
                raise
        def ready(result):
            commands,tmp=result
            if token!=self._preview_token or not self.live.active:
                tmp.cleanup()
                return
            self._preview_next_pending=False
            self.live.prefetch(commands,tmp)
        task=Task(prepare)
        self.workers.add(task)
        task.signals.success.connect(ready)
        def failure(message):
            if token==self._preview_token:
                self._preview_next_pending=False
                self._live_error('Falha na próxima janela: '+message)
        task.signals.error.connect(failure)
        task.signals.cancelled.connect(lambda: failure('Preparação cancelada'))
        task.signals.finished.connect(lambda:self.workers.discard(task))
        QThreadPool.globalInstance().start(task)

    def _live_frame(self,image):
        self.preview_image.set_image(image)
        self.preview_stack.setCurrentWidget(self.preview_image)

    def _live_position(self,at):
        review_end=self._review_preview_end
        if review_end is not None and at>=review_end:
            self._review_preview_end=None
            self.stop_playback()
            self.seek_to(review_end)
            self.statusBar().showMessage('Fim da prévia da sugestão. Use “Próxima” para continuar a revisão.')
            return
        self.timeline.set_cursor(at)
        self.transport.set_time(at,self.project.duration,self.project.fps)
        if len(self.selected_ids)==1:
            clip=self.project.clip(self.selected_ids[0])
            if clip:self.preview_image.set_selection(clip,self.project.width,self.project.height,at-clip.timeline_start)

    def _live_state(self,playing):
        self.transport.set_playing(playing)

    def _live_error(self,message):
        from berofel.services import fx_gpu
        if fx_gpu.recoverable(message):
            fx_gpu.prefer(False)
            self.library.fx.vulkan.setChecked(False)
            self.stop_playback()
            self.statusBar().showMessage('Vulkan indisponível. A prévia será retomada com CPU.',6500)
            QTimer.singleShot(0,self.toggle_play)
            return
        self.stop_playback()
        self.statusBar().showMessage('Falha no preview multitrilha: '+message[:150])
        QMessageBox.warning(self,'Prévia multitrilha',
            message+'\n\nVocê ainda pode usar Quadro final, exportação '
            'e a opção Prévia MP4 (reserva), no menu Ferramentas.')

    def _live_voice_control_error(self,clip_id):
        if not self.live.active:return
        position=self.timeline.view.cursor_time
        self.stop_playback()
        self.timeline.set_cursor(position)
        self.transport.set_time(position,self.project.duration,self.project.fps)
        self.statusBar().showMessage(
            'O ajuste EQ ao vivo falhou; a prévia será recomposta com os novos parâmetros.')
        QTimer.singleShot(0,self.toggle_play)

    def preview_mp4_fallback(self):
        """Reserva para máquinas em que os dispositivos de áudio/decoders falharem.

        Renderiza a timeline composta em MP4 temporário e a reproduz no Qt.
        Pode demorar em projetos longos; não é o modo de prévia principal.
        """
        if not self.project.clips:
            return
        self.stop_playback()
        snap=copy.deepcopy(self.project)
        token=self._preview_token
        output=str(Path(tempfile.gettempdir()) / f'bfs_reserva_{id(self)}_{token}.mp4')
        self._preview_files.append(output)
        def fn(progress,control=None,stage=None):
            export_project(snap,output,on_progress=progress,control=control,stage=stage)
            return output
        def ready(path):
            if token!=self._preview_token: return
            self.player.setSource(QUrl.fromLocalFile(path))
            self.preview_stack.setCurrentWidget(self.video)
            self.player.play()
            self.statusBar().showMessage('Reproduzindo MP4 composto (reserva).')
        self._task(fn,ready,label='Prévia MP4 · renderização')

    def _ui_task(self,fn,on_success,*args,label='Prévia interativa',priority=0):
        """Ações de usuário/visualização não disputam a vaga das IAs.

        Só os modelos do Batata Quente e exportações pesadas são serializados;
        play, busca de quadros e edição não são bloqueados por transcrição.
        """
        task=Task(fn,*args)
        self.workers.add(task)
        task.signals.success.connect(on_success)
        def failure(message):
            if self._closing:return
            self.transport.set_playing(False)
            QMessageBox.warning(self,label,message)
        task.signals.error.connect(failure)
        task.signals.cancelled.connect(lambda:self.transport.set_playing(False))
        task.signals.finished.connect(lambda:self.workers.discard(task))
        QThreadPool.globalInstance().start(task,priority)
        return task

    def _task(self,fn,on_success,*args,label='Processamento',finish_before_success=False):
        # Todas as tarefas demoradas compartilham UMA vaga. Não inicia uma
        # segunda IA/exportação antes de finalizar a atual (Batata Quente).
        if self.active_task is not None:
            QMessageBox.information(self,'Batata Quente',
                'Já existe um processo em execução. Pause, cancele ou aguarde sua conclusão.')
            return None
        task=Task(fn,*args)
        self.active_task=task
        self.workers.add(task)
        # A fila restringe apenas trabalhos pesados; a timeline e os controles
        # visuais continuam utilizáveis e suas miniaturas seguem sob demanda.
        self.process_panel.begin(label,task.control)
        task.signals.progress.connect(self.process_panel.set_progress)
        task.signals.stage.connect(self.process_panel.set_stage)

        def success(result):
            if self.active_task is task:
                self.active_task=None
            # Some result callbacks open a modal review dialog. The measured
            # analysis ends when the worker returns, not when the user closes it.
            if finish_before_success:
                self.process_panel.finish('concluido')
            try:
                on_success(result)
            except Exception as exc:
                error(f'{type(exc).__name__}: {exc}')
                return
            if not finish_before_success:
                self.process_panel.finish('concluido')

        def error(message):
            if self.active_task is task:
                self.active_task=None
            if self._closing:return
            self.process_panel.finish('erro',message)
            self.transport.set_playing(False)
            dialog=make_processing_error_dialog(self,message)
            self._open_error_dialogs.add(dialog)
            dialog.finished.connect(lambda _result, item=dialog:
                                    self._open_error_dialogs.discard(item))
            dialog.show()
            dialog.raise_()

        def cancelled():
            if self.active_task is task:
                self.active_task=None
            self.process_panel.finish('cancelado')
            self.transport.set_playing(False)
            self.statusBar().showMessage('Processamento cancelado. Cache já concluído preservado.')

        def finished():
            self.timeline.view.visual_cache.paused=False
            self.workers.discard(task)
            if self.active_task is task:
                # Segurança contra exceção inesperada antes dos sinais de status.
                self.active_task=None
                self.process_panel.finish('erro','Tarefa encerrada sem resultado.')

        task.signals.success.connect(success)
        task.signals.error.connect(error)
        task.signals.cancelled.connect(cancelled)
        task.signals.finished.connect(finished)
        QThreadPool.globalInstance().start(task)
        return task

    def render_current_frame(self, *, checkerboard=False):
        if not self.project.clips:
            QMessageBox.information(self,'Quadro final','Adicione elementos na timeline primeiro.');return
        self.stop_playback();self.preview_stack.setCurrentWidget(self.preview_image)
        self._render_seq+=1
        seq=self._render_seq
        project=copy.deepcopy(self.project)
        at=self.timeline.view.cursor_time
        output=str(Path(tempfile.gettempdir())/f'bfs_frame_{seq}_{id(self)}.png')
        self._preview_files.append(output)
        def fn(progress,control=None,stage=None):
            if stage:stage('FFmpeg · renderizando quadro da timeline')
            if progress:progress(0,1)
            render_frame(project,at,output,control=control,checkerboard=checkerboard)
            if progress:progress(1,1)
            return seq,output
        def ready(result):
            token,path=result
            if token==self._render_seq and not self.live.active:
                self.preview_image.load(path)
                self.preview_stack.setCurrentWidget(self.preview_image)
                self.statusBar().showMessage(
                    'O quadriculado indica transparência sem camada atrás.'
                    if checkerboard else 'Quadro composto com a ordem real de todas as camadas.')
        task=self._ui_task(fn,ready,label='Quadro final · FFmpeg')
        self._static_preview_task=task
        def clear_static_task():
            if self._static_preview_task is task:
                self._static_preview_task=None
        task.signals.finished.connect(clear_static_task)

    def open_clipper(self):
        """Open a non-modal ranking tool that reuses only saved transcripts."""
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Clipador Inteligente',
                'A Batata Quente já está ocupada. A análise do Clipador pode começar quando a tarefa atual terminar.')
            return
        try:
            selected,targets=self.actions_panel.selection()
        except ValueError as exc:
            QMessageBox.information(self,'Clipador Inteligente',str(exc))
            self.open_actions()
            return
        if not selected:
            QMessageBox.information(self,'Clipador Inteligente',
                'Selecione blocos de áudio/vídeo ou escolha um alcance na aba Ações IA.')
            self.open_actions()
            return
        # Transcript is optional: the Clip Engine can still rank measured
        # audio/thumbnail events without claiming semantic understanding.
        # Keep every selected media clip in scope and let the service use saved
        # Parakeet words where available; never launch ASR from this tool.
        usable=[clip for clip in selected if clip.kind in ('audio','video')]
        if not usable:
            QMessageBox.information(self,'Mídia incompatível',
                'Selecione ao menos um bloco de áudio ou vídeo. O Clipador não inicia uma transcrição.')
            return
        missing_clips=[clip for clip in usable
                       if not words_in_clip(self.project,clip)]
        missing=[clip.title or clip.id[:8] for clip in missing_clips]
        source_paths={str(Path(clip.source).resolve()) for clip in usable}
        words=[dict(word) for word in self.project.transcripts
            if str(Path(word.get('source','')).resolve()) in source_paths]
        originals=copy.deepcopy({target.original_id:self.project.clip(target.original_id)
                                 for target in targets})
        dialog=ClipperDialog(self)
        dialog.set_thumbnail_provider(self.timeline.view.visual_cache)
        dialog._clipper_context={'clips':copy.deepcopy(usable),'targets':copy.deepcopy(targets),
            'originals':originals,'words':words,'missing':missing,
            'missing_clip_ids':[clip.id for clip in missing_clips]}
        dialog.analyze_requested.connect(
            lambda options,dlg=dialog:self._run_clipper(dlg,options))
        dialog.transcribe_requested.connect(
            lambda dlg=dialog:self._transcribe_clipper_missing(dlg))
        dialog.cancel_requested.connect(lambda dlg=dialog:self._cancel_clipper(dlg))
        dialog.preview_requested.connect(self.preview_clipper_candidate)
        dialog.insert_requested.connect(
            lambda candidates,dlg=dialog:self.insert_clipper_candidates(dlg,candidates))
        dialog.markers_requested.connect(
            lambda events,dlg=dialog:self.mark_clipper_events(dlg,events))
        self._clipper_dialog=dialog
        dialog.show()
        dialog.raise_()
        if missing:
            dialog.set_missing_transcripts(missing)
            dialog.status.setText('Sem transcrição em parte do alcance. Você pode analisar pelos sinais '
                'disponíveis agora ou solicitar a transcrição Parakeet somente desses blocos.')

    def _transcribe_clipper_missing(self,dialog):
        """Run the editor's cached Parakeet pipeline only for clips with no saved words."""
        context=getattr(dialog,'_clipper_context',None)
        if not context:return
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(dialog,'Clipador Inteligente',
                'Aguarde a tarefa em andamento antes de transcrever os blocos faltantes.')
            return
        missing_ids=set(context.get('missing_clip_ids',()))
        clips=[clip for clip in context['clips'] if clip.id in missing_ids]
        if not clips:
            dialog.set_missing_transcripts([])
            dialog.status.setText('Todos os blocos deste alcance já possuem transcrição salva.')
            return
        if not scope_is_still_valid(self.project,context['originals'],context['targets']):
            QMessageBox.warning(dialog,'Alcance alterado',
                'O projeto mudou desde que este Clipador foi aberto. Feche e abra a ferramenta novamente.')
            return
        options=self._ai_options()
        captured=copy.deepcopy({target.original_id:self.project.clip(target.original_id)
                                for target in context['targets']})
        dialog.set_busy(True)
        dialog.status.setText(
            f'Parakeet TDT v3 ONNX INT8/CPU: transcrevendo {len(clips)} bloco(s) sem texto salvo. '
            'O resultado será guardado no projeto e no cache existente.')

        def worker(progress,control=None,stage=None):
            return run_analysis(clips,options=options,progress=progress,
                control=control,stage=stage,mode='transcribe',known_words={})

        def ready(data):
            self._clipper_task=None
            if self._closing or not dialog:return
            if not scope_is_still_valid(self.project,captured,context['targets']):
                dialog.set_busy(False)
                QMessageBox.warning(dialog,'Alcance alterado',
                    'A mídia mudou durante a transcrição. O resultado permanece no cache; reabra o Clipador para atualizar os tempos.')
                return
            reports=data.get('reports',[])
            if reports:
                self.snapshot()
                merge_reports(self.project,reports)
                record_coverage(self.project,reports,
                    transcript_model_identity(options),options.language)
                self.refresh([clip.id for clip in clips])
                self._autosave()
            source_paths={str(Path(clip.source).resolve()) for clip in context['clips']}
            context['words']=[dict(word) for word in self.project.transcripts
                if str(Path(word.get('source','')).resolve()) in source_paths]
            remaining=[clip for clip in context['clips'] if not words_in_clip(self.project,clip)]
            context['missing_clip_ids']=[clip.id for clip in remaining]
            context['missing']=[clip.title or clip.id[:8] for clip in remaining]
            dialog.set_missing_transcripts(context['missing'])
            dialog.set_busy(False)
            dialog.status.setText(
                f'Transcrição Parakeet concluída: {len(reports)} bloco(s) processado(s), '
                f'{len(context["missing"])} ainda sem palavras. Clique em “Analisar com configurações” '
                'para atualizar os candidatos; transcrição e timestamps serão reutilizados.')

        task=self._task(worker,ready,label='Clipador · Parakeet TDT v3 ONNX INT8/CPU')
        if task is None:
            dialog.set_busy(False)
            return
        self._clipper_task=task
        task.signals.cancelled.connect(lambda dlg=dialog:dlg.set_busy(False))
        task.signals.error.connect(lambda _message,dlg=dialog:dlg.set_busy(False))
        task.signals.finished.connect(
            lambda current=task:setattr(self,'_clipper_task',None)
            if self._clipper_task is current else None)

    def _run_clipper(self,dialog,options):
        context=getattr(dialog,'_clipper_context',None)
        if not context:return
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(dialog,'Clipador Inteligente',
                'Aguarde a tarefa da Batata Quente terminar antes de iniciar a análise.')
            return
        if not scope_is_still_valid(self.project,context['originals'],context['targets']):
            QMessageBox.warning(dialog,'Alcance alterado',
                'O projeto mudou desde que este Clipador foi aberto. Feche e abra a ferramenta novamente.')
            return
        selected=context['clips'];words=context['words']
        dialog.set_busy(True)
        def worker(progress,control=None,stage=None):
            return analyze_clip_candidates(selected,words,options,control=control,
                                           progress=progress,stage=stage,
                                           waveform_provider=self.timeline.view.visual_cache,
                                           visual_provider=self.timeline.view.visual_cache)
        def ready(result):
            self._clipper_task=None
            if self._closing or not dialog:return
            if not scope_is_still_valid(self.project,context['originals'],context['targets']):
                dialog.set_busy(False)
                QMessageBox.warning(dialog,'Alcance alterado',
                    'Você editou o material durante a análise. Nada foi inserido; reabra o Clipador para atualizar os tempos.')
                return
            dialog.set_results(result)
            self._fx_clipper_candidates=tuple(
                {**{key:item[key] for key in ('clip_id','source','source_start','source_end','score')},
                 'semantic':item.get('text_rank_score')}
                for item in result.get('candidates',())
                if all(key in item for key in ('clip_id','source','source_start','source_end','score'))
            )
            if context['missing']:
                dialog.status.setText(dialog.status.text()+' Blocos sem transcrição foram avaliados '
                    'somente pelos sinais disponíveis, sem nova transcrição.')
        task=self._task(worker,ready,label='Clipador Inteligente · sinais locais')
        if task is None:
            dialog.set_busy(False)
            return
        self._clipper_task=task
        task.signals.cancelled.connect(lambda dlg=dialog:dlg.set_busy(False))
        task.signals.error.connect(lambda _message,dlg=dialog:dlg.set_busy(False))
        task.signals.finished.connect(
            lambda current=task:setattr(self,'_clipper_task',None)
            if self._clipper_task is current else None)

    def _cancel_clipper(self,dialog):
        task=self._clipper_task
        if task is not None and self.active_task is task:
            task.control.cancel()
            dialog.status.setText('Cancelando a decodificação. Os itens concluídos no cache serão preservados.')

    def preview_clipper_candidate(self,candidate):
        clip=self.project.clip(str(candidate.get('clip_id','')))
        if clip is None:
            QMessageBox.information(self,'Prévia do candidato',
                'O clipe de origem foi removido. Reabra o Clipador para atualizar os candidatos.')
            return
        start=float(candidate['source_start'])-clip.start
        end=float(candidate['source_end'])-clip.start
        if start<-.005 or end>clip.end-clip.start+.005:
            QMessageBox.information(self,'Prévia do candidato',
                'O intervalo mudou desde a análise. Reabra o Clipador para recalcular.')
            return
        self._preview_review_finding(clip.id,max(0.,start),max(0.,end))

    def insert_clipper_candidates(self,dialog,candidates):
        additions=[];next_positions={};skipped=[]
        for candidate in sorted(candidates,key=lambda item:(item.get('clip_id',''),
                                                             item.get('source_start',0.))):
            source_clip=self.project.clip(str(candidate.get('clip_id','')))
            if source_clip is None:
                skipped.append(candidate.get('title','clipe ausente'));continue
            start=float(candidate['source_start']);end=float(candidate['source_end'])
            track=self.project.track(source_clip.track_id)
            if (not track or track.locked or start<source_clip.start-.005 or
                    end>source_clip.end+.005 or end-start<.05 or
                    not Path(source_clip.source).is_file()):
                skipped.append(source_clip.title or source_clip.id[:8]);continue
            timeline_start=next_positions.get(source_clip.track_id)
            if timeline_start is None:
                timeline_start=max((clip.timeline_end for clip in self.project.clips
                    if clip.track_id==source_clip.track_id),default=0.)
            title=(source_clip.title or Path(source_clip.source).stem)[:90]
            clone=dataclass_replace(source_clip,id=new_id(),start=start,end=end,
                timeline_start=timeline_start,title=f'Clipador · {title}',keyframes={},
                fade_in=0.,fade_out=0.,audio_fade_in=0.,audio_fade_out=0.,
                group_id='',generated_by='clipper',caption_anchor_clip_id='',
                caption_source_start=None,caption_source_end=None,caption_words=[],
                caption_generated_text='')
            additions.append(clone)
            next_positions[source_clip.track_id]=timeline_start+clone.duration
        if not additions:
            QMessageBox.information(dialog,'Clipador Inteligente',
                'Nenhum candidato pôde ser inserido. Confira se a origem ainda existe e a faixa está desbloqueada.')
            if skipped:dialog.status.setText('Ignorados: '+', '.join(skipped[:5]))
            return
        self.snapshot()
        for clip in additions:self.project.add_clip(clip)
        ids=[clip.id for clip in additions]
        self.refresh(ids)
        self.statusBar().showMessage(
            f'{len(additions)} candidato(s) adicionados ao fim da(s) faixa(s). Ctrl+Z desfaz a inserção.')
        if skipped:
            dialog.status.setText(f'{len(additions)} inserido(s); {len(skipped)} ignorado(s) por faixa bloqueada, '
                                  'origem ausente ou intervalo alterado.')

    def mark_clipper_events(self,dialog,events):
        marks=[];seen=set()
        for event in events:
            clip=self.project.clip(str(event.get('clip_id','')))
            if clip is None:continue
            source_time=float(event.get('start_ms',0))/1000.
            if source_time<clip.start or source_time>clip.end:continue
            at=clip.timeline_start+(source_time-clip.start)/clip.speed
            if event.get('kind')=='cached_thumbnail_change':
                label='Clipador · mudança visual em miniatura'
            else:
                label=f"Clipador · energia +{float(event.get('rise_db',0)):.1f} dB"
            key=(round(at,2),label)
            if key in seen:continue
            seen.add(key)
            if any(round(float(marker.get('time',-1)),2)==key[0] and
                   marker.get('label')==label for marker in self.project.markers):continue
            marks.append((at,label))
        if not marks:
            QMessageBox.information(dialog,'Eventos acústicos',
                'Não há eventos acústicos novos para marcar neste alcance.')
            return
        self.snapshot()
        for at,label in marks:self.project.add_marker(at,label)
        self.refresh(self.selected_ids)
        self.statusBar().showMessage(
            f'{len(marks)} evento(s) acústico(s) marcado(s) na timeline. Ctrl+Z desfaz os marcadores.')

    def _ai_options(self, **values):
        return AIOptions(**values)

    def _open_duration_preview(self):
        if not self.project.clips:
            QMessageBox.information(self,'Duração-alvo','Adicione áudio ou vídeo à timeline.')
            return
        dialog=QDialog(self)
        dialog.setWindowTitle('Duração-alvo')
        layout=QVBoxLayout(dialog)
        layout.addWidget(QLabel('Duração desejada'))
        seconds=QDoubleSpinBox()
        seconds.setDecimals(2)
        seconds.setRange(.1,86400.)
        seconds.setSuffix(' s')
        seconds.setValue(max(.1,self.project.duration*.75))
        layout.addWidget(seconds)
        use_lsa=QCheckBox('Usar LSA na relevância das falas')
        use_lsa.setChecked(True)
        use_lsa.setToolTip('Desmarque para comparar a estimativa apenas com a evidência lexical e contextual.')
        layout.addWidget(use_lsa)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            actions={'context',*self.actions_panel.checked_actions()}
            self.execute_automatic_cleanup(actions,target_seconds=seconds.value(),
                                           include_pauses='silence' in actions,
                                           lsa_rank=6 if use_lsa.isChecked() else 0)

    def director_phrase_from_file(self,dialog,phrase_field,path=None):
        from berofel.services.voice_reference_transcription import transcribe_voice_reference
        if path is None:
            path,_=QFileDialog.getOpenFileName(dialog,'Áudio de exemplo',filter=MEDIA_FILTER)
        if path:
            return self._task(transcribe_voice_reference,
                       lambda result:phrase_field.setText(result.get('text',''))
                       if dialog.isVisible() else None,path,label='Diretor · Parakeet')

    def _director_source(self):
        clips=[self.project.clip(key) for key in self.selected_ids]
        clips=[clip for clip in clips if clip and clip.kind in ('audio','video')]
        if len(clips)!=1:
            self.director_panel.info.setText('Selecione um bloco de áudio ou vídeo.')
            return None
        return clips[0]

    def review_director_manual(self,preset_id,record):
        from dataclasses import replace
        from berofel.services.bce.voice_director import Anchor,propose_manual
        from berofel.services.director_timeline import clip_scope,preset_from_record
        clip=self._director_source()
        if clip is None:return
        try:
            scope=clip_scope(clip)
            preset=preset_from_record(preset_id,record,clip.track_id,tracks=self.project.tracks)
            proposal=propose_manual(preset,Anchor(clip.id,clip.track_id,scope,
                                    clip.director_source_id or clip.id),scope,
                                    project_edit_fingerprint(self.project),new_id())
            at=self.timeline.view.cursor_time
            if not clip.timeline_start<=at<clip.timeline_end:
                at=clip.timeline_start
            self._review_manual_director(preset,replace(proposal,scope=scope),clip,at)
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,'Diretor por Voz',str(exc))

    def _drop_director_preset(self,preset_id,track_id,at):
        from dataclasses import replace
        from berofel.services.bce.visual_events import Span
        from berofel.services.bce.voice_director import Anchor,propose_manual
        from berofel.services.director_timeline import TIMELINE_ANCHOR,clip_scope,preset_from_record
        record=self.director_panel.records.get(preset_id)
        if not record:return
        try:
            preset=preset_from_record(preset_id,record,track_id,tracks=self.project.tracks)
            length=max((action.clip_template['offset']+
                        (action.clip_template['end']-action.clip_template['start'])/
                        action.clip_template['speed'] for action in preset.actions
                        if action.clip_template),default=3.)
            hits=[clip for clip in self.project.clips if clip.track_id==track_id
                  and clip.kind in ('video','audio') and clip.timeline_start<=at<clip.timeline_end]
            if len(hits)>1:
                raise ValueError('Há mais de um bloco de origem nesse ponto.')
            if hits:
                clip=hits[0]
                scope=clip_scope(clip)
                begin=round((clip.start+(at-clip.timeline_start)*clip.speed)*1000)
                interval=Span(begin,min(scope.end_ms,begin+round(length*clip.speed*1000)))
                anchor=Anchor(clip.id,track_id,scope,clip.director_source_id or clip.id)
            else:
                begin=round(at*1000)
                interval=Span(begin,begin+round(length*1000))
                scope=Span(0, max(interval.end_ms,round(self.project.duration*1000)))
                anchor=Anchor(TIMELINE_ANCHOR,track_id,scope)
            proposal=propose_manual(preset,anchor,interval,project_edit_fingerprint(self.project),new_id())
            self._review_manual_director(preset,replace(proposal,scope=scope),hits[0] if hits else None,at)
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,'Diretor por Voz',str(exc))

    def _review_manual_director(self,preset,proposal,clip,at):
        from berofel.services.director_timeline import attach_junction_choices,manual_scene_proposal
        present=lambda item:self._review_director_proposals((item,))
        if preset.anchor=='juncao':
            present(attach_junction_choices(self.project,proposal,position=at))
        elif preset.anchor=='cena_atual' and clip is not None:
            clip=copy.deepcopy(clip)
            source_at=clip.start+(at-clip.timeline_start)*clip.speed
            def worker(progress,control=None):
                return manual_scene_proposal(clip,preset,proposal,source_at,
                                             control.checkpoint if control else lambda:None)
            self._task(worker,present,label='Diretor · localizar cena atual',finish_before_success=True)
        else:
            present(proposal)

    def detect_director_commands(self,records):
        from berofel.services.ai_pipeline import run_analysis
        from berofel.services.director_timeline import (
            attach_junction_choices,preset_from_record,previous_director_context,voice_proposals)
        clip=self._director_source()
        if clip is None:return
        clip=copy.deepcopy(clip)
        revision=project_edit_fingerprint(self.project)
        opts=self._ai_options(enable_qwen=False)
        presets=[]
        unavailable=[]
        for key,record in records.items():
            try:
                presets.append(preset_from_record(key,record,clip.track_id,tracks=self.project.tracks))
            except ValueError as exc:
                unavailable.append(f"{record.get('name',key)} · {exc}")
        if unavailable:
            QMessageBox.information(self,'Presets indisponíveis nesta sequência','\n'.join(unavailable))
        if not presets:
            return
        model=transcript_model_identity(opts)
        known=has_coverage(self.project,clip,model,opts.language)
        cached=words_in_clip(self.project,clip) if known else None
        lookback=max((preset.lookback_ms for preset in presets
                      if preset.anchor in ('anterior','cena_atual')),default=0)
        scope,previous_words=previous_director_context(clip,self.project.clips,
            lambda previous:words_in_clip(self.project,previous)
            if has_coverage(self.project,previous,model,opts.language) else (),lookback)
        def worker(progress,control=None,stage=None):
            check=control.checkpoint if control else lambda:None
            words=cached
            speech=()
            if words is None:
                reports=run_analysis([clip],options=opts,mode='transcribe',
                        progress=progress,control=control,stage=stage)['reports']
                report=next((item for item in reports if item['clip_id']==clip.id),{})
                words=report.get('words',[])
                speech=report.get('speech',())
            elif any(preset.end_on_dialogue for preset in presets):
                reports=run_analysis([clip],options=opts,mode='silence',
                        progress=progress,control=control,stage=stage)['reports']
                speech=next((item.get('speech',[]) for item in reports if item['clip_id']==clip.id),[])
            return (voice_proposals(clip,presets,words,revision,speech=speech,check=check,
                                    lookback_scope=scope,previous_words=previous_words),
                    (*previous_words,*words))
        def ready(result):
            proposals,words=result
            if project_edit_fingerprint(self.project)!=revision:
                self.director_panel.info.setText('A timeline mudou. Detecte os comandos novamente.')
                return
            proposals=tuple(attach_junction_choices(self.project,item) for item in proposals)
            self._review_director_proposals(proposals,recognized_words=words)
        self._task(worker,ready,
                   label='Diretor · reconhecer comandos',
                   finish_before_success=True)

    def _review_director_proposals(self,proposals,*,recognized_words=(),preserve_pending=False):
        from dataclasses import replace
        from berofel.services.bce.voice_director import Occurrence,occurrence_records
        from berofel.services.director_timeline import (
            apply_occurrences,director_preview_position,reconcile_director)
        revision=project_edit_fingerprint(self.project)
        if any(proposal.revision!=revision for proposal in proposals):
            self.director_panel.info.setText('A timeline mudou. Detecte os comandos novamente.')
            return
        occurrences,proposals=reconcile_director(self.project,proposals,preserve_pending=preserve_pending)
        previously_applied={}
        fresh={item.id:item for item in proposals}
        pending=[item for item in occurrences if item.state=='em_revisao' and item.proposal.id in fresh]
        for item in occurrences:
            old=item.proposal
            current=fresh.get(old.id)
            remaining=tuple(action for action in old.actions if action.id not in item.approved_actions)
            if item.state in ('aplicado','ajustado') and current and remaining:
                previously_applied[old.id]=item
                pending.append(Occurrence(replace(old,anchor=current.anchor,revision=revision,
                                                  actions=remaining)))
        if not pending:
            self.director_panel.info.setText('Nenhuma nova ocorrência para revisar.')
            return
        try:
            def review(chosen):
                def preview(source):
                    try:
                        at=director_preview_position(self.project,chosen.proposal,source)
                    except ValueError as exc:
                        self.statusBar().showMessage(str(exc))
                        return
                    self.seek_to(at,allow_beyond=True)
                return review_occurrence(self,chosen,preview,
                    lock_interval=chosen.proposal.id in previously_applied,
                    preview_junction=lambda junction:self.seek_to(junction.frame/self.project.fps,
                                                                 allow_beyond=True))

            decisions=review_occurrences(self,pending,review)
            if not decisions:return
            accepted={}
            accumulated={}
            for decided in decisions:
                key=decided.proposal.id
                prior=previously_applied.get(key)
                if prior and decided.state=='descartado':
                    decided=replace(prior,proposal=replace(prior.proposal,
                        actions=tuple(action for action in prior.proposal.actions
                                      if action.id in prior.approved_actions)))
                elif prior:
                    decided=replace(decided,protection=prior.protection,
                        proposal=replace(decided.proposal,actions=prior.proposal.actions))
                    accumulated[key]=prior.approved_actions
                accepted[key]=decided
            batch=tuple(accepted.get(item.proposal.id,item) for item in occurrences)
            if revision!=project_edit_fingerprint(self.project):
                raise ValueError('A timeline mudou. Abra a revisão novamente.')
            if not any(item.state=='aprovado' for item in accepted.values()):
                updated=copy.deepcopy(self.project)
                updated.voice_director=occurrence_records(batch)
            else:
                updated=apply_occurrences(self.project,batch,accumulated=accumulated,
                                          recognized_words=recognized_words)
            self.snapshot()
            self.project=updated
            self.refresh(self.selected_ids)
            self.side_tabs.setCurrentWidget(self.director_panel)
            self.director_panel.info.setText('Revisão registrada no projeto. Ctrl+Z para desfazer.')
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,'Diretor por Voz',str(exc))

    def execute_automatic_cleanup(self, actions, *, target_seconds=None,include_pauses=None,lsa_rank=6,
                                  direct_apply=False):
        """Limpeza local: Silero/ASR somente quando selecionados, depois regras Python."""
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Limpeza automática',
                'Já existe uma operação de IA em andamento. A timeline continua editável.')
            return
        names=set(actions)
        if not names.intersection({'silence','fillers','context'}):
            return
        options=EditOptions(remove_silences='silence' in names or
                            target_seconds is not None and include_pauses is not False,
                            remove_fillers='fillers' in names,
                            analyze_context='context' in names,
                            context_intensity=self.actions_panel.context_intensity.currentData())
        try:
            selected,targets=self.actions_panel.selection()
        except ValueError as exc:
            QMessageBox.information(self,'Preparar limpeza',str(exc));self.open_actions();return
        locked_scope_blocks=0
        if direct_apply and target_seconds is None:
            editable_ids={target.original_id for target in targets
                          if self.project.can_edit_linked_av(target.original_id)}
            locked_scope_blocks=len(targets)-len(editable_ids)
            selected=[clip for clip in selected if clip.id in editable_ids]
            targets=[target for target in targets if target.original_id in editable_ids]
        if not targets:
            QMessageBox.information(self,'Alcance','Escolha blocos editáveis de áudio ou vídeo para analisar.')
            self.open_actions();return
        originals=copy.deepcopy({t.original_id:self.project.clip(t.original_id) for t in targets})
        opts=self._ai_options(enable_qwen=False)
        known={c.id:words_in_clip(self.project,c) for c in selected
               if has_coverage(self.project,c,transcript_model_identity(opts),opts.language)}
        context_neighbors={}
        from berofel.services.director_timeline import protection_for_clips
        director_pins=protection_for_clips(self.project,selected)
        context_revision=project_edit_fingerprint(self.project)
        if options.analyze_context:
            from berofel.services.context_groups import continuous_context
            model_id=transcript_model_identity(opts)
            context_neighbors=continuous_context(selected,copy.deepcopy(self.project.clips),
                lambda clip:words_in_clip(self.project,clip)
                if has_coverage(self.project,clip,model_id,opts.language) else ())
        count,seconds=scope_summary(targets)
        sequence=copy.deepcopy(self.project) if target_seconds is not None else None
        baseline=copy.deepcopy(self.project) if sequence is None and direct_apply else None
        duration_settings=SilenceSettings(remove_silence=options.remove_silences,
            timelapse_enabled=self.actions_panel.timelapse_enabled())
        self.statusBar().showMessage(f'Limpeza local: {count} bloco(s), {format_timecode(seconds)}.')

        def worker(progress,control=None,stage=None):
            plan=analyze_automatic_cleanup(selected,options,known_words=known,
                progress=progress,control=control,stage=stage,ai_options=opts,
                context_neighbors=context_neighbors,director_pins=director_pins,
                sequence_duration=sequence is not None)
            if baseline is not None:
                from berofel.services.automatic_cleanup_apply import apply_automatic_cleanup_plan
                working=copy.deepcopy(baseline)
                if options.remove_fillers or options.analyze_context:
                    merge_reports(working,plan.reports)
                    if plan.stats.get('transcription_calls'):
                        record_coverage(working,plan.reports,transcript_model_identity(opts),opts.language)
                if stage:stage('Aplicando limpeza à timeline')
                remapped,choices,metrics=apply_automatic_cleanup_plan(
                    baseline,working,targets,plan,duration_settings,control)
                metrics['locked_scope_blocks']=locked_scope_blocks
                return working,remapped,choices,metrics,plan.metrics
            return plan

        def apply_direct(result):
            if self.project!=baseline:
                self.statusBar().showMessage('A timeline mudou durante a limpeza. Nenhuma edição foi aplicada.')
                return
            updated,remapped,choices,metrics,analysis_metrics=result
            refresh_started=perf_counter()
            if updated!=baseline:
                self.snapshot()
                self.project=updated
                self._reveal_ai_edit_result(remapped,choices)
            metrics['refresh_seconds']=perf_counter()-refresh_started
            self._last_cleanup_metrics={**analysis_metrics,**metrics}
            rejected=sum(metrics['rejected'].values())+metrics['locked_scope_blocks']
            skipped=sum(metrics['speedups_skipped'].values())
            skipped_reason=next(iter(metrics['speedups_skipped']), '')
            self.statusBar().showMessage(
                f"Limpeza concluída · {metrics['cuts']} corte(s) · {metrics['speedups']} aceleração(ões) · "
                f"{metrics['before_seconds']:.2f} → {metrics['after_seconds']:.2f} s · "
                f"{rejected} restrição(ões) · {skipped} aceleração(ões) ignorada(s). "
                + (f'{skipped_reason} ' if skipped_reason else '')
                + ('Ctrl+Z desfaz.' if updated!=baseline else 'Nenhuma alteração aplicada.'))

        def prepare_duration(plan):
            from berofel.services.sequence_duration import duration_review_units,plan_sequence_duration
            if context_revision!=project_edit_fingerprint(self.project):
                self.statusBar().showMessage('O projeto mudou durante a análise de duração.')
                return
            units=duration_review_units(plan)
            by_target={target.original_id:target for target in targets}
            review=[local_to_original_proposal(item.as_finding(originals[item.clip_id].title or 'Bloco'),
                                               by_target[item.clip_id],originals[item.clip_id])
                    for item in plan.candidates if item.id in units]
            approved=()
            if review:
                dialog=SuggestionsDialog(review,'Falas que exigem revisão · duração-alvo',self,planning=True)
                dialog.preview_requested.connect(self._preview_review_finding)
                result=dialog.exec()
                if result==QDialog.DialogCode.Rejected:
                    return
                if result==QDialog.DialogCode.Accepted:
                    approved=tuple(item['candidate_id'] for item,box in zip(review,dialog.checks)
                                   if box.isChecked())

            def solve(progress,control=None):
                return plan_sequence_duration(sequence,selected,plan,target_seconds,
                    control.checkpoint if control else lambda:None,approved_ids=approved,
                    silence_settings=duration_settings,lsa_rank=lsa_rank)

            self._task(solve,ready,label='Calcular duração da sequência',finish_before_success=True)

        def ready(plan):
            if (not scope_is_still_valid(self.project,originals,targets) or
                    context_revision is not None and context_revision!=project_edit_fingerprint(self.project) or
                    sequence is not None and duration_settings.remove_silence and
                    duration_settings.timelapse_enabled!=self.actions_panel.timelapse_enabled()):
                QMessageBox.warning(self,'Alcance alterado',
                    'Os blocos mudaram durante a análise. Nenhum resultado foi aplicado; '
                    'os caches de Silero/ASR podem ser reutilizados ao executar novamente.')
                return
            findings=[]
            bce_guards=dict(plan.stats.get('bce_review',{}))
            attached_guards=set()
            by_target={target.original_id:target for target in targets}
            for candidate in plan.candidates:
                target=by_target.get(candidate.clip_id)
                original=originals.get(candidate.clip_id)
                if target is None or original is None:continue
                proposal=local_to_original_proposal(
                    candidate.as_finding(original.title or 'Bloco'),target,original)
                if sequence is not None and duration_settings.remove_silence:
                    proposal['_duration_timelapse']=duration_settings.timelapse_enabled
                if sequence is None and proposal.get('type') in ('silencio','speedup'):
                    proposal=apply_policy_to_finding(proposal,duration_settings)
                    if proposal is None:continue
                if .03 <= proposal['b']-proposal['a'] <= original.end-original.start:
                    guard=bce_guards.get(candidate.clip_id)
                    if guard:
                        proposal['_bce_current']=True
                        if candidate.clip_id not in attached_guards:
                            proposal['_bce_review']=guard
                            attached_guards.add(candidate.clip_id)
                        if candidate.id.startswith('bce:'):
                            start,end=map(int,candidate.id.rsplit(':',2)[1:])
                            for index,(left,right,editable) in enumerate(guard['units']):
                                if editable and (start,end)==(left,right):
                                    proposal['bce_unit']=index
                                    break
                        else:
                            approved=plan.stats.get('duration_approved_units',{})
                            if candidate.id in approved:
                                proposal['bce_unit']=approved[candidate.id]
                    findings.append(proposal)
            duration=plan.stats.get('duration_preview')
            if duration:
                status={'inviavel':'A duração-alvo não é alcançável com as proteções atuais.',
                        'abaixo_da_meta':'A seleção inteira ficaria abaixo da duração desejada.',
                        'sem_plano_util':'As opções atuais não produziram um resumo aplicável.'}
                details=[status.get(duration['status'],'Estimativa com toda a seleção da prévia.')]
                if duration.get('timelapse_savings_ms'):
                    details.append(f"Time Lapse economizaria {duration['timelapse_savings_ms']/1000:.2f} s.")
                if duration.get('filler_savings_ms'):
                    details.append(f"Remover vícios economizaria {duration['filler_savings_ms']/1000:.2f} s.")
                if duration['lsa_rank']:
                    details.append(f"LSA usou {duration['lsa_rank']} componentes.")
                QMessageBox.information(self,'Estimativa de duração',
                    f"Original {duration['original_ms']/1000:.2f} s · "
                    f"alvo {duration['target_ms']/1000:.2f} s\n"
                    f"Estimativa {duration['estimated_ms']/1000:.2f} s · "
                    f"piso protegido {duration['protected_minimum_ms']/1000:.2f} s\n"+
                    '\n'.join(details))
            has_text=options.remove_fillers or options.analyze_context
            reports=plan.reports if has_text else []
            if reports or findings:
                self.snapshot()
                if reports:
                    merge_reports(self.project,reports)
                    if plan.stats.get('transcription_calls'):
                        record_coverage(self.project,reports,transcript_model_identity(opts),opts.language)
                self.refresh(list(originals))
            if findings:
                self._review(findings,'Revisar limpeza automática · cortes locais')
            else:
                QMessageBox.information(self,'Limpeza automática',
                    'Análise concluída. Nenhum corte suficientemente seguro foi sugerido. '
                    'Transcrições novas foram preservadas no projeto.')
            metrics=plan.metrics;stats=plan.stats
            memory_values=[metrics.get('vad_pipeline_peak_rss_mib'),
                           metrics.get('transcription_pipeline_peak_rss_mib')]
            memory_text=(f' · pico RSS {max(value for value in memory_values if value is not None):.0f} MiB'
                         if any(value is not None for value in memory_values) else '')
            self.statusBar().showMessage(
                f'Limpeza local concluída · {len(findings)} sugestão(ões) · '
                f'Silero/extração {metrics.get("vad_pipeline_seconds",0):.1f}s · ASR/extração '
                f'{metrics.get("transcription_pipeline_seconds",0):.1f}s · '
                f'regras {metrics.get("text_rules_seconds",0):.2f}s · '
                f'cache {metrics.get("cache_hits",0)} acertos · '
                f'{stats.get("overlap_conflicts",0)} conflito(s) de sobreposição preservado(s) para revisão'
                f'{memory_text}.')

        self._ai_busy=True
        self.actions_panel.busy(True)
        callback=prepare_duration if sequence is not None else apply_direct if baseline is not None else ready
        task=self._task(worker,callback,label='Limpeza automática local',
                        finish_before_success=baseline is None)
        if task:
            def done():
                self._ai_busy=False;self.actions_panel.busy(False)
            task.signals.finished.connect(done)
        else:
            self._ai_busy=False;self.actions_panel.busy(False)

    def execute_edit_queue(self, actions, optimize_silence=True):
        """Edição combinada 0.9: uma fila com IA sequencial e revisão única.

        A timeline permanece editável; se o usuário alterar o clipe-alvo durante
        a fila, os resultados continuam no cache, mas não são aplicados a
        coordenadas obsoletas. A montagem final é reversível por Ctrl+Z.
        """
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Batata Quente',
                'Uma IA já está trabalhando. Você pode continuar editando normalmente; '
                'não é possível iniciar duas IAs pesadas simultaneamente.')
            return
        try:
            chosen=tuple(actions)
            plan=plan_actions(chosen,optimize_silence)
            selected,targets=self.actions_panel.selection()
        except ValueError as exc:
            QMessageBox.information(self,'Preparar edição',str(exc))
            self.open_actions()
            return
        # Texto livre pode ser narrado sem clipe e sem transcrição.
        if not targets and chosen==('narration',):
            self.open_narration()
            self.narration_panel._generate(True)
            return
        if not targets:
            QMessageBox.information(self,'Alcance','Escolha um ou mais blocos de áudio/vídeo.')
            self.open_actions()
            return
        srt_path=''
        if 'srt' in chosen:
            srt_path,_=QFileDialog.getSaveFileName(self,'Salvar legendas da edição combinada','',
                                                   'Legendas SRT (*.srt)')
            if not srt_path:return
            if not srt_path.lower().endswith('.srt'):srt_path+='.srt'
        originals=copy.deepcopy({t.original_id:self.project.clip(t.original_id) for t in targets})
        opts=self._ai_options()
        known={c.id:words_in_clip(self.project,c) for c in selected
               if has_coverage(self.project,c,transcript_model_identity(opts),opts.language)}
        seconds=sum(t.playback_seconds for t in targets)
        self.statusBar().showMessage(f'Fila Batata Quente: {len(chosen)} ações, '
                                     f'{len(targets)} blocos, {format_timecode(seconds)}.')
        def worker(progress,control=None,stage=None):
            return run_edit_queue(selected,chosen,options=opts,known_words=known,
                                  optimize_silence=optimize_silence,
                                  progress=progress,control=control,stage=stage)
        def ready(results):
            if not scope_is_still_valid(self.project,originals,targets):
                QMessageBox.warning(self,'Alcance alterado',
                    'Você editou blocos analisados durante a fila. O cache foi preservado, '
                    'mas os resultados não serão aplicados sobre posições antigas. '
                    'Inicie a edição novamente para reutilizar o cache.')
                return
            by_target={target.original_id:target for target in targets}
            findings=[]
            if 'silence' in chosen or 'fillers' in chosen:
                for f in results['suggestions']:
                    target=by_target.get(f['clip_id'])
                    old=originals.get(f['clip_id'])
                    if target and old:
                        entry=local_to_original_proposal(f,target,old)
                        if entry['b']-entry['a']>=.03:
                            findings.append(entry)
            approved=[]
            if findings:
                review=SuggestionsDialog(findings,
                    f'Revisar {len(findings)} cortes · seleção em massa',self)
                review.preview_requested.connect(self._preview_review_finding)
                answer=review.exec()
                if answer==QDialog.DialogCode.Rejected:
                    self.statusBar().showMessage('Revisão cancelada. Cache das IAs preservado; projeto não alterado.')
                    return
                if answer==QDialog.DialogCode.Accepted:
                    approved=review.accepted_findings()
                # Pular cortes (código 2) preserva transcrição e legendas.
            baseline=copy.deepcopy(self.project)
            def finish_edit(progress,control=None,stage=None):
                from berofel.services.director_timeline import (reanchor_director_assets,
                                                                 validate_director_protections)
                working=copy.deepcopy(baseline)
                validate_director_protections(working,approved)
                approved_cuts=[f for f in approved if f.get('type')!='speedup']
                approved_speedups=[f for f in approved if f.get('type')=='speedup']
                locked_cut_groups=set()
                for finding in approved_cuts:
                    target_clip=working.clip(str(finding.get('clip_id','')))
                    if target_clip and not working.can_edit_linked_av(target_clip.id):
                        locked_cut_groups.add(target_clip.group_id or target_clip.id)
                if stage:stage('Montagem não destrutiva · aprovados e transcrições')
                if progress:progress(0,4)
                count=merge_reports(working,results['reports'])
                if results['reports']:
                    record_coverage(working,results['reports'],transcript_model_identity(opts),opts.language)
                if control:control.checkpoint()
                if progress:progress(1,4)
                new_targets=apply_reviewed_cuts(working,targets,approved_cuts,control=control)
                if control:control.checkpoint()
                speed_result=apply_reviewed_speedups(
                    working,originals,new_targets,approved_speedups,control=control)
                reanchor_director_assets(baseline,working)
                if progress:progress(3,4)
                if 'subtitles' in chosen:
                    if stage:stage('Legendas · sincronizando com os trechos sobreviventes')
                    create_auto_captions(working,new_targets)
                if progress:progress(4,4)
                return working,new_targets,count,locked_cut_groups,speed_result
            def finished_edit(output):
                working,new_targets,count,locked_cut_groups,speed_result=output
                if self.project!=baseline:
                    QMessageBox.warning(self,'Projeto alterado',
                        'O projeto foi alterado durante a montagem. Nenhum corte foi aplicado; '
                        'os resultados das IAs continuam salvos em cache.')
                    return
                self.snapshot()
                self.project=working
                self._reveal_ai_edit_result(new_targets,approved)
                saved_srt=0
                if srt_path:
                    try:
                        saved_srt=export_scoped_srt(self.project,new_targets,srt_path)
                    except Exception as exc:
                        QMessageBox.warning(self,'Exportar SRT',str(exc))
                if 'context' in chosen:
                    dlg=QDialog(self)
                    dlg.setWindowTitle('Análise contextual local · resultados para revisão')
                    dlg.resize(730,480)
                    layout=QVBoxLayout(dlg)
                    info=QLabel('Relatório de contexto: nenhuma remoção é feita por esta ação. '
                                'Cortes só são aplicados quando aprovados na revisão.')
                    info.setWordWrap(True);layout.addWidget(info)
                    text=QTextEdit();text.setReadOnly(True)
                    lines=[]
                    for r in results.get('context_reports',results['reports']):
                        lines.append('=== '+r.get('title','Bloco')+' ===')
                        lines.append(' '.join(w.get('text','') for w in r.get('words',[])))
                        for f in r.get('suggestions',[]):
                            lines.append(f"{f.get('a',0):.2f}–{f.get('b',0):.2f}s · "
                                         f"{f.get('score','?')}/100 · {f.get('note','')}")
                    text.setPlainText('\n'.join(lines) or 'Nenhuma fala ou sugestão encontrada.')
                    layout.addWidget(text)
                    close=QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
                    close.rejected.connect(dlg.reject);layout.addWidget(close)
                    dlg.exec()
                if 'narration' in chosen:
                    # Se o usuário escreveu texto livre, respeita sua escolha.
                    # Senão usa a transcrição final da edição selecionada.
                    if not self.narration_panel.text.toPlainText().strip():
                        cues=scoped_cues(self.project,new_targets)
                        self.narration_panel.set_text(' '.join(c[2] for c in cues))
                    # Invoca a narração Qwen somente após liberar a vaga
                    # do gerenciador. A timeline não é bloqueada para edição.
                    if self.narration_panel.text.toPlainText().strip():
                        QTimer.singleShot(100,lambda:self.narration_panel._generate(True))
                    else:
                        QMessageBox.information(self,'Narração Qwen3-TTS',
                            'Não há texto para narrar. Escreva um roteiro na aba Narração.')
                        self.open_narration()
                removed=len(approved_cuts)
                accelerated=len(speed_result['applied'])
                saved_seconds=sum(item['saved_seconds'] for item in speed_result['applied'])
                msg=(f'Edição concluída: {removed} cortes, {accelerated} trechos acelerados '
                     f'({saved_seconds:.1f}s economizados), {count} palavras novas; '
                     f'ASR analisou {results["asr_seconds"]:.1f}s de '
                     f'{results["source_seconds"]:.1f}s de fonte. '
                     f'Cache: {results["cache_hits"]} acertos.')
                if saved_srt:msg+=f' SRT: {saved_srt} legendas.'
                if locked_cut_groups:
                    msg+=(f' {len(locked_cut_groups)} trecho(s) mantido(s): '
                          'desbloqueie todas as faixas de áudio/vídeo vinculadas para cortar.')
                if speed_result['skipped']:
                    msg+=f" {len(speed_result['skipped'])} aceleração(ões) ignoradas com segurança."
                self.statusBar().showMessage(msg)
                if results.get('qwen_errors'):
                    detail='\n'.join(results['qwen_errors'])
                    QMessageBox.warning(self,'Qwen não concluiu',
                        'A etapa Qwen falhou, mas a transcrição, revisão de cortes e legendas '
                        'das outras etapas foram preservadas. O erro completo está abaixo.\n\n'+detail)
            self._task(finish_edit,finished_edit,label='Finalizar edição · cortes e legendas')
        self._ai_busy=True
        self.actions_panel.busy(True)
        task=self._task(worker,ready,label=f'Edição combinada · {len(chosen)} ações')
        if task:
            def done():
                self._ai_busy=False
                self.actions_panel.busy(False)
            task.signals.finished.connect(done)
        else:
            self._ai_busy=False
            self.actions_panel.busy(False)

    def execute_modular(self, action: str):
        """0.8: cada clique executa UMA ação sobre UM escopo explícito."""
        if action in ('silence','fillers','context'):
            return self.execute_automatic_cleanup((action,))
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Batata Quente',
                'Já existe uma operação em andamento. Pause, cancele ou aguarde sua conclusão.')
            return
        try:
            selected,targets=self.actions_panel.selection()
        except ValueError as exc:
            QMessageBox.information(self,'Alcance da ferramenta',str(exc))
            self.open_actions()
            return
        if action=='manual' and self.actions_panel.scope.currentData() in ('interval','track_interval'):
            # Permite uma legenda manual mesmo em timeline inicialmente vazia.
            try:
                spec=self.actions_panel.spec()
                if spec.out_time<=spec.in_time:
                    raise ValueError('Marque uma Saída posterior à Entrada.')
            except ValueError as exc:
                QMessageBox.warning(self,'Legenda manual',str(exc))
                return
            spans=[(spec.in_time,spec.out_time)] if (self.actions_panel.scope.currentData()=='interval' or targets) else []
        else:
            spans=[(t.timeline_start,t.timeline_end) for t in targets]
        if action=='manual':
            text=self.actions_panel.manual_text.toPlainText().strip()
            if not text:
                QMessageBox.information(self,'Legenda manual',
                    'Escreva a legenda no campo da aba Ações IA.')
                return
            if not spans:
                QMessageBox.information(self,'Legenda manual',
                    'O alcance não contém blocos. Se preferir, marque um intervalo In/Out.')
                return
            if len(spans)>8 or sum(b-a for a,b in spans)>60:
                reply=QMessageBox.question(self,'Confirmar legendas manuais',
                    f'O texto será exibido em {len(spans)} bloco(s), durante '
                    f'{sum(b-a for a,b in spans):.1f}s no total. Deseja continuar?')
                if reply!=QMessageBox.StandardButton.Yes:return
            try:
                self.snapshot()
                new=[create_manual_caption(self.project,text,a,b) for a,b in spans]
                self.refresh([c.id for c in new])
                self.statusBar().showMessage(f'{len(new)} legenda(s) manuais na timeline; sem executar IA.')
            except Exception as exc:
                self.undo()
                QMessageBox.warning(self,'Legenda manual',str(exc))
            return
        if action=='srt':
            try:
                _, targets=resolve_scope(self.project,self.actions_panel.spec(),
                                         kinds=('audio','video','text'))
            except ValueError as exc:
                QMessageBox.information(self,'SRT',str(exc))
                return
        if not targets:
            QMessageBox.information(self,'Nenhum bloco',
                'Nenhum bloco compatível no alcance escolhido. Selecione outro alcance.')
            self.open_actions()
            return
        if action=='srt':
            path,_=QFileDialog.getSaveFileName(self,'Exportar apenas legendas deste alcance','',
                                               'Legendas SRT (*.srt)')
            if not path:return
            if not path.lower().endswith('.srt'):path+='.srt'
            try:
                total=export_scoped_srt(self.project,targets,path)
                QMessageBox.information(self,'SRT do alcance',f'{total} legendas exportadas: {path}')
            except Exception as exc:
                QMessageBox.warning(self,'SRT',str(exc))
            return
        if action=='narration':
            cues=scoped_cues(self.project,targets)
            if not cues:
                QMessageBox.information(self,'Narração',
                    'Não há transcrição nesse alcance. Use Transcrever primeiro, '
                    'ou escreva qualquer texto livre na aba Narração.')
                self.open_narration()
                return
            self.narration_panel.set_text(' '.join(c[2] for c in cues))
            self.open_narration()
            self.statusBar().showMessage(f'Texto de {len(cues)} legenda(s) carregado para narrar.')
            return
        if action not in ('transcribe','subtitles','silence','fillers','context'):
            QMessageBox.warning(self,'Ferramenta','Ação desconhecida: '+str(action))
            return
        if action in ('fillers','context'):
            if not default_llama_cli().is_file() or not default_qwen_model().is_file():
                QMessageBox.information(self,'Qwen não instalado',
                    'Execute INSTALAR_QWEN_OPCIONAL.bat. As outras ações funcionam sem Qwen.')
                return
        captured=copy.deepcopy({t.original_id:self.project.clip(t.original_id) for t in targets})
        count,seconds=scope_summary(targets)
        opts=self._ai_options()
        # Snapshot das palavras para que a thread não consulte um projeto mutável.
        known={c.id:words_in_clip(self.project,c) for c in selected
               if has_coverage(self.project,c,transcript_model_identity(opts),opts.language)
               and action!='silence'}
        asr_name='Parakeet TDT v3 ONNX INT8/CPU'
        descriptions={'transcribe':f'Somente transcrição · {asr_name}',
                      'subtitles':f'Somente legendas · {asr_name}',
                      'silence':'Somente silêncios · Silero',
                      'fillers':'Vícios de linguagem · análise local',
                      'context':'Análise contextual · local'}
        self.statusBar().showMessage(f'{descriptions[action]}: {count} bloco(s), '
                                     f'{format_timecode(seconds)} na timeline.')

        def worker(progress,control=None,stage=None):
            return run_analysis(selected,options=opts,progress=progress,
                                control=control,stage=stage,mode=action,known_words=known)

        def ready(data):
            # Nunca aplica relatório/cortes a fontes alteradas durante o job.
            if not scope_is_still_valid(self.project,captured,targets):
                QMessageBox.warning(self,'Resultados preservados no cache',
                    'Os blocos foram modificados durante a análise. Reexecute a ação '
                    'para aplicar aos novos tempos; o cache válido será reaproveitado.')
                return
            reports=data['reports']
            merged=0
            if action!='silence':
                self.snapshot()
                merged=merge_reports(self.project,reports)
                record_coverage(self.project,reports,transcript_model_identity(opts),opts.language)
            if action=='subtitles':
                new=create_auto_captions(self.project,targets)
                self.refresh([c.id for c in new] or list(captured))
                QMessageBox.information(self,'Legendas automáticas',
                    f'{len(new)} novo(s) bloco(s) de legenda editáveis. '
                    'Os já existentes foram preservados. Nenhum silêncio foi cortado.')
            elif action=='transcribe':
                self.refresh(list(captured))
                TranscriptDialog(reports,self).exec()
            elif action=='context':
                self.refresh(list(captured))
                # Consulta contextual é deliberadamente somente leitura.
                dlg=QDialog(self)
                dlg.setWindowTitle('Análise contextual local · revisão humana')
                dlg.resize(690,430)
                layout=QVBoxLayout(dlg)
                info=QLabel('Resultados para revisão. Nesta ação não é possível aplicar cortes. '
                            'Use Vícios de linguagem para revisar e cortar.')
                info.setWordWrap(True);layout.addWidget(info)
                view=QTextEdit();view.setReadOnly(True)
                lines=[]
                for r in reports:
                    lines.append('=== '+r['title']+' ===')
                    lines.append(' '.join(w['text'] for w in r.get('words',[])))
                    for f in r['suggestions']:
                        lines.append(f"{f['a']:.2f}–{f['b']:.2f}s | nota {f['score']} | {f['note']}")
                view.setPlainText('\n'.join(lines))
                layout.addWidget(view)
                b=QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
                b.rejected.connect(dlg.reject);layout.addWidget(b)
                dlg.exec()
            elif action in ('silence','fillers'):
                self.refresh(list(captured))
                by_id={t.original_id:t for t in targets}
                findings=[]
                for f in data['suggestions']:
                    target=by_id.get(f['clip_id'])
                    original=captured.get(f['clip_id'])
                    if target and original:
                        findings.append(local_to_original_proposal(f,target,original))
                self._review(findings,'Revisar silêncios' if action=='silence'
                             else 'Revisar vícios de linguagem')
            self.statusBar().showMessage(
                f"{descriptions[action]} concluído · cache {data['cache_hits']} "
                f"· etapas novas {data['cache_misses']} · palavras novas {merged}")
        self._ai_busy=True
        self.actions_panel.busy(True)
        task=self._task(worker,ready,label=descriptions[action])
        if task:
            def finished():
                self._ai_busy=False
                self.actions_panel.busy(False)
            task.signals.finished.connect(finished)
        else:
            self._ai_busy=False
            self.actions_panel.busy(False)

    def _chosen_for_ai(self):
        selected=[]
        for c in self.project.clips:
            if c.id in self.selected_ids and c.kind in ('video','audio'):
                selected.append(copy.deepcopy(c))
        return selected

    def _ai_task(self, semantic=False, show_suggestions=True):
        if self._ai_busy or self.active_task is not None:
            QMessageBox.information(self,'Análise IA','Já existe uma análise Batata Quente em andamento.')
            return
        selected=self._chosen_for_ai()
        if not selected:
            QMessageBox.information(self, 'Análise IA',
                                    'Selecione um ou mais blocos de vídeo/áudio na timeline. '
                                    'A análise nunca começa automaticamente.')
            return
        if semantic:
            if not default_llama_cli().is_file() or not default_qwen_model().is_file():
                QMessageBox.information(self, 'Qwen não instalado',
                                        'Instale o modelo e o executável via INSTALAR_QWEN_OPCIONAL.bat. '
                                        'Parakeet TDT v3 e Silero continuam disponíveis sem Qwen.')
                return
        opts=self._ai_options(enable_qwen=semantic)
        self.statusBar().showMessage(f'Batata Quente: processando {len(selected)} bloco(s) selecionado(s)...')
        def worker(progress,control=None,stage=None):
            return run_analysis(selected, options=opts, progress=progress,
                                control=control,stage=stage)
        def ready(data):
            # Não aceita aplicar propostas antigas a clipes que foram modificados.
            valid={}
            for sc in selected:
                now=self.project.clip(sc.id)
                if now and now.source==sc.source and abs(now.start-sc.start)<.001 and abs(now.end-sc.end)<.001:
                    valid[sc.id]=True
            if not valid:
                QMessageBox.warning(self,'Análise IA','Os blocos analisados foram alterados durante a análise. '
                                    'Os dados estão no cache; selecione novamente para aplicar cortes.')
                return
            reports=[r for r in data['reports'] if r['clip_id'] in valid]
            self.snapshot()
            newly_added=merge_reports(self.project,reports)
            self.refresh([c.id for c in selected if c.id in valid])
            self.statusBar().showMessage(f"Batata Quente concluída: {data['cache_hits']} etapas do cache, "
                                         f"{data['cache_misses']} processadas; {newly_added} palavras novas.")
            dlg=TranscriptDialog(reports,self)
            dlg.exec()
            if show_suggestions:
                findings=[f for r in reports for f in r['suggestions']]
                self._review(findings,'Revisar propostas Silero' + (' + Qwen' if semantic else ''))
        self._ai_busy=True
        task=self._task(worker,ready,label=('Qwen + Silero + '+asr_name if semantic else
                                             'Silero + '+asr_name+' · transcrição'))
        if task:
            task.signals.finished.connect(lambda: setattr(self,'_ai_busy',False))
        else:
            self._ai_busy=False

    def transcribe_selected(self):
        self.execute_modular('transcribe')

    def analyze_intelligent(self):
        self.execute_modular('silence')

    def analyze_semantic(self):
        self.execute_modular('fillers')

    def export_captions(self):
        if not self.project.transcripts:
            QMessageBox.information(self,'Legendas','Transcreva primeiro os blocos selecionados com a ferramenta Transcrever IA.')
            return
        path,_=QFileDialog.getSaveFileName(self,'Exportar legendas sincronizadas','','Legendas SRT (*.srt)')
        if not path:return
        if not path.lower().endswith('.srt'):path+='.srt'
        try:
            total=export_srt(self.project,path)
            QMessageBox.information(self,'Legendas',f'{total} legendas exportadas em: {path}')
        except Exception as exc:
            QMessageBox.warning(self,'Legendas',str(exc))

    def analyze_silence(self):
        selected=self._chosen_for_ai()
        if not selected:
            QMessageBox.information(self,'Analise','Selecione um ou varios blocos com audio ou video na timeline. '
                                    'Nada e analisado automaticamente.');return
        self.statusBar().showMessage(f'Analisando somente {len(selected)} blocos selecionados...')
        self._task(analyze_clips,lambda findings:self._review(findings,'Silencios detectados'),
                   selected,label='Detectar silêncios · FFmpeg')

    def analyze_repetitions(self):
        # Mantido por compatibilidade com chamadas antigas; usa orquestrador novo.
        return self.analyze_semantic()

    def _repetitions_legacy(self):
        selected=self._chosen_for_ai()
        if not selected:
            QMessageBox.information(self,'Repeticoes','Selecione primeiro os blocos com fala.');return
        if QMessageBox.question(self,'Repeticoes',
            'Parakeet TDT v3 ONNX INT8 verificará somente os blocos selecionados. '\
            'Prosseguir?')==QMessageBox.StandardButton.Yes:
            self._task(repetitions_clips,
                       lambda findings:self._review(findings,'Possiveis repeticoes'),selected,
                       label='Repetições · Parakeet TDT v3')

    def _review(self,findings,title):
        if not findings:
            QMessageBox.information(self,title,'Nenhuma sugestao nos blocos analisados.');return
        self._pending_review_findings=copy.deepcopy(findings)
        revision=project_edit_fingerprint(self.project)
        for finding in self._pending_review_findings:
            if finding.get('_bce_current') or str(finding.get('candidate_id','')).startswith('bce:'):
                finding['_review_project_digest']=revision
            clip=self.project.clip(str(finding.get('clip_id','')))
            if clip is None:
                continue
            finding['_review_anchor']={
                'source':clip.source,'start':clip.start,'end':clip.end,
                'speed':clip.speed,'track_id':clip.track_id,
            }
        self._pending_review_title=title
        self.project.review_queue=copy.deepcopy(self._pending_review_findings)
        self.project.review_title=title
        self.header.set_stage('review')
        self._show_pending_review()

    def _show_pending_review(self):
        """Reabre sugestões pendentes com seleções preservadas na sessão."""
        if not self._pending_review_findings:
            return
        findings=self._pending_review_findings
        title=self._pending_review_title or 'Revisar sugestões'
        # Sugestões automáticas podem sobreviver em autosave/projeto antigo.
        # Reaplique a política vigente ao reabrir a revisão, antes de exibir ou
        # executar qualquer speedup persistido com configurações anteriores.
        if title.startswith('Revisar limpeza automática'):
            settings=SilenceSettings(
                # Essas sugestões só são persistidas pelo fluxo automático
                # quando Remover silêncios foi solicitado. Revisões antigas
                # sem metadados recebem a política conservadora atual (corte).
                remove_silence=True,
                timelapse_enabled=self.actions_panel.timelapse_enabled())
            filtered=[];changed_policy=False;removed_policy=0;converted_policy=0
            for finding in findings:
                if str(finding.get('candidate_id','')).startswith('duration:'):
                    filtered.append(finding);continue
                if finding.get('type') not in ('silencio','speedup'):
                    filtered.append(finding);continue
                resolved=apply_policy_to_finding(finding,settings)
                if resolved is None:
                    removed_policy+=1;changed_policy=True;continue
                if (resolved.get('type')!=finding.get('type') or
                        resolved.get('speed')!=finding.get('speed')):
                    changed_policy=True
                    converted_policy+=1
                filtered.append(resolved)
            if changed_policy:
                findings[:]=filtered
                self.project.review_queue=copy.deepcopy(filtered)
                self._autosave()
                self.statusBar().showMessage(
                    f'Política atual aplicada às sugestões automáticas pendentes; '
                    f'{converted_policy} ação(ões) atualizada(s), {removed_policy} removida(s).')
            if not findings:
                self.project.review_queue=[];self.project.review_title=''
                self._pending_review_findings=None;self._pending_review_title=''
                QMessageBox.information(self,'Revisão automática',
                    'As sugestões pendentes não se aplicam às opções atuais. '
                    'Nenhuma edição foi executada.')
                return
        dlg=SuggestionsDialog(findings,title,self)
        dlg.preview_requested.connect(self._preview_review_finding)
        result=dlg.exec()
        for finding,box in zip(findings,dlg.checks):
            finding['checked']=box.isChecked()
        if result!=QDialog.DialogCode.Accepted:
            self.project.review_queue=copy.deepcopy(findings)
            self.project.review_title=title
            self._autosave()
            self.statusBar().showMessage(
                f'{len(findings)} sugestão(ões) mantidas para revisão. Use a etapa Revisar para reabrir.')
            return
        choices=dlg.accepted_findings()
        changed=[]
        current_revision=project_edit_fingerprint(self.project)
        for finding in choices:
            if ('_duration_timelapse' in finding and
                    finding['_duration_timelapse']!=self.actions_panel.timelapse_enabled()):
                changed.append('política Time Lapse alterada')
                continue
            if ((finding.get('_bce_current') or str(finding.get('candidate_id','')).startswith('bce:')) and
                    finding.get('_review_project_digest')!=current_revision):
                changed.append('projeto alterado desde a análise BCE')
                continue
            anchor=finding.get('_review_anchor')
            clip=self.project.clip(str(finding.get('clip_id','')))
            track=self.project.track(clip.track_id) if clip else None
            if (not anchor or clip is None or track is None or track.locked or
                not self.project.can_edit_linked_av(clip.id) or
                clip.source!=anchor.get('source') or clip.track_id!=anchor.get('track_id') or
                abs(clip.start-float(anchor.get('start',-1)))>1e-7 or
                abs(clip.end-float(anchor.get('end',-1)))>1e-7 or
                abs(clip.speed-float(anchor.get('speed',-1)))>1e-7):
                changed.append(str(finding.get('title') or finding.get('clip_id','bloco')))
        if changed:
            self.project.review_queue=copy.deepcopy(findings)
            self.project.review_title=title
            self._autosave()
            QMessageBox.warning(self,'Revisão desatualizada',
                'O projeto mudou desde a análise ou a faixa está bloqueada. Nenhum corte foi '
                'aplicado. Reanalise os blocos antes de aprovar estas sugestões.')
            return
        if selected_proposals_conflict(choices):
            self.project.review_queue=copy.deepcopy(findings)
            self.project.review_title=title
            self._autosave()
            QMessageBox.warning(self,'Cortes conflitantes',
                'Há sugestões sobrepostas selecionadas no mesmo bloco. Nenhum corte foi aplicado. '
                'Desmarque uma das sugestões conflitantes e aplique novamente.')
            return
        if not choices:
            self.project.review_queue=copy.deepcopy(findings)
            self.project.review_title=title
            self._autosave()
            self.statusBar().showMessage('Marque pelo menos uma sugestão para aplicar.')
            return
        from berofel.services.director_timeline import validate_director_protections
        words_by_clip={}

        def cached_words(clip):
            if clip.id not in words_by_clip:
                words_by_clip[clip.id]=words_in_clip(self.project,clip)
            return words_by_clip[clip.id]

        def validate(batch):
            checked=frame_checked_context_choices(self.project,batch,cached_words)
            validate_bce_choices(self.project,checked,findings)
            validate_director_protections(self.project,checked)
            return checked

        choices,blocked=validated_review_subset(choices,validate)
        for finding,reason in blocked:
            finding['_review_block_reason']=reason
            finding['checked']=False
        self.project.review_queue=copy.deepcopy(findings)
        self.project.review_title=title
        if not choices:
            self._autosave()
            QMessageBox.warning(self,'Nenhuma edição aprovada',
                blocked[0][1]+' As sugestões ficaram pendentes para revisão.')
            return
        remaining=[finding for finding,_ in blocked]
        self._autosave()
        chosen_ids=list(dict.fromkeys(str(item['clip_id']) for item in choices))
        originals={clip_id:copy.deepcopy(self.project.clip(clip_id))
                   for clip_id in chosen_ids if self.project.clip(clip_id)}
        targets=[ScopeTarget(clip.id,clip.start,clip.end,clip.timeline_start,
                             clip.timeline_end,clip.track_id)
                 for clip in originals.values()]
        cuts=[item for item in choices if item.get('type')!='speedup']
        speedups=[item for item in choices if item.get('type')=='speedup']
        duration_edits=all(str(item.get('candidate_id','')).startswith('duration:') for item in choices)
        # Executa cortes não destrutivos numa cópia, permitindo cancelar antes
        # de confirmar. O projeto original não é alterado durante a tarefa.
        baseline=copy.deepcopy(self.project)
        def apply(progress,control=None,stage=None):
            from berofel.services.director_timeline import reanchor_director_assets
            working=copy.deepcopy(baseline)
            if stage:stage('Aplicando cortes e acelerações aprovados')
            if progress:progress(0,3)
            if duration_edits:
                from berofel.services.sequence_duration import apply_sequence_edits
                ids,result=apply_sequence_edits(working,choices,control)
                reanchor_director_assets(baseline,working)
                remapped=[ScopeTarget(c.id,c.start,c.end,c.timeline_start,c.timeline_end,c.track_id)
                          for c in working.clips if c.id in ids]
                return working,remapped,result
            remapped=apply_reviewed_cuts(working,targets,cuts,control=control)
            if progress:progress(1,3)
            speed_result=apply_reviewed_speedups(
                working,originals,remapped,speedups,control=control)
            reanchor_director_assets(baseline,working)
            if progress:progress(2,3)
            return working,remapped,speed_result
        def ready(output):
            updated,remapped,speed_result=output
            if self.project!=baseline:
                QMessageBox.warning(self,'Edição automática','O projeto mudou durante a edição. '
                                    'Nenhum corte ou aceleração automática foi aplicado.')
                return
            self.snapshot()
            self.project=updated
            self.project.review_queue=copy.deepcopy(remaining)
            self.project.review_title=title if remaining else ''
            self._restore_pending_review()
            self._reveal_ai_edit_result(remapped,choices)
            pending=(f' {len(remaining)} sugestão(ões) bloqueada(s); veja o motivo em Revisar.'
                     if remaining else '')
            if duration_edits:
                self.statusBar().showMessage(f'Duração final {updated.duration:.2f} s. Ctrl+Z desfaz.'+pending)
                return
            saved=sum(entry['saved_seconds'] for entry in speed_result['applied'])
            self.statusBar().showMessage(
                f'{len(cuts)} corte(s), {len(speed_result["applied"])} aceleração(ões) '
                f'aplicados; {saved:.1f}s economizados. Ctrl+Z desfaz.'+
                (f' {len(speed_result["skipped"])} aceleração(ões) ignoradas com segurança.'
                if speed_result['skipped'] else '')+pending)
        self._task(apply,ready,label=f'Aplicar {len(choices)} edições revisadas')

    def export_video(self):
        if not self.project.clips:
            QMessageBox.information(self,'Exportar','A timeline esta vazia.');return
        dest,_=QFileDialog.getSaveFileName(self,'Exportar MP4 1280x720/30fps','','MP4 (*.mp4)')
        if not dest:return
        if not dest.lower().endswith('.mp4'):dest+='.mp4'
        project=copy.deepcopy(self.project)
        self.header.set_stage('export')
        def fn(progress,control=None,stage=None):
            export_project(project,dest,on_progress=progress,control=control,stage=stage)
            return dest
        self._task(fn,lambda path:QMessageBox.information(self,'Exportacao concluida',path),
                   label='Exportar vídeo · FFmpeg')

    def export_audio(self):
        if not self.project.clips:
            QMessageBox.information(self,'Exportar WAV','A timeline está vazia.');return
        dest,_=QFileDialog.getSaveFileName(self,'Exportar mixagem WAV sem perdas','','WAV PCM (*.wav)')
        if not dest:return
        if not dest.lower().endswith('.wav'):dest+='.wav'
        project=copy.deepcopy(self.project)
        self.header.set_stage('export')
        def fn(progress,control=None,stage=None):
            return export_audio_wav(project,dest,control=control,stage=stage)
        self._task(fn,lambda path:QMessageBox.information(self,'Exportação WAV concluída',path),
                   label='Exportar WAV · PCM 24-bit')

    def _save_at(self,path):
        previous=recovery_file(self.project.path,self._recovery_id)
        try:
            if not self._recovery_pool.waitForDone(4000):
                raise OSError('A cópia automática ainda está sendo gravada. Tente salvar novamente.')
            self._recovery_serial+=1
            with self._project_io_lock:
                self.project.save(path)
                self._remember_recovery_origin()
                self._recovery_state=copy.deepcopy(self.project)
                for item in {previous,recovery_file(self.project.path,self._recovery_id)}:
                    try:delete_recovery(item)
                    except OSError:pass
            self.statusBar().showMessage('Projeto salvo: '+path)
            return True
        except Exception as ex:
            QMessageBox.warning(self,'Salvar',str(ex));return False

    def save_project(self):
        path=self.project.path
        if not path:
            path,_=QFileDialog.getSaveFileName(self,'Salvar projeto','','BerofelStudio (*.berofel.json)')
            if not path:return
            if not path.endswith('.json'):path+='.berofel.json'
        self._save_at(path)

    def open_project(self):
        path,_=QFileDialog.getOpenFileName(self,'Abrir projeto','','Projeto JSON (*.json)')
        if not path:
            return
        try:
            if not self._flush_project_recovery():
                return
            backup,recovered=newer_autosave_project(path)
            central=recovery_file(path,self._recovery_id)
            entry=next((item for item in recovery_entries() if item[1]==central and
                        (backup is None or item[0]>backup.stat().st_mtime_ns)),None)
            if entry:
                _,file,info=entry
                try:
                    central_project=load_recovery(file,info)
                except (OSError,ValueError,TypeError,KeyError):
                    entry=None
                else:
                    backup,recovered=file,central_project
            if backup:
                choice=QMessageBox.question(self,'Recuperar projeto',
                    'Existe uma recuperação automática. Deseja recuperar esse estado?',
                    QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No|QMessageBox.StandardButton.Cancel)
                if choice==QMessageBox.StandardButton.Cancel:
                    return
                if choice==QMessageBox.StandardButton.Yes:
                    self._activate_loaded_project(recovered,backup.stem if entry else None,bool(entry))
                    return
            self._activate_loaded_project(load_project(path),checkpointed=True)
        except (OSError,ValueError,TypeError,KeyError) as exc:
            QMessageBox.warning(self,'Abrir',str(exc))

    def new_project(self):
        if self.project.clips and QMessageBox.question(self,'Novo projeto',
                 'Criar um novo projeto? A edição atual ficará em Recuperações de projeto.'
                 )!=QMessageBox.StandardButton.Yes:
            return
        if self._flush_project_recovery():
            self._activate_loaded_project(Project())

    def _activate_loaded_project(self,project,recovery_id=None,checkpointed=False):
        self.stop_playback()
        self.project=project
        self._recovery_id=recovery_id or uuid4().hex
        self._recovery_state=copy.deepcopy(project) if checkpointed else None
        self._remember_recovery_origin()
        self._restore_pending_review()
        self.header.set_stage('analyze' if project.media or project.clips else 'import')
        self.history.clear();self.future.clear()
        self.selected_ids=[]
        self.active_track_id=project.tracks[0].id
        self.active_clip_id=None
        self.preview_image.pixmap=None
        self.refresh([])
        self.narration_panel.multivoice_panel.restore_project_scripts(project.narration_scripts,project.path)

    def offer_project_recovery(self):
        entries=recovery_entries()
        if entries and not (self.project.clips or self.project.media or self.project.path):
            name=entries[0][2].get('name','Projeto')
            if QMessageBox.question(self,'Recuperar última edição',
                    f'Recuperar a cópia mais recente de “{name}”?\\n'
                    'As outras cópias ficam em Projeto → Recuperações de projeto.'
                    )==QMessageBox.StandardButton.Yes:
                self._open_recovery_entry(entries[0])

    def _open_recovery_entry(self,entry):
        _,file,info=entry
        try:
            if not self._flush_project_recovery():
                return
            self._activate_loaded_project(load_recovery(file,info),file.stem,True)
            self.statusBar().showMessage('Edição recuperada. Salve o projeto para guardar a versão definitiva.')
        except (OSError,ValueError,TypeError) as exc:
            QMessageBox.warning(self,'Recuperar projeto',str(exc))

    def manage_project_recovery(self):
        if not self._flush_project_recovery():
            return
        entries=recovery_entries()
        if not entries:
            QMessageBox.information(self,'Recuperações de projeto','Nenhuma cópia automática disponível.')
            return
        from datetime import datetime
        labels=[f'{index+1}. {info.get("name","Projeto")} · '
                f'{datetime.fromtimestamp(stamp/1e9):%d/%m/%Y %H:%M} · '
                f'{format_timecode(info.get("duration",0.))}'
                for index,(stamp,_,info) in enumerate(entries)]
        label,chosen=QInputDialog.getItem(self,'Recuperações de projeto','Cópia automática',labels,0,False)
        if not chosen:
            return
        entry=entries[labels.index(label)]
        prompt=QMessageBox(self)
        prompt.setWindowTitle('Recuperações de projeto')
        prompt.setText(label)
        restore=prompt.addButton('Recuperar',QMessageBox.ButtonRole.AcceptRole)
        remove=prompt.addButton('Excluir cópia automática',QMessageBox.ButtonRole.DestructiveRole)
        prompt.addButton(QMessageBox.StandardButton.Cancel)
        prompt.exec()
        if prompt.clickedButton()==restore:
            self._open_recovery_entry(entry)
        elif prompt.clickedButton()==remove and QMessageBox.question(self,'Excluir recuperação',
                'Excluir esta cópia automática? A mídia e o arquivo original serão preservados.',
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes:
            try:delete_recovery(entry[1])
            except (OSError,ValueError) as exc:
                QMessageBox.warning(self,'Excluir recuperação',str(exc))

    def _request_recovery(self):
        timer=getattr(self,'_recovery_debounce',None)
        if timer is not None and not self._closing and not timer.isActive():
            timer.start(650)

    def _remember_recovery_origin(self):
        path=self.project.path
        try:stamp=Path(path).stat().st_mtime_ns if path else None
        except OSError:stamp=None
        self._recovery_origin=(path,stamp)

    def _recovery_job(self):
        if (self.project==self._recovery_state or
                not (self.project.path or self.project.clips or self.project.media or
                     self.project.markers or self.project.narration_scripts or self.history or
                     self._recovery_state is not None)):
            return None
        if self._recovery_origin[0]!=self.project.path:
            self._remember_recovery_origin()
        path,stamp=self._recovery_origin
        previous=self._recovery_state or (self.history[-1] if self.history else None)
        return self._copy_edit_state(previous),path,stamp,self._project_io_lock,recovery_file(path,self._recovery_id)

    def _flush_project_recovery(self):
        self._recovery_debounce.stop()
        self.timeline.view.cancel_drag()
        if not self._recovery_pool.waitForDone(4000):
            self.statusBar().showMessage('A recuperação automática ainda está sendo gravada.')
            return False
        self._recovery_serial+=1
        try:
            job=self._recovery_job()
            if job and write_autosave_snapshot(*job):
                self._recovery_state=job[0]
            return True
        except OSError as exc:
            self.statusBar().showMessage(f'Falha ao guardar recuperação: {exc}')
            return False

    def _autosave(self):
        if self._closing or self._autosave_task is not None or self.timeline.view._drag is not None:
            return
        try:
            job=self._recovery_job()
        except OSError as exc:
            self.statusBar().showMessage(f'Autosave não iniciado: {exc}')
            return
        if job is None:
            return
        session=self._recovery_id
        serial=self._recovery_serial
        task=Task(write_autosave_snapshot,*job)
        self._autosave_task=task
        def saved(destination):
            if (destination is not None and session==self._recovery_id and serial==self._recovery_serial and
                    self.project.path==job[1] and destination.is_file()):
                self._recovery_state=job[0]
        task.signals.success.connect(saved)
        task.signals.error.connect(
            lambda message:self.statusBar().showMessage('Falha no autosave: '+message))

        def finished():
            if self._autosave_task is task:
                self._autosave_task=None
                if self.project!=job[0]:
                    self._request_recovery()

        task.signals.finished.connect(finished)
        self._recovery_pool.start(task)

    def closeEvent(self,event):
        if not self._flush_project_recovery() and QMessageBox.question(self,'Recuperação indisponível',
                'A última edição ainda não foi gravada. Fechar mesmo assim?',
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
            self._request_recovery()
            event.ignore()
            return
        self._save_ui_state()
        self.narration_panel.save_preferences()
        self._closing=True
        self.autosave.stop()
        self._frame_debounce.stop()
        self.timeline.view._visual_timer.stop()
        if self.workers:
            for task in tuple(self.workers):
                task.control.cancel()
            # Inclui prévias interativas e processos de IA; não deixa filhos
            # FFmpeg/llama/Parakeet órfãos ao sair.
            QThreadPool.globalInstance().waitForDone(4000)
        try:
            from berofel.services.qwen3_tts_local import stop_local_worker
            stop_local_worker()
        except Exception:
            pass
        for module_name, stop_name in (
            ('berofel.services.qwen3_native_tts','stop_native_worker'),
            ('berofel.services.qwen3_purec_tts','stop_purec_worker'),
        ):
            try:
                module=__import__(module_name,fromlist=[stop_name])
                getattr(module,stop_name)()
            except Exception:
                pass
        self.stop_playback(wait_for_cleanup=True)
        self.timeline.view.visual_cache.close()
        for p in self._preview_files:
            try:Path(p).unlink(missing_ok=True)
            except OSError:pass
        super().closeEvent(event)
