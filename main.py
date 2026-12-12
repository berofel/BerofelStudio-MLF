"""Executar com .venv/Scripts/python main.py ou ABRIR_BEROFELSTUDIO.bat."""
import faulthandler
import sys
from pathlib import Path
from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication
from berofel.services.project_recovery import recovery_directory
from berofel.ui.window import MainWindow


def application_icon_path() -> Path:
    """Prefer the generated multi-resolution Windows icon for shell/taskbar."""
    brand_dir = Path(__file__).resolve().parent / 'assets' / 'brand'
    for name in ('berofel_studio.ico', 'berofel_studio_mark.svg'):
        candidate = brand_dir / name
        if candidate.is_file():
            return candidate
    return brand_dir / 'berofel_studio_mark.svg'


def main():
    try:
        directory=recovery_directory().parent/'logs'
        directory.mkdir(parents=True,exist_ok=True)
        path=directory/'studio-crash.log'
        mode='w' if path.exists() and path.stat().st_size>500_000 else 'a'
        crash_log=path.open(mode,encoding='utf-8')
    except OSError:
        return run_editor()
    with crash_log:
        faulthandler.enable(file=crash_log)
        try:
            return run_editor()
        finally:
            faulthandler.disable()


def run_editor():
    app = QApplication(sys.argv)
    app.setApplicationName('BerofelStudio')
    app.setOrganizationName('Berofel')
    icon = application_icon_path()
    if icon.is_file():
        app.setWindowIcon(QIcon(str(icon)))
    window = MainWindow()
    if icon.is_file():
        window.setWindowIcon(QIcon(str(icon)))
    window.show()
    QTimer.singleShot(0, window.offer_project_recovery)
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
