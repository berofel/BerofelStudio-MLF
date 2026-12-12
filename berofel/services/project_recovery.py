"""Safe discovery and loading of project autosaves."""
from pathlib import Path
from contextlib import nullcontext
from hashlib import sha256
import json
import math
import os
import re

from berofel.core.project import Project


def recovery_directory() -> Path:
    override = os.environ.get('BEROFEL_RECOVERY_DIR')
    if override:
        return Path(override).expanduser().resolve()
    local = os.environ.get('LOCALAPPDATA')
    return (Path(local) / 'BFS' if local else Path.home() / '.berofelstudio') / 'recovery'


def recovery_file(project_path: str, draft_id: str) -> Path:
    key = (sha256(os.path.normcase(str(Path(project_path).resolve())).encode('utf-8')).hexdigest()
           if project_path else draft_id)
    if not re.fullmatch(r'[a-f0-9]{32,64}', key):
        raise ValueError('Identificador de recuperação inválido.')
    return recovery_directory() / (key + '.json')


def recovery_entries():
    entries = []
    for file in recovery_directory().glob('*.json'):
        if not re.fullmatch(r'[a-f0-9]{32,64}\.json', file.name) or file.is_symlink():
            continue
        try:
            with file.open(encoding='utf-8') as stream:
                prefix = stream.read(65536)
            # The metadata is the first field so listing does not load media timelines.
            marker = '{"recovery": '
            if not prefix.startswith(marker):
                continue
            info, _ = json.JSONDecoder().raw_decode(prefix, len(marker))
            if (isinstance(info, dict) and isinstance(info.get('name'), str)
                    and isinstance(info.get('source'), str)
                    and isinstance(info.get('duration'), (int, float))
                    and math.isfinite(info['duration']) and info['duration'] >= 0):
                entries.append((file.stat().st_mtime_ns, file, info))
        except (OSError, ValueError, OverflowError):
            continue
    return sorted(entries, reverse=True)


def delete_recovery(file: Path):
    if file.parent != recovery_directory() or not re.fullmatch(r'[a-f0-9]{32,64}\.json', file.name):
        raise ValueError('Arquivo fora da pasta de recuperação.')
    file.unlink(missing_ok=True)


def load_recovery(file: Path, info: dict) -> Project:
    project = Project.load(str(file))
    original = info.get('source')
    project.path = ''
    if original:
        try:
            if Path(original).stat().st_mtime_ns == info.get('mtime_ns'):
                project.path = original
        except OSError:
            pass
    return project


def autosave_path(project_path: str | Path) -> Path:
    path = Path(project_path)
    return path.with_name(path.name + '.autosave')


def newer_autosave_project(project_path: str | Path) -> tuple[Path | None, Project | None]:
    """Validate and load a recovery point once for the open-project flow."""
    original = Path(project_path)
    backup = autosave_path(original)
    try:
        if not original.is_file() or not backup.is_file():
            return None,None
        if backup.stat().st_mtime_ns <= original.stat().st_mtime_ns:
            return None,None
        if original.read_bytes() == backup.read_bytes():
            return None,None
        # Only offer a recovery point that the current project loader can
        # actually reopen. A truncated/newer autosave must not block the
        # user's valid canonical project from opening.
        project=Project.load(str(backup))
        project.path=str(original.resolve())
    except Exception:
        return None,None
    return backup,project


def newer_autosave(project_path: str | Path) -> Path | None:
    """Return a useful autosave only when it is newer and differs from disk."""
    return newer_autosave_project(project_path)[0]


def load_project(project_path: str | Path, recover: bool = False) -> Project:
    """Load the selected snapshot while keeping Save pointed at the source."""
    original = Path(project_path).resolve()
    project=(newer_autosave_project(original)[1] if recover else None)
    if project is None:
        project=Project.load(str(original))
    project.path = str(original)
    return project


def write_autosave_snapshot(project_snapshot: Project, project_path: str | Path,
                            expected_mtime_ns: int | None = None,
                            io_lock=None, destination: Path | None = None) -> Path | None:
    """Atomically save a detached snapshot next to the canonical project."""
    original = Path(project_path).resolve() if project_path else None
    central = destination is not None
    if destination is None:
        destination = autosave_path(original)
    with io_lock if io_lock is not None else nullcontext():
        if not central and original is not None and expected_mtime_ns is not None:
            try:
                if original.stat().st_mtime_ns != expected_mtime_ns:
                    return None
            except OSError:
                return None
        snapshot_path = project_snapshot.path
        try:
            info = ({'name': project_snapshot.name, 'source': str(original) if original else '',
                     'mtime_ns': expected_mtime_ns, 'duration': project_snapshot.duration}
                    if central else None)
            project_snapshot.save(str(destination), recovery=info)
        finally:
            project_snapshot.path = snapshot_path
        return destination
