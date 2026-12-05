"""Read-only, offline-tolerant GitHub WORK_LOG refresh for the Windows app.
Local notes are preserved on the device and are never uploaded.
"""
from __future__ import annotations
import json, logging, os, re, threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

OWNER='sheriffarok33-ux'
REPOSITORY='sherif-pos'
MAX_LOG_BYTES=2*1024*1024
LOCAL_START='<!-- SHERIF_LOCAL_NOTES_START -->'
LOCAL_END='<!-- SHERIF_LOCAL_NOTES_END -->'
_LOCK=threading.Lock()
_STOP=threading.Event()
_THREAD=None
_LOG=logging.getLogger('sherif.work_log')

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise ValueError('GitHub work-log redirect rejected')

def _https_json(url,limit):
    req=Request(url,headers={'Accept':'application/vnd.github+json','User-Agent':'SHERIF-WORK-LOG','Cache-Control':'no-cache'})
    opener=build_opener(_NoRedirect())
    with opener.open(req,timeout=20) as response:
        if not response.geturl().startswith('https://api.github.com/'):
            raise ValueError('Unexpected work-log metadata host')
        data=response.read(limit+1)
    if len(data)>limit:raise ValueError('Work-log metadata is oversized')
    return json.loads(data.decode('utf-8'))

def _https_text(url,limit):
    req=Request(url,headers={'User-Agent':'SHERIF-WORK-LOG','Cache-Control':'no-cache'})
    opener=build_opener(_NoRedirect())
    with opener.open(req,timeout=45) as response:
        if not response.geturl().startswith('https://raw.githubusercontent.com/'):
            raise ValueError('Unexpected work-log content host')
        data=response.read(limit+1)
    if len(data)>limit:raise ValueError('WORK_LOG.md is oversized')
    return data.decode('utf-8-sig')

def _utc(value):
    if not isinstance(value,str):raise ValueError('Missing GitHub commit timestamp')
    result=datetime.fromisoformat(value.replace('Z','+00:00'))
    if result.tzinfo is None:raise ValueError('Invalid GitHub commit timestamp')
    return result.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')

def latest_remote_log():
    query=urlencode({'path':'WORK_LOG.md','per_page':'1'})
    commits=_https_json(f'https://api.github.com/repos/{OWNER}/{REPOSITORY}/commits?{query}',256*1024)
    if not isinstance(commits,list) or not commits:raise ValueError('WORK_LOG.md has no published revision')
    row=commits[0];sha=row.get('sha')
    if not isinstance(sha,str) or not re.fullmatch(r'[0-9a-f]{40}',sha):raise ValueError('Invalid work-log revision')
    date=_utc(((row.get('commit') or {}).get('committer') or {}).get('date'))
    body=_https_text(f'https://raw.githubusercontent.com/{OWNER}/{REPOSITORY}/{sha}/WORK_LOG.md',MAX_LOG_BYTES)
    if not body.lstrip().startswith('# WORK_LOG'):raise ValueError('Invalid published WORK_LOG.md')
    release=_https_json(f'https://api.github.com/repos/{OWNER}/{REPOSITORY}/releases/latest',256*1024)
    tag=release.get('tag_name') if isinstance(release,dict) else None
    version=tag[1:] if isinstance(tag,str) and tag.startswith('v') else tag
    if not isinstance(version,str) or not re.fullmatch(r'\d+\.\d+\.\d+',version):version='غير متاح'
    return {'sha':sha,'updated_at':date,'body':body,'published_version':version}

def _local_notes(existing,remote_body):
    if LOCAL_START in existing:
        tail=existing.split(LOCAL_START,1)[1]
        return tail.split(LOCAL_END,1)[0].strip()
    if existing.strip()==remote_body.strip():return ''
    return existing.strip()

def merge_work_log(remote_body,existing):
    notes=_local_notes(existing or '',remote_body)
    return (remote_body.rstrip()+'\n\n'+LOCAL_START+'\n## ملاحظات محلية غير مرفوعة\n'
            +notes+'\n'+LOCAL_END+'\n')

def _with_local_status(merged,updated_at,published,installed,sequence):
    seq=str(sequence) if sequence is not None else 'غير متاح'
    status=('- آخر تحديث للسجل: '+updated_at+'\n'
            '- أحدث إصدار منشور: '+published+'\n'
            '- الإصدار المثبت: '+installed+' (release_seq '+seq+')')
    return merged.rstrip()+'\n\n<!-- SHERIF_LOCAL_SYNC_STATUS -->\n## حالة النسخة المحلية\n'+status+'\n<!-- /SHERIF_LOCAL_SYNC_STATUS -->\n'

def _installed(root):
    try:
        value=json.loads((Path(root)/'APP_VERSION.json').read_text(encoding='utf-8-sig'))
        version=value.get('version','غير متاح');seq=value.get('release_seq')
        return str(version),seq if type(seq) is int else None
    except (OSError,ValueError,TypeError):return 'غير متاح',None

def _read_state(path):
    try:
        value=json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):return {}

def _atomic_json(path,value):
    data=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')
    tmp=path.with_name(path.name+'.tmp')
    with tmp.open('wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
    os.replace(tmp,path)

def _atomic_text(path,value):
    data=value.encode('utf-8')
    if len(data)>MAX_LOG_BYTES*2:raise ValueError('Merged WORK_LOG.md is oversized')
    tmp=path.with_name(path.name+'.tmp')
    with tmp.open('wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
    os.replace(tmp,path)

def sync_once(root):
    root=Path(root).resolve();log_path=root/'WORK_LOG.md';state_path=root/'.updates'/'work-log-sync.json'
    root.joinpath('.updates').mkdir(parents=True,exist_ok=True)
    with _LOCK:
        remote=latest_remote_log();state=_read_state(state_path)
        last_time=state.get('last_updated_at')
        if isinstance(last_time,str) and remote['updated_at']<last_time:
            return {'state':'kept_newer_local','updated_at':last_time}
        if remote['updated_at']==last_time and state.get('remote_sha') not in (None,remote['sha']):
            return {'state':'kept_same_timestamp_revision','updated_at':last_time}
        existing=log_path.read_text(encoding='utf-8-sig') if log_path.is_file() else ''
        merged=merge_work_log(remote['body'],existing)
        version,seq=_installed(root)
        merged=_with_local_status(merged,remote['updated_at'],remote['published_version'],version,seq)
        if not log_path.is_file() or merged!=existing:_atomic_text(log_path,merged)
        _atomic_json(state_path,{'remote_sha':remote['sha'],'last_updated_at':remote['updated_at'],
            'fetched_at':datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z'),
            'published_version':remote['published_version'],'installed_version':version,'installed_release_seq':seq})
        return {'state':'updated','updated_at':remote['updated_at'],'published_version':remote['published_version'],'installed_version':version}

def start_work_log_sync(root,interval_seconds=21600):
    """Start one non-blocking reader. Failures never replace the last good file."""
    global _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():return True
        _STOP.clear()
        def run():
            while not _STOP.is_set():
                delay=interval_seconds
                try:sync_once(root)
                except Exception as exc:
                    _LOG.warning('WORK_LOG refresh deferred (%s)',type(exc).__name__)
                    delay=300
                _STOP.wait(max(60,int(delay)))
        _THREAD=threading.Thread(target=run,name='sherif-work-log-refresh',daemon=True)
        _THREAD.start()
    return True

def stop_work_log_sync(timeout=2):
    _STOP.set();thread=_THREAD
    if thread is not None and thread is not threading.current_thread():thread.join(timeout=max(0,float(timeout)))
