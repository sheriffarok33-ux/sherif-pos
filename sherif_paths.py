"""Application data locations: packaged installs use a separate writable directory."""
import os
from pathlib import Path

ROOT=Path(__file__).resolve().parent

def data_dir(root=None):
    value=os.environ.get('SHERIF_DATA_DIR')
    requested=Path(root).resolve() if root is not None else ROOT
    if value and (root is None or requested == ROOT):
        return Path(value).resolve()
    return requested

def local_db(root=None):
    """Return the bound database; use SHERIF naming for new installs and retain old files safely."""
    base=data_dir(root)
    marker=base/'local_database.txt'
    if marker.is_file():
        name=marker.read_text(encoding='utf-8').strip()
        if not name or Path(name).name != name or not name.endswith('.db'):
            raise ValueError('Invalid local database binding')
        return base/name
    sherif=base/'sherif_local.db'
    historic=base/'abu_zaid_local.db'
    if sherif.is_file():
        return sherif
    if historic.is_file():
        return historic
    return sherif


def reserve_company_db(company):
    import re, uuid
    name=re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(company)).strip(' .')[:60].strip(' .') or 'SHERIF'
    if name.upper() in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}:
        name='SHERIF_'+name
    for _ in range(5):
        path=data_dir()/(name+'_'+uuid.uuid4().hex[:12]+'_local.db')
        try:
            with path.open('xb'): pass
            return path
        except FileExistsError:
            continue
    raise RuntimeError('تعذر إنشاء اسم قاعدة بيانات فريد.')


def bind_company_db(path):
    marker=data_dir()/'local_database.txt'
    if marker.exists(): raise RuntimeError('يوجد ارتباط سابق بقاعدة بيانات.')
    with marker.open('x',encoding='utf-8') as f:
        f.write(path.name+'\n')


def auth_db():return data_dir()/'branch_auth.db'
def session_db():return data_dir()/'auth_sessions.db'
def backups():return data_dir()/'backups'
