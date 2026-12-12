import unittest, numpy as np
from berofel.services.voice_intelligence import bvi33 as b
from berofel.services.voice_intelligence.bvi32.core import Segment, Region, Frames
SR=b.SR

def tone(hz, seconds=1.2, amp=.15):
    t=np.arange(round(seconds*SR))/SR
    return (amp*np.sin(2*np.pi*hz*t)).astype(np.float32)

def profile(hz, style='neutral', comparable=False):
    x=tone(hz,2.)
    return b.calibrate_voice(x,speaker='A',backend='int8',model_key='m',reference_key='r',speech_regions=[(0,len(x))],style=style,comparable=comparable)

def fixture():
    rng=np.random.default_rng(40);n=3*SR;t=np.arange(n)/SR
    clean=np.zeros(n,np.float32);ix=(t>=.5)&(t<2.8)
    env=np.clip((2.8-t[ix])/1.0,.03,1)*.16
    clean[ix]=(env*(np.sin(2*np.pi*85*t[ix])+.25*np.sin(2*np.pi*170*t[ix]))).astype(np.float32)
    noise=rng.normal(0,.006,n).astype(np.float32);x=clean+noise
    return clean,x,[Segment(0,n,'A','neutral',None,0,n,'c')],[Region(0,int(.4*SR))],[b.Word(int(.5*SR),int(2.8*SR),'fala')]

class TestBVI33(unittest.TestCase):
    def test_pitch_range(self):
        for hz in [45,55,85,150,260,420]:
            with self.subTest(hz=hz):self.assertAlmostEqual(np.median(b.pitch_probe(tone(hz))['f0_hz']),hz,delta=1.)
    def test_silence_unknown(self):self.assertEqual(b.pitch_probe(np.zeros(SR,np.float32))['f0_hz'],[])
    def test_noise_not_pitch(self):
        x=np.random.default_rng(9).normal(0,.05,SR).astype(np.float32);self.assertEqual(b.pitch_probe(x)['f0_hz'],[])
    def test_registers(self):
        for hz,label in [(55,'grave'),(150,'media'),(260,'aguda')]:self.assertEqual(profile(hz)['register'],label)
    def test_equal_amplitude(self):
        self.assertAlmostEqual(float(np.mean(tone(55)**2)),float(np.mean(tone(260)**2)),places=6)
    def test_individual_caps(self):self.assertLess(b.parameters(profile(55))['speech_cap_db'],b.parameters(profile(260))['speech_cap_db'])
    def test_uncertain_caps(self):self.assertLess(b.parameters(None)['speech_cap_db'],b.parameters(profile(260))['speech_cap_db'])
    def test_tail_reject_cut(self):
        x=tone(85);y=x.copy();y[-3000:]=0;self.assertFalse(b.tail_guard(x,y,[(len(x)-6000,len(x))])['ok'])
    def test_tail_reject_fade(self):
        x=tone(85);y=x.copy();y[-6000:]*=np.linspace(1,.1,6000);self.assertFalse(b.tail_guard(x,y,[(len(x)-6000,len(x))])['ok'])
    def test_tail_identity(self):
        x=tone(85);self.assertTrue(b.tail_guard(x,x,[(0,len(x))])['ok'])
    def test_tail_length(self):
        x=tone(85);self.assertFalse(b.tail_guard(x,x[:-1],[])['ok'])
    def test_content_suffix(self):self.assertEqual(b.content_gate('a voz termina aqui','a voz termina aqui','a voz termina')['status'],'reject_candidate')
    def test_content_raw(self):self.assertEqual(b.content_gate('a voz termina aqui','a voz termina','a voz termina')['status'],'review_raw')
    def test_content_unknown(self):self.assertEqual(b.content_gate('a voz termina aqui',None,None)['status'],'review')
    def test_content_match(self):self.assertEqual(b.content_gate('Olá, tudo bem?','Olá tudo bem','Olá tudo bem')['status'],'asr_no_new_divergence')
    def test_process_noise(self):
        clean,x,s,r,w=fixture();z=b.process(x,s,r,words=w,profiles=[profile(85)],backend='int8',model_key='m')
        self.assertEqual(len(z.audio),len(x));self.assertEqual(z.report['operations'][0]['status'],'applied');self.assertTrue(z.report['cumulative_tail_guard']['ok']);self.assertGreater(z.report['operations'][0]['quiet_reduction_db'],1)
        sl=slice(SR,2*SR);self.assertLess(np.mean((z.audio[sl]-clean[sl])**2),np.mean((x[sl]-clean[sl])**2))
    def test_no_noise_evidence(self):
        _,x,s,_,w=fixture();z=b.process(x,s,[],words=w,backend='int8',model_key='m',config=b.Config(eq=False,compress=False));self.assertTrue(np.array_equal(z.audio,x));self.assertEqual(z.report['noise_profile'],'insufficient_verified_noise')
    def test_digital_zero(self):
        _,x,s,r,w=fixture();x[:SR//2]=0;z=b.process(x,s,r,words=w,backend='int8',model_key='m',config=b.Config(eq=False,compress=False));self.assertEqual(z.report['noise_profile'],'insufficient_verified_noise')
    def test_fake_region(self):
        _,x,s,r,w=fixture();with_error=[Segment(0,len(x),'A','neutral',None,SR,len(x),'c')]
        with self.assertRaises(ValueError):b.process(x,with_error,r,backend='int8',model_key='m')
    def test_wrong_backend(self):
        _,x,s,r,w=fixture();z=b.process(x,s,r,words=w,profiles=[profile(260)],backend='mixed',model_key='m');self.assertIsNone(z.report['profiles'][0]['register'])
    def test_mixed_styles(self):
        x=np.r_[tone(85,1.5),tone(260,1.5)];n=len(x)//2;s=[Segment(0,n,'A','joy'),Segment(n,len(x),'A','sadness')];p=[profile(85,'joy',True),profile(260,'sadness',True)];z=b.process(x,s,profiles=p,backend='int8',model_key='m');self.assertEqual([a['register'] for a in z.report['profiles']],['grave','aguda']);self.assertEqual(len(z.audio),len(x))
    def test_cancel(self):
        with self.assertRaises(InterruptedError):b.process(tone(85),backend='int8',model_key='m',cancel=lambda:True)
    def test_duration(self):
        x=tone(85);z=b.process(x,backend='int8',model_key='m',config=b.Config(max_seconds=.1));self.assertEqual(z.report['status'],'review');self.assertTrue(np.array_equal(z.audio,x))
    def test_nonfinite(self):
        with self.assertRaises(ValueError):b.process(np.array([np.nan]),backend='int8',model_key='m')
    def test_no_mutation(self):
        _,x,s,r,w=fixture();copy=x.copy();b.process(x,s,r,words=w,backend='int8',model_key='m');np.testing.assert_array_equal(x,copy)
    def test_smoothed_floor(self):
        g=np.array([[.2,.2,.2],[.9,.9,.9]],np.float32);floor=np.array([[.2],[.9]],np.float32);self.assertTrue(np.all(b._smooth(g,floor)[1]>=.9-1e-7))

    def test_click_repair(self):
        x=tone(85);y=x.copy();i=5000;y[i]+=.55
        self.assertIn(i,[a['sample'] for a in b.inspect_clicks(y)])
        z,r=b.repair_introduced_clicks(x,y,same_sample_mapping=True);self.assertIn(i,r['repaired_samples']);self.assertAlmostEqual(float(z[i]),float(x[i]),places=6)
    def test_click_no_mapping(self):
        x=tone(85);y=x.copy();y[5000]+=.55;z,r=b.repair_introduced_clicks(x,y);np.testing.assert_array_equal(z,y);self.assertEqual(r['status'],'review')
    def test_click_natural_preserved(self):
        x=tone(85);x[5000]+=.55;z,r=b.repair_introduced_clicks(x,x,same_sample_mapping=True);np.testing.assert_array_equal(z,x)
    def test_duplicate_profile(self):
        p=profile(85);x=tone(85)
        with self.assertRaises(ValueError):b.process(x,profiles=[p,p],backend='int8',model_key='m')
    def test_suffix_not_full_content(self):self.assertEqual(b.content_gate('uma boa voz termina aqui','outra boa voz termina aqui','outra boa voz termina aqui')['status'],'review')

if __name__=='__main__':unittest.main(verbosity=2)
