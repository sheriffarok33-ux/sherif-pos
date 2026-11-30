"""SHERIF Windows launcher for the bundled Streamlit application."""
import os
import socket
import sys
import traceback
from pathlib import Path

ROOT = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[1]
BUNDLE = Path(getattr(sys, '_MEIPASS', ROOT))

def main():
    if not os.environ.get('SHERIF_DATA_DIR'):
        binding = ROOT / 'SHERIF_DATA_DIR.txt'
        if binding.exists():
            target = Path(binding.read_text(encoding='utf-8-sig').strip())
            if not target.is_absolute() or not target.is_dir():
                raise ValueError('Configured SHERIF data directory is unavailable')
            os.environ['SHERIF_DATA_DIR'] = str(target.resolve())
        else:
            os.environ['SHERIF_DATA_DIR'] = str(Path(os.environ['LOCALAPPDATA']) / 'SHERIF' / 'data')
    data = Path(os.environ['SHERIF_DATA_DIR'])
    data.mkdir(parents=True, exist_ok=True)
    os.chdir(data)
    for stream in ('stdout', 'stderr'):
        if getattr(sys, stream, None) is None:
            setattr(sys, stream, open(os.devnull, 'w', encoding='utf-8'))
    import msvcrt
    state = ROOT / '.updates'
    state.mkdir(exist_ok=True)
    lock = (state / 'launcher.lock').open('a+b')
    lock.seek(0)
    if not lock.read(1):
        lock.write(b'0'); lock.flush()
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        from desktop_shell import restore_existing
        restore_existing(ROOT)
        return
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    import central_updater as engine
    engine.atomic_json(state / 'launcher-address.json', {'root': str(ROOT), 'port': port, 'pid': os.getpid()})
    from streamlit.web import bootstrap
    flags = {'server.address': '127.0.0.1', 'server.port': port, 'server.headless': True,
             'server.fileWatcherType': 'none', 'browser.gatherUsageStats': False,
             'global.developmentMode': False}
    if os.environ.get('SHERIF_TEST_NO_BROWSER') != '1':
        from desktop_shell import DesktopShell
        shell = DesktopShell(ROOT, port, engine)
        shell.start()
    bootstrap.load_config_options(flags)
    bootstrap.run(str(BUNDLE / 'main.py'), False, [], flags)

if __name__ == '__main__':
    try:
        main()
    except Exception:
        folder = ROOT / '.updates'
        folder.mkdir(exist_ok=True)
        (folder / 'launcher-error.log').write_text(traceback.format_exc(), encoding='utf-8')
        raise
