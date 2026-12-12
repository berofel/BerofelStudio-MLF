import subprocess
import tempfile
from pathlib import Path
import unittest

from PIL import Image

from berofel.core.project import Clip,Project
from berofel.services.caption_reveal import _letter_boundaries
from berofel.services.export_multitrack import export_project,render_frame
from berofel.services.ffmpeg import ffmpeg_path


class CaptionRevealTests(unittest.TestCase):
    def test_keeps_accent_and_emoji_sequences_together(self):
        words=['Á','👩‍💻','🇧🇷']
        joined=''.join(words)
        bounds=_letter_boundaries(joined)
        self.assertEqual([joined[start:end] for start,end in zip([0,*bounds],bounds)],words)

    def test_portrait_preview_and_export_reveal_the_same_words(self):
        project=Project(width=180,height=320,fps=24)
        project.add_clip(Clip('',0,2,track_id=project.tracks[0].id,kind='text',
                              text='Olá, edição\ncom ação',font_size=26,include_audio=False,
                              caption_reveal='word',caption_reveal_seconds=.9))
        def white(path):
            with Image.open(path) as image:
                return sum(min(pixel)>190 for pixel in image.convert('RGB').getdata())
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            early=root/'early.png'
            late=root/'late.png'
            render_frame(project,0,str(early))
            render_frame(project,1.2,str(late))
            self.assertGreater(white(early),10)
            self.assertGreater(white(late),2*white(early))
            output=root/'caption.mp4'
            export_project(project,str(output))
            for at,sample in ((0,early),(1.2,late)):
                frame=root/f'export_{at}.png'
                subprocess.run([ffmpeg_path(),'-loglevel','error','-ss',str(at),
                    '-i',str(output),'-frames:v','1',str(frame)],check=True,timeout=30)
                self.assertAlmostEqual(white(frame),white(sample),delta=white(sample)*.2)
