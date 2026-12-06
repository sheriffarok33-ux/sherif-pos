# Build from the project root with PyInstaller and the app dependencies installed.
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules
root = Path(SPECPATH).parent
stream_data, stream_bins, stream_hidden = collect_all('streamlit')
quarantine = (root / 'POS_NO_NEED').resolve()
def is_quarantined(path):
    try:
        path.resolve().relative_to(quarantine)
        return True
    except ValueError:
        return False
app_files = [(str(p), '.') for p in root.glob('*.py') if p.stem.isidentifier() and not is_quarantined(p)]
app_files += [(str(p), 'views') for p in (root / 'views').glob('*.py') if p.stem.isidentifier() and not is_quarantined(p)]
app_files += [(str(root / 'APP_VERSION.json'), '.')]
for p in root.glob('*.jpg'): app_files.append((str(p), '.'))
view_modules = ['views.' + p.stem for p in (root / 'views').glob('*.py') if p.stem != '__init__']
a = Analysis([str(root / 'tools/sherif_launcher.py')], pathex=[str(root), str(root / 'tools'), str(root / 'build/app_deps')],
             binaries=stream_bins, datas=stream_data + app_files,
             hiddenimports=stream_hidden + ['main'] + view_modules + collect_submodules('num2words'),
             excludes=['pytest', 'IPython', 'matplotlib', 'tkinter'], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='pos', console=False)
