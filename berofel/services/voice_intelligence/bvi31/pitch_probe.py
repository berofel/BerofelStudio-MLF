"""Measured FFmpeg pitch capability, cached against executable bytes and probe version."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile

from . import pitch_render

PROBE_VERSION = "bvi31-pitch-waveform-v1"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def probe_pitch_capabilities(ffmpeg: str | Path, *, cache_dir: str | Path | None = None,
                             force: bool = False) -> dict:
    """Run the supplied +3/-3 st and static phrase probes on the actual binary."""
    executable = Path(ffmpeg).expanduser().resolve()
    if not executable.is_file():
        return {"dynamic": {"supported": False, "reason": "ffmpeg_missing"},
                "static_phrase": {"supported": False, "reason": "ffmpeg_missing"}}
    binary_hash = _sha256(executable)
    identity = hashlib.sha256(f"{binary_hash}:{PROBE_VERSION}".encode("ascii")).hexdigest()
    root = Path(cache_dir).expanduser() if cache_dir else _default_cache_dir()
    cache_file = root / f"pitch-{identity}.json"
    if not force:
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if (cached.get("schema") == PROBE_VERSION and
                    cached.get("executable_sha256") == binary_hash):
                return cached
        except (OSError, ValueError, TypeError):
            pass
    result = {"schema": PROBE_VERSION, "executable": str(executable),
              "executable_sha256": binary_hash,
              "dynamic": pitch_render.probe(str(executable)),
              "static_phrase": pitch_render.probe_static(str(executable))}
    try:
        root.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".bvi31-pitch-", suffix=".tmp", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, cache_file)
        finally:
            try: os.unlink(temporary)
            except FileNotFoundError: pass
    except OSError:
        # Capability detection remains usable when the cache is read-only.
        pass
    return result


def _default_cache_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "BFS" / "cache" / "bvi31"
    return Path.home() / ".cache" / "berofelstudio" / "bvi31"
