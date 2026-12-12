"""Original, deterministic procedural effects. Each export owns one new WAV."""
from pathlib import Path
import wave

import numpy as np

SR=48000


def synthesize(kind, duration, intensity, pitch, seed=317):
    if kind not in ('impact','whoosh','riser'):
        raise ValueError('Efeito sonoro desconhecido.')
    if not (.08<=duration<=8 and 0<=intensity<=1 and 35<=pitch<=1600):
        raise ValueError('Parâmetros do som fora da faixa.')
    t=np.arange(round(duration*SR),dtype=np.float64)/SR
    u=t/duration
    rng=np.random.default_rng(seed)
    raw=rng.standard_normal(t.shape)
    # Band-limit the noise with a real, bounded-size FIR convolution.
    x=np.arange(-28,29,dtype=np.float64)
    cutoff=min(9500.,pitch*11)/SR
    kernel=2*cutoff*np.sinc(2*cutoff*x)*np.hanning(len(x))
    noise=np.convolve(raw,kernel/kernel.sum(),mode='same')
    if kind=='impact':
        phase=2*np.pi*(pitch*t+pitch*.024*(1-np.exp(-t*18)))
        waveform=(.78*np.sin(phase)+.28*noise)*np.exp(-u*8)
    elif kind=='whoosh':
        waveform=(.69*noise+.13*np.sin(2*np.pi*pitch*(t-t*t/(3*duration))))*np.sin(np.pi*u)**1.6
    else:
        phase=2*np.pi*pitch*(t+1.35*t*t/duration)
        waveform=(.48*np.sin(phase)+.21*noise)*u**1.55
    envelope=np.minimum(1,t/.009)*np.minimum(1,(t[-1]-t)/.018)
    result=waveform*envelope
    peak=max(1.,float(np.max(np.abs(result))))
    return np.asarray(np.round(result/peak*intensity*.85*32767),dtype='<i2')


def write_sound(path,kind,duration,intensity,pitch):
    samples=synthesize(kind,duration,intensity,pitch)
    path=Path(path)
    stream=path.open('xb')
    try:
        with stream, wave.open(stream,'wb') as wav:
            wav.setparams((1,2,SR,0,'NONE','not compressed'))
            wav.writeframes(samples.tobytes())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return len(samples)/SR
