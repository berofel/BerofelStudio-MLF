import unittest, tempfile, dataclasses
from pathlib import Path
import numpy as np
from berofel.services.voice_intelligence import bvi34 as b

H=lambda s:b.sha(s.encode())
def vec(i=0,delta=0.):
    a=np.zeros(1024,np.float32);a[0]=1;a[i or 1]=delta
    return a.astype('<f4').tobytes()
def tone(f=100,t=1,a=.1):return (a*np.sin(2*np.pi*f*np.arange(round(t*b.SR))/b.SR)).astype(np.float32)
def scope():return b.Scope('v',*[H(str(i)) for i in range(9)],'int8','pt-BR','cli')
def trial(i,score=.8,**kw):
    args=dict(case=str(i),text_sha=H(str(i//2)),acting_sha=H('joy' if i//2 else 'neutral'),seed=i%2,split='heldout',output_sha=H(f'wav{i}-{score}'),identity=score,wer=0.,suffix_ok=True,speech_complete=True,emotion_preserved=True,clip_fraction=0.,wall_seconds=1.)
    args.update(kw);return b.Trial(**args)
def pairs(delta=.03):return [trial(i) for i in range(4)],[trial(i,.8+delta) for i in range(4)]
class Test(unittest.TestCase):
    def test_vector_validation(self):
        for v in (b'',bytes(4096),np.full(1024,np.nan,dtype='<f4').tobytes(),bytes(8192)):
            with self.assertRaises(ValueError):b.vector(v)
    def test_cosine(self):self.assertAlmostEqual(b.cosine(vec(),vec(1,1)),2**-.5)
    def test_scope(self):
        s=scope();self.assertNotEqual(s.id,dataclasses.replace(s,reference_set_sha=H('new')).id)
        self.assertNotEqual(s.id,dataclasses.replace(s,transport='http').id)
    def test_scope_invalid(self):
        with self.assertRaises(ValueError):dataclasses.replace(scope(),encoder_sha='unknown')
    def test_pcm(self):
        for x in (np.zeros(8,np.int16),np.array([np.nan]),np.array([1.1]),np.zeros((1,2))):
            with self.assertRaises(ValueError):b.pcm(x)
    def test_reference_snr(self):
        rng=np.random.default_rng(1);q=(.003*rng.normal(size=b.SR)).astype(np.float32);x=np.r_[q,tone(100,8),q]
        r=b.reference_stats(x,[(b.SR,9*b.SR)],[(0,b.SR),(9*b.SR,10*b.SR)],verified_single_speaker=True)
        self.assertGreater(r['snr_proxy_db'],20);self.assertAlmostEqual(r['speech_fraction'],.8)
    def test_reference_digital_zero(self):
        x=np.r_[np.zeros(b.SR,np.float32),tone(t=8),np.zeros(b.SR,np.float32)]
        self.assertIsNone(b.reference_stats(x,[(b.SR,9*b.SR)],[(0,b.SR),(9*b.SR,10*b.SR)])['snr_proxy_db'])
    def test_overlap(self):
        with self.assertRaises(ValueError):b.reference_stats(tone(),[(0,1000)],[(500,1500)])
    def test_windows(self):
        x=tone(t=30);sp=[(i*b.SR,(i+2)*b.SR) for i in range(0,28,3)];w=b.windows(x,sp)
        self.assertTrue(w)
        for r in w:
            self.assertFalse(any(a<r['start']<c or a<r['end']<c for a,c in sp))
    def test_reference_rank(self):
        x=tone(t=8);r=b.reference_stats(x,[(0,len(x))],verified_single_speaker=True);q=dict(r,id='a');v=dict(r,id='b',clip_fraction=.001,snr_proxy_db=25.)
        self.assertEqual(b.rank_references([v,q])[0]['id'],'a');self.assertIn('noise',b.rank_references([v,q])[0]['missing'])
    def test_reference_unverified(self):
        x=tone(t=8);self.assertEqual(b.rank_references([dict(b.reference_stats(x,[(0,len(x))]),id='a')]),[])
    def test_original_only(self):self.assertEqual(list(b.enrollment_candidates(vec(),[])[0]),['approved_original'])
    def test_fusion(self):
        a=vec();r=[(str(i),vec(i,.1),.8) for i in (1,2,3)];out,rep=b.enrollment_candidates(a,r,min_anchor_similarity=.95,min_pair_similarity=.95)
        self.assertEqual(out['approved_original'],a);self.assertEqual(rep['status'],'candidates_only');self.assertIn('centroid_candidate',out);self.assertAlmostEqual(np.linalg.norm(b.vector(out['centroid_candidate'])),np.sqrt(1.01),places=6)
    def test_duplicate_refs(self):
        out,rep=b.enrollment_candidates(vec(),[(str(i),vec(1,.1),1.) for i in range(3)],min_anchor_similarity=.9,min_pair_similarity=.9)
        self.assertEqual(len(out),1);self.assertEqual(rep['n'],1)
    def test_inconsistent_refs(self):
        out,rep=b.enrollment_candidates(vec(),[(str(i),vec(i,.5),1.) for i in (1,2,3)],min_anchor_similarity=.8,min_pair_similarity=.95);self.assertEqual(rep['status'],'inconsistent_references');self.assertEqual(len(out),1)
    def test_emotion_bound(self):
        a=vec();d=np.zeros(1024,np.float32);d[2]=1;v,r=b.emotion_candidate(a,d.tobytes(),.35,cosine_floor=.99)
        self.assertGreaterEqual(r['geometry_cosine'],.99-1e-7);self.assertLess(r['effective_alpha'],.35);self.assertEqual(r['anchor_sha'],b.sha(a))
    def test_emotion_zero(self):self.assertEqual(b.emotion_candidate(vec(),vec(1,1),0,cosine_floor=.9)[0],vec())
    def test_icl(self):
        self.assertFalse(b.mode_available('icl',actual_probe_passed=True,transcript_reviewed=True,transcript_sha=H('text'),reference_sha=H('a'),codes_reference_sha=H('b')))
        self.assertTrue(b.mode_available('icl',actual_probe_passed=True,transcript_reviewed=True,transcript_sha=H('text'),reference_sha=H('a'),codes_reference_sha=H('a')))
        self.assertFalse(b.mode_available('xvector',actual_probe_passed=False))
    def test_spectrum_gain_invariance(self):
        x=tone(100);d=b.spectral_delta(b.features(x),b.features(x*.5));self.assertLess(d['band_rms_db'],.001);self.assertLess(d['mfcc_rms'],.001)
    def test_spectrum_difference(self):self.assertGreater(b.spectral_delta(b.features(tone(100)),b.features(tone(1000)))['band_rms_db'],10)
    def test_spectrum_silence(self):self.assertIsNone(b.features(np.zeros(b.SR,np.float32)))
    def test_lpc_resonances(self):
        # Synthetic source filtered by resonant all-pole sections, not actual human vowels.
        rng=np.random.default_rng(42);u=rng.normal(size=2400);x=u
        for hz,bw in ((550,100),(1600,140),(2500,180),(3500,200)):
            r=np.exp(-np.pi*bw/b.SR);p=2*r*np.cos(2*np.pi*hz/b.SR);z=np.zeros_like(x)
            for i in range(2,len(x)):z[i]=x[i]+p*z[i-1]-r*r*z[i-2]
            x=z
        x=(x/max(abs(x))*.5).astype(np.float32);f=b.formants(x,f0_hz=110)
        self.assertTrue(any(abs(v['hz']-1600)<250 for v in f),f)
    def test_lpc_reject(self):self.assertEqual(b.formants(tone(t=.05),f0_hz=0),[])
    def test_identity(self):self.assertGreater(b.identity_score(vec(3,.03),[vec(1,.05),vec(2,.04)]),.99)
    def test_identity_independence(self):
        with self.assertRaises(ValueError):b.identity_score(vec(),[vec(),vec(2,.1)])
    def test_calibrate(self):self.assertAlmostEqual(b.calibrate_tolerance([[.8,.81]]*6),.01)
    def test_calibrate_insufficient(self):
        with self.assertRaises(ValueError):b.calibrate_tolerance([[.8,.81]])
    def test_trials_pass(self):self.assertEqual(b.compare_trials(*pairs(),tolerance=.01)['status'],'eligible_for_listening')
    def test_trials_small_gain(self):self.assertEqual(b.compare_trials(*pairs(.001),tolerance=.01)['status'],'keep_baseline')
    def test_trials_regression(self):
        a,c=pairs();c[0]=trial(0,.75);self.assertEqual(b.compare_trials(a,c,tolerance=.01)['reason'],'identity_regression_in_case')
    def test_trials_content(self):
        a,c=pairs();c[0]=trial(0,.85,suffix_ok=False);self.assertEqual(b.compare_trials(a,c,tolerance=.01)['status'],'reject')
    def test_trials_unknown(self):
        a,c=pairs();c[0]=trial(0,.85,emotion_preserved=None);self.assertEqual(b.compare_trials(a,c,tolerance=.01)['status'],'review')
    def test_trials_mismatch(self):
        a,c=pairs();c[0]=trial(0,.85,seed=9);self.assertEqual(b.compare_trials(a,c,tolerance=.01)['status'],'review')
    def test_trials_leakage(self):
        a,c=pairs();a.append(trial(9,split='tune',text_sha=a[0].text_sha));c.append(trial(9,.83,split='tune',text_sha=a[0].text_sha));self.assertEqual(b.compare_trials(a,c,tolerance=.01)['reason'],'insufficient_independent_holdout')
    def test_word_error(self):self.assertFalse(b.word_error('Hoje tudo vai melhorar','hoje tudo vai')['suffix_ok']);self.assertIsNone(b.word_error('a',''))
    def guard(self,x,y,**kwargs):
        args=dict(expected='fim da frase',raw_asr='fim da frase',final_asr='fim da frase',raw_embedding=vec(3,.1),final_embedding=vec(4,.1),heldout=[vec(1,.1),vec(2,.1)],tolerance=.005,tail_spans=[(len(x)//2,len(x))],mapping_verified=True)
        args.update(kwargs);return b.dsp_guard(x,y,**args)
    def test_guard_same(self):
        x=tone();self.assertEqual(self.guard(x,x.copy())['status'],'unchanged')
    def test_guard_gain(self):
        x=tone();self.assertEqual(self.guard(x,x*.5)['status'],'no_measured_regression')
    def test_guard_tail(self):
        x=tone();y=x.copy();y[len(y)//2:]*=.1;self.assertEqual(self.guard(x,y)['reason'],'tail_attenuation')
    def test_guard_identity(self):
        x=tone();self.assertEqual(self.guard(x,x*.9,final_embedding=vec(2,1))['reason'],'output_identity_loss')
    def test_guard_unknown(self):
        x=tone();self.assertEqual(self.guard(x,x*.9,raw_embedding=None)['status'],'review')
    def test_guard_mapping(self):
        x=tone();self.assertEqual(self.guard(x,x[:-1])['status'],'reject')
    def test_guard_asr(self):
        x=tone();self.assertEqual(self.guard(x,x*.9,final_asr='fim da')['reason'],'new_asr_divergence')
    def test_record(self):
        s=scope();r=b.approval_record(s,configuration={'mode':'icl'},comparison=b.compare_trials(*pairs(),tolerance=.01),audition_approved=True,evidence_hashes=[H(str(i)) for i in range(4)])
        self.assertTrue(b.usable_record(r,s));self.assertFalse(b.usable_record(r,dataclasses.replace(s,dsp_sha=H('different'))));r['configuration']['mode']='xvector';self.assertFalse(b.usable_record(r,s))
    def test_approval_required(self):
        with self.assertRaises(ValueError):b.approval_record(scope(),configuration={'mode':'icl'},comparison=b.compare_trials(*pairs(),tolerance=.01),audition_approved=False,evidence_hashes=[H(str(i)) for i in range(4)])
    def test_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'x.json';b.save_record(p,{'value':1});old=p.read_bytes()
            with self.assertRaises(FileExistsError):b.save_record(p,{'value':2})
            self.assertEqual(p.read_bytes(),old)
    def test_measure_trial_callbacks(self):
        x=tone();seen=[]
        def extract(a):
            seen.append(b.pcm_hash(a));self.assertFalse(a.flags.writeable);return vec(3,.03)
        r=b.measure_trial(x,case='one',expected_normalized='fala completa',acting_sha=H('a'),seed=2,split='heldout',wall_seconds=1,extract_output_embedding=extract,transcribe_normalized=lambda a:'fala completa',heldout=[vec(1,.1),vec(2,.1)])
        self.assertEqual(seen,[r.output_sha]);self.assertEqual(r.wer,0);self.assertIsNone(r.emotion_preserved)
    def test_measure_missing(self):
        r=b.measure_trial(tone(),case='one',expected_normalized='fala completa',acting_sha=H('a'),seed=2,split='heldout',wall_seconds=1,extract_output_embedding=None,transcribe_normalized=None,heldout=[])
        self.assertIsNone(r.identity);self.assertIsNone(r.wer)
    def test_paired_spectrum(self):
        x=tone();r=b.paired_spectral_report(x,x*.5,[(0,len(x),0,len(x),'same')]);self.assertLess(r['median_band_rms_db'],.001)
    def test_paired_bounds(self):
        x=tone();self.assertEqual(b.paired_spectral_report(x,x,[])['status'],'insufficient_spans')
        with self.assertRaises(ValueError):b.paired_spectral_report(x,x,[(0,len(x)+1,0,len(x),'bad')])
if __name__=='__main__':unittest.main()
