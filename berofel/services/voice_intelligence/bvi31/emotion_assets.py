"""Fetch only reviewed upstream blobs; no invented vectors. Run on user's machine.
Git blob SHA1 pins exact upstream bytes, independently of branch movement. Local SHA256 also reported.
"""
import argparse, hashlib, json, os, struct, tempfile, urllib.request, math
from pathlib import Path
BLOBS={'joy':'4d7309484e301b2443f3ad4cc28ba3b2e90f74ec','sad':'eb5b4ae6584c6632ec224c4177650e1350b4dd44','ang':'3ab92ed9e40f9985803f8a24f01cdffc86621f60','fear':'9d6c351bdf2f8b5d9e5e7bd5f2972542986f51ef','surprise':'3b36866612b3decb6435ac7256ee3e63228cd3ec','disgust':'06c5c8dcb2e429253f85b54bb355b1357516bf9f'}
BASE='https://raw.githubusercontent.com/gabriele-mastrapasqua/qwen3-tts/main/presets/emovoice/'
def inspect(raw,token):
    if len(raw)!=4096 or hashlib.sha1(b'blob 4096\0'+raw).hexdigest()!=BLOBS[token]:raise ValueError('bytes/hash não correspondem ao ativo revisado: '+token)
    v=struct.unpack('<1024f',raw);norm=math.sqrt(sum(a*a for a in v))
    if not all(map(math.isfinite,v)) or abs(norm-1)>1e-4:raise ValueError('vetor inválido')
    return dict(token=token,bytes=len(raw),git_blob=BLOBS[token],sha256=hashlib.sha256(raw).hexdigest(),norm=norm,source=BASE+'dir_'+token+'.bin')
def atomic(path,raw):
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.bvi-');
    try:
        with os.fdopen(fd,'wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
def install(dest,local=None):
    dest=Path(dest);dest.mkdir(parents=True,exist_ok=True);records=[];pending=[]
    for token in BLOBS:
        name='dir_'+token+'.bin';p=dest/name
        if local:raw=(Path(local)/name).read_bytes()
        elif p.exists():raw=p.read_bytes()
        else:
            with urllib.request.urlopen(BASE+name,timeout=20) as r:raw=r.read(4097)
        records.append(inspect(raw,token));pending.append((p,raw))
    # Validate entire set before writing. Never overwrite mismatching existing files.
    for p,raw in pending:
        if p.exists() and p.read_bytes()!=raw:raise ValueError('ativo existente diferente: '+str(p))
    for p,raw in pending:
        if not p.exists():atomic(p,raw)
    atomic(dest/'bvi31_assets.json',json.dumps(records,indent=2).encode());return records
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('dest');ap.add_argument('--local');a=ap.parse_args();print(json.dumps(install(a.dest,a.local),indent=2))
