import unittest, tempfile, pathlib, hashlib, shutil
from dataclasses import replace
import numpy as np
from berofel.services.voice_intelligence.bvi3.director import plan,evidence,classify_act
from berofel.services.voice_intelligence.bvi3.acoustic import analyze,summary,baseline,prototype_distance
from berofel.services.voice_intelligence.bvi3.alignment import Word,align
from berofel.services.voice_intelligence.bvi3.conditioning import Profile,Job,schedule,request_for,bounded_vector,cache_vector,validate_asset
from berofel.services.voice_intelligence.bvi3.prosody import EditPlan, gain_envelope,append_missing_pause,join,continuity_gain,edit_plan
from berofel.services.voice_intelligence.bvi3.pipeline import process_raw,assemble
from berofel.services.voice_intelligence.bvi3.quality import classify,accept_retry,within_budget
from berofel.services.voice_intelligence.bvi3.render import pitch_dynamic
SR=24000

def tone(f=150,d=1):return (.1*np.sin(2*np.pi*f*np.arange(round(SR*d))/SR)).astype('f4')

class Director(unittest.TestCase):
 def test_negation(self):self.assertLess(evidence('Não estou feliz.')['joy'],evidence('Estou feliz.')['joy'])
 def test_contrast(self):self.assertGreater(evidence('Não gostei, mas estou feliz.')['joy'],1.)
 def test_disgust(self):self.assertEqual(plan('Que nojo, isso é nojento.')[0].emotion,'disgust')
 def test_euphoria_no_bang(self):self.assertEqual(plan('Finalmente conseguimos.')[0].style,'euphoria')
 def test_sarcasm(self):self.assertEqual(plan('Que maravilha, perdi tudo.')[0].style,'sarcasm')
 def test_act(self):self.assertEqual(classify_act('Quando você chegou?'),'wh_question');self.assertEqual(classify_act('Você pode fechar a porta?'),'request')
 def test_off(self):self.assertEqual(plan('Que alegria!',mode='off')[0].intensity,0)
 def test_manual(self):self.assertEqual(plan('Estou feliz.',overrides={0:{'emotion':'anger'}})[0].style,'anger')
 def test_offsets(self):
  s='  Olá.\n\nTudo bem?'; p=plan(s);self.assertTrue(all(s[x.start:x.end]==x.text for x in p));self.assertNotEqual(p[0].scene,p[1].scene)
 def test_invalid_spans(self):
  with self.assertRaises(ValueError):plan('abc',spans=[(0,2),(1,3)])
 def test_story(self):
  p=plan('Tudo estava tranquilo naquela noite. De repente, ouvi um barulho. Caminhei lentamente até a porta. Meu coração disparou. Era apenas meu gato.');self.assertEqual([s.style for s in p],['neutral','surprise','suspense','fear','relief'])

class Acoustic(unittest.TestCase):
 def test_f0(self):
  for f in (85,150,300):
   with self.subTest(f=f):self.assertAlmostEqual(summary(analyze(tone(f)))['f0_median'],f,delta=1)
 def test_silence(self):self.assertFalse(analyze(np.zeros(SR)).voiced.any())
 def test_noise(self):self.assertLess(analyze(np.random.default_rng(1).normal(0,.05,SR)).voiced.mean(),.05)
 def test_time(self):c=analyze(tone());self.assertEqual(len(c.time),100);self.assertAlmostEqual(c.time[1]-c.time[0],.01)
 def test_nan(self):
  with self.assertRaises(ValueError):analyze([np.nan])
 def test_baseline(self):self.assertEqual(baseline([{'wpm':120},{'wpm':130},{'wpm':100}])['wpm'],120);self.assertNotIn('wpm',baseline([{'wpm':130}]))
 def test_missing_prototype(self):self.assertIsNone(prototype_distance({'a':1},{'a':2},{'a':1},{'a':1}))

class Alignment(unittest.TestCase):
 def test_unique(self):
  a=align(['Eu','disse'],[Word('eu',.1,.3),Word('disse',.3,.8)],1);self.assertEqual(a['wer'],0);self.assertEqual(len(a['matches']),2)
 def test_repeat_ambiguity(self):self.assertEqual(align(['sim','sim'],[Word('sim',0,.5)],1)['matches'],{})
 def test_bad_time(self):self.assertFalse(align(['eu'],[Word('eu',0,3)],1)['timestamps_valid'])
 def test_empty(self):self.assertIsNone(align([],[],1)['wer'])
 def test_omission(self):a=align(['um','dois','tres','quatro'],[Word('um',0,.3),Word('quatro',.3,.8)],1);self.assertEqual(a['deletions'],2);self.assertEqual(classify(True,a,expected_count=4),'RETRY')

class Conditioning(unittest.TestCase):
 def setUp(self):self.x=np.zeros(1024,'f4');self.x[0]=1;self.d=np.roll(self.x,1);self.n=Profile('n','voice','neutral','neutral',0,'neutral.bin');self.e=Profile('e','voice','joy','generic',.18,'joy.bin')
 def test_bound(self):y,a,c=bounded_vector(self.x,self.d,.25,floor=.99);self.assertAlmostEqual(np.linalg.norm(y),1,places=6);self.assertGreaterEqual(c,.99);self.assertLess(a,.25)
 def test_zero(self):self.assertTrue(np.array_equal(bounded_vector(self.x,self.d,0)[0],self.x))
 def test_no_mutation(self):x=self.x.copy();bounded_vector(self.x,self.d,.2);np.testing.assert_array_equal(x,self.x)
 def test_asset(self):
  with tempfile.TemporaryDirectory() as d:
   p=pathlib.Path(d)/'a.bin';p.write_bytes(self.x.astype('<f4').tobytes());np.testing.assert_array_equal(validate_asset(p,expected_sha256=hashlib.sha256(p.read_bytes()).hexdigest()),self.x)
   with self.assertRaises(ValueError):validate_asset(p,expected_sha256='bad')
 def test_cache(self):
  with tempfile.TemporaryDirectory() as d:
   a=cache_vector(d,self.x,encoder_revision='hash1',model_revision='hash2');b=cache_vector(d,self.x,encoder_revision='hash1',model_revision='hash2');self.assertEqual(a,b);self.assertEqual(a.stat().st_size,4096)
 def test_groups(self):
  j=[Job(0,'a',self.n,self.e),Job(1,'b',self.n,self.n),Job(2,'c',self.n,self.e)];s=schedule(j,baseline_seconds=100,load_seconds=3);self.assertEqual(s['groups'],[[0,2],[1]])
 def test_budget(self):self.assertEqual(schedule([Job(0,'a',self.n,self.e)],baseline_seconds=10,load_seconds=3)['fallback_indices'],[0])
 def test_dependent(self):self.assertEqual(schedule([Job(0,'a',self.n,self.e,independent=False)],baseline_seconds=100,load_seconds=3)['fallback_indices'],[0])
 def test_voice_guard(self):
  with self.assertRaises(ValueError):schedule([Job(0,'a',self.n,replace(self.e,voice_id='other'))],baseline_seconds=100,load_seconds=3)
 def test_manual_intensity(self):self.assertAlmostEqual(request_for(plan('texto.',mode='manual',style='joy')[0])['strength'],.18)

class DSP(unittest.TestCase):
 def test_pause(self):x=np.r_[tone(d=.1),np.zeros(2400)];y,n=append_missing_pause(x,SR,250,next_head_samples=2400);self.assertEqual(n,1200);self.assertEqual(len(y),len(x)+1200)
 def test_join(self):x=np.r_[tone(d=.1),np.zeros(240)];y=np.r_[np.zeros(240),tone(d=.1)];z,n=join(x,y,SR,allow_overlap=True);self.assertEqual(n,240);self.assertEqual(len(z),len(x)+len(y)-n)
 def test_no_join_voiced(self):self.assertEqual(join(tone(),tone(),SR,allow_overlap=True)[1],0)
 def test_continuity(self):self.assertEqual(continuity_gain(-20,-18,2),0)
 def test_no_baseline(self):p=edit_plan(plan('texto.',mode='manual',style='euphoria')[0],analyze(tone()),duration=1);self.assertFalse(p.pitch_st.any());self.assertEqual(p.tempo,1)
 def test_gain(self):x=tone();p=EditPlan(np.array([0.,1.]),np.zeros(2),np.array([0.,2.]),1,0,[]);y,_=gain_envelope(x,SR,p);self.assertEqual(len(y),len(x));self.assertLessEqual(np.max(np.abs(y)),.13)
 def test_bypass(self):x=tone();p=process_raw(plan('texto.',mode='off')[0],x,SR,['texto']);np.testing.assert_array_equal(x,p.audio)
 def test_assembly(self):s=plan('Um. Dois.',mode='manual',style='suspense');p=[(z,process_raw(z,tone(),SR,[z.text])) for z in s];x,m=assemble(p,SR);self.assertEqual(m[0]['end_frame'],m[1]['start_frame']);self.assertEqual(m[-1]['end_frame'],len(x));self.assertEqual(len(x),len(p[0][1].audio)+len(p[1][1].audio)+sum(o['added_frames'] for o in m[0]['applied_operations'] if o['type']=='pause'))
 def test_ffmpeg(self):
  exe=shutil.which('ffmpeg')
  if not exe:self.skipTest('ffmpeg não instalado')
  x=tone(d=2);y,r=pitch_dynamic(x,SR,[(.2,1.04),(.8,1.)],exe);self.assertEqual(len(y),len(x));self.assertTrue(np.isfinite(y).all());
  if not r['applied']:self.skipTest('build não confirmou operação: '+r['reason'])
  self.assertFalse(np.array_equal(x,y))

class Quality(unittest.TestCase):
 def test_unknown(self):self.assertEqual(classify(True,None,expected_count=5),'REVIEW')
 def test_budget(self):self.assertFalse(within_budget(5,6,100));self.assertTrue(within_budget(5,5,100))
 def test_retry_selection(self):old={'wer':.5,'coverage':.5,'deletions':2,'insertions':0,'timestamps_valid':True};new={'wer':0.,'coverage':1.,'deletions':0,'insertions':0,'timestamps_valid':True};self.assertTrue(accept_retry(old,new,audio_valid=True,identity_same=True));self.assertFalse(accept_retry(old,new,audio_valid=True,identity_same=False))

class Calibration(unittest.TestCase):
 def test_template(self):
  from berofel.services.voice_intelligence.bvi3.calibration import contour_template,contour_residual
  cs=[analyze(tone()) for _ in range(3)];t=contour_template(cs);self.assertEqual(t['samples'],3);self.assertEqual(len(t['knots']),21);self.assertLess(np.max(np.abs(contour_residual(cs[0],t))),.01)
 def test_insufficient(self):
  from berofel.services.voice_intelligence.bvi3.calibration import contour_template
  self.assertIsNone(contour_template([analyze(tone())]))
