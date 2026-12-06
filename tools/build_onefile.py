"""Build an experimental local-only candidate; never package live DB/config."""
from concurrent.futures import ThreadPoolExecutor,as_completed
from pathlib import Path
from setuptools import Extension
import ast,hashlib,json,os,shutil,subprocess,sys,sysconfig
ROOT=Path(__file__).resolve().parents[1]
QUARANTINE=(ROOT/'POS_NO_NEED').resolve()
def is_quarantined(path):
 try: Path(path).resolve().relative_to(QUARANTINE); return True
 except ValueError: return False
STAGE=Path(os.environ.get('SHERIF_BUILD_STAGE', str(ROOT/'_TEMP_TESTS'/'sherif_build_20261119')))
METADATA=Path(os.environ.get('SHERIF_BUILD_METADATA',str(ROOT/'APP_VERSION.json'))).resolve()
DIST=Path(os.environ.get('SHERIF_BUILD_DIST',str(STAGE/'frozen'))).resolve()
if METADATA.name!='APP_VERSION.json' or not METADATA.is_file():raise ValueError('A valid APP_VERSION.json build input is required')
TOOL=Path(os.environ.get('SHERIF_BUILD_TOOL_ROOT',sysconfig.get_path('purelib'))).resolve()
worker_path=Path(os.environ['SHERIF_WORKER_EXE']).resolve() if os.environ.get('SHERIF_WORKER_EXE') else None
worker_manifest=None
if worker_path and worker_path.is_file():
 worker_data=worker_path.read_bytes()
 if not worker_data.startswith(b'MZ'):raise ValueError('Update worker is not a Windows executable')
 version=json.loads(METADATA.read_text(encoding='utf-8-sig'))
 worker_manifest=STAGE/'update-worker-manifest.json'
 worker_manifest.parent.mkdir(parents=True,exist_ok=True)
 worker_manifest.write_text(json.dumps({'version':version['version'],'release_seq':version['release_seq'],'size':len(worker_data),'sha256':hashlib.sha256(worker_data).hexdigest()},separators=(',',':')),encoding='utf-8')
elif os.environ.get('SHERIF_REQUIRE_UPDATE_WORKER')=='1':
 raise ValueError('Official Windows build requires a worker EXE to embed')
from Cython.Build import cythonize
for sub in ('src','generated','compiled','logs','zig_cache','zig_local'):(STAGE/sub).mkdir(parents=True,exist_ok=True)
required=('main.py','central_updater.py','offline_store.py','views/pos.py','APP_VERSION.json')
missing = [name for name in required if not (ROOT / name).is_file()]
if missing:
 raise SystemExit('Missing required application sources; refusing incomplete build: ' + ', '.join(missing))
previous={} 
if (STAGE/'source_map.json').is_file(): previous={r['source']:r for r in json.loads((STAGE/'source_map.json').read_text(encoding='utf-8'))}
extensions=[]; reused=0; mapping=[]
for source in sorted(ROOT.glob('*.py'))+sorted((ROOT/'views').glob('*.py')):
 if is_quarantined(source): continue
 if not source.stem.isidentifier(): continue
 if source.name in {'sherif_admin_api.py','sherif_api_service.py','sherif_cloud_identity.py'}: continue
 relative=source.relative_to(ROOT).as_posix();raw=source.read_bytes();digest=hashlib.sha256(raw).hexdigest()
 module='.'.join(source.relative_to(ROOT).with_suffix('').parts);module='protected_main' if module=='main' else module
 target=STAGE/'compiled'/Path(*module.split('.')).with_suffix('.cp313-win_amd64.pyd');target.parent.mkdir(parents=True,exist_ok=True)
 if relative in previous and previous[relative]['sha256']==digest and target.is_file():reused+=1
 else:
  text=raw.decode('utf-8-sig').replace('\r\n','\n')
  if module=='protected_main':
   tree=ast.parse(text)
   if any(isinstance(n,ast.Global) for n in ast.walk(tree)):raise ValueError('main global needs review')
   fn=ast.FunctionDef(name='run',args=ast.arguments(posonlyargs=[],args=[],kwonlyargs=[],kw_defaults=[],defaults=[]),body=tree.body,decorator_list=[])
   text=ast.unparse(ast.fix_missing_locations(ast.Module(body=[fn],type_ignores=[])))+'\n'
  if module=='views.page_guard':
   needle='        if not path:return target\n'
   if needle not in text:raise ValueError('page guard anchor missing')
   text=text.replace(needle,needle+"        if Path(path).suffix.lower() == '.pyd':return target\n",1)
  p=STAGE/'src'/Path(*module.split('.')).with_suffix('.py');p.parent.mkdir(parents=True,exist_ok=True);p.write_text(text,encoding='utf-8');extensions.append(Extension(module,[str(p)]))
 mapping.append({'module':module,'source':relative,'sha256':digest})
print('source modules',len(mapping),'reused',reused,'compile',len(extensions),flush=True)
result=cythonize(extensions,build_dir=str(STAGE/'generated'),compiler_directives={'language_level':3,'binding':True,'embedsignature':True,'annotation_typing':False,'infer_types':False,'emit_code_comments':False},nthreads=0,quiet=True)
env=dict(os.environ,ZIG_GLOBAL_CACHE_DIR=str(STAGE/'zig_cache'),ZIG_LOCAL_CACHE_DIR=str(STAGE/'zig_local'))
def compile_one(ext):
 target=STAGE/'compiled'/Path(*ext.name.split('.')).with_suffix('.cp313-win_amd64.pyd');target.parent.mkdir(parents=True,exist_ok=True)
 cmd=[str(TOOL/'ziglang'/'zig.exe'),'cc','-target','x86_64-windows-gnu','-shared','-O1','-DMS_WIN64','-DNDEBUG','-I'+sysconfig.get_path('include'),str(ext.sources[0]),str(Path(sys.base_prefix)/'libs/python313.lib'),'-o',str(target)]
 with (STAGE/'logs'/(ext.name+'.log')).open('w',encoding='utf-8') as f:r=subprocess.run(cmd,stdout=f,stderr=subprocess.STDOUT,env=env)
 return ext.name,r.returncode
with ThreadPoolExecutor(max_workers=3) as pool:
 for task in as_completed([pool.submit(compile_one,e) for e in result]):
  name,code=task.result();print(name,code,flush=True)
  if code:raise RuntimeError('Compile failed: '+name)
(STAGE/'source_map.json').write_text(json.dumps(mapping,ensure_ascii=False,indent=2),encoding='utf-8')
launcher='''from pathlib import Path
import os, socket, sys, tempfile, threading, traceback
if os.environ.get('SHERIF_TEST_OFFLINE') == '1':
 _connect=socket.socket.connect
 _resolve=socket.getaddrinfo
 def _local_connect(sock,address):
  if isinstance(address,tuple) and address[0] not in ('127.0.0.1','::1','localhost'):
   raise OSError('Offline test: external connection blocked')
  return _connect(sock,address)
 def _local_resolve(host,*args,**kwargs):
  if host not in ('127.0.0.1','::1','localhost',None):
   raise OSError('Offline test: external DNS blocked')
  return _resolve(host,*args,**kwargs)
 socket.socket.connect=_local_connect
 socket.getaddrinfo=_local_resolve
ROOT=Path(sys.executable).resolve().parent
import hashlib
base=Path(os.environ['LOCALAPPDATA'])/'SHERIF'/'Installations'
identity=hashlib.sha256(os.path.normcase(str(ROOT)).encode('utf-8')).hexdigest()[:24]
data=base/identity
data.mkdir(parents=True,exist_ok=True)
os.environ['SHERIF_DATA_DIR']=str(data)
os.chdir(data)
sys.path.insert(0,str(Path(sys._MEIPASS)))
# Apply a verified staged update or recover an interrupted replacement before UI startup.
try:
 import central_updater as _sherif_updater
 _sherif_updater.provision_signed_update_worker(ROOT)
 if _sherif_updater.startup_update_handoff(ROOT):
  raise SystemExit(0)
except SystemExit:
 raise
except Exception:
 import logging
 logging.getLogger('sherif.updater').exception('Startup update handoff deferred')
try:
 from streamlit.web import bootstrap
 port=18777
 with socket.socket() as sock:
  sock.bind(('127.0.0.1',port))
 entrydir=Path(tempfile.mkdtemp(prefix='sherif_runtime_')); entry=entrydir/'entry.py'
 entry.write_text('import protected_main\\nprotected_main.run()\\n',encoding='utf-8')
 opts={'global.developmentMode':False,'server.address':'127.0.0.1','server.port':port,'server.headless':True,'server.fileWatcherType':'none','browser.gatherUsageStats':False}
 bootstrap.load_config_options(opts)
 nonce=os.environ.get('SHERIF_UPDATE_HEALTH_NONCE','')
 if len(nonce)==32 and all(ch in '0123456789abcdef' for ch in nonce):
  def _report_update_health():
   import json,time,urllib.request
   marker=ROOT/'.updates'/'sherif'/('health-'+nonce+'.json')
   for _ in range(40):
    try:
     with urllib.request.urlopen('http://127.0.0.1:18777/_stcore/health',timeout=1) as response:
      if response.status==200 and response.read(64)==b'ok':
       marker.parent.mkdir(parents=True,exist_ok=True)
       temp=marker.with_suffix('.tmp')
       release=json.loads((Path(sys._MEIPASS)/'APP_VERSION.json').read_text(encoding='utf-8-sig'))
       with temp.open('w',encoding='utf-8') as f:
        json.dump({'nonce':nonce,'state':'ready','pid':os.getpid(),'parent_pid':os.getppid(),'release_seq':release.get('release_seq'),'version':release.get('version')},f);f.flush();os.fsync(f.fileno())
       os.replace(temp,marker);return
    except (OSError,ValueError):pass
    time.sleep(1)
  threading.Thread(target=_report_update_health,name='sherif-update-health',daemon=True).start()
 import builtins, logging, webview
 webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER']=False
 close_state={'allowed':False,'closed':False}
 window_box={}
 def close_window():
  if close_state['closed']:return
  close_state['allowed']=True
  window_box['window'].destroy()
 builtins._abuzaid_close_desktop_window=close_window
 def request_close():
  if close_state['allowed']:return True
  try:
   import central_updater
   central_updater.request_program_exit(ROOT)
  except Exception:
   logging.getLogger('sherif.desktop').exception('Unable to close safely')
  # pywebview cancels a closing event when a handler returns False. Keep the
  # window visible until the guarded Streamlit shutdown calls close_window().
  return False
 # Streamlit runs in a worker thread; signal handlers can only be installed in
 # Python's main thread. The UI close event invokes the existing safe shutdown.
 bootstrap._set_up_signal_handler=lambda server:None
 def run_server():
  try:bootstrap.run(str(entry),False,[],opts)
  except Exception:
   logging.getLogger('sherif.desktop').exception('Local application failed')
   if 'window' in window_box:close_window()
 server_thread=threading.Thread(target=run_server,name='sherif-streamlit',daemon=False)
 server_thread.start()
 import urllib.request,time
 deadline=time.monotonic()+60
 while time.monotonic()<deadline:
  if not server_thread.is_alive():raise RuntimeError('SHERIF web service stopped during startup')
  try:
   with urllib.request.urlopen('http://127.0.0.1:'+str(port)+'/_stcore/health',timeout=1) as response:
    if response.status==200 and response.read(64)==b'ok':break
  except OSError:time.sleep(.25)
 else:raise RuntimeError('SHERIF web service did not become ready')
 window=webview.create_window('SHERIF','http://127.0.0.1:'+str(port),width=1280,height=800,min_size=(480,360))
 window_box['window']=window
 window.events.closing += request_close
 window.events.closed += lambda:close_state.update(closed=True)
 webview.start(gui='edgechromium',private_mode=False,storage_path=str(data/'webview'))
 server_thread.join()
except Exception:
 (data/'SHERIF-launch-error.log').write_text(traceback.format_exc(),encoding='utf-8')
 thread=locals().get('server_thread')
 if thread is not None and thread.is_alive():
  try:
   import central_updater
   central_updater.request_program_exit(ROOT)
   thread.join()
  except Exception:
   traceback.print_exc()
 raise
'''
(STAGE/'launcher.py').write_text(launcher,encoding='utf-8')
deps=Path(sysconfig.get_path('purelib'))
worker_datas=[]
if worker_path and worker_manifest:
 worker_datas=[(str(worker_path),'update-worker'),(str(worker_manifest),'update-worker')]
spec=f'''from PyInstaller.utils.hooks import collect_data_files,copy_metadata
from pathlib import Path
STAGE=Path({str(STAGE)!r})
ROOT=Path({str(ROOT)!r})
import sys
sys.path.insert(0,{str(deps)!r})
sys.path.insert(0,{str(ROOT/'_BUILD_DEPS'/'webview')!r})
binaries=[(str(p),str(p.parent.relative_to(STAGE/'compiled'))) for p in (STAGE/'compiled').rglob('*.pyd')]
a=Analysis([{str(STAGE/'launcher.py')!r}],pathex=[{str(deps)!r},{str(ROOT/'_BUILD_DEPS'/'webview')!r}],binaries=binaries,datas=[d for d in ([({str(METADATA)!r},'.')]+{worker_datas!r}+collect_data_files('streamlit')+copy_metadata('streamlit')+copy_metadata('altair')+collect_data_files('barcode')+copy_metadata('python-barcode')+collect_data_files('webview')+copy_metadata('pywebview')) if Path(d[0]).suffix.casefold() not in {'.py','.pyw','.pyx','.pyi'}],hiddenimports=['webview','webview.event','webview.platforms.winforms','webview.platforms.edgechromium','clr','clr_loader','pythonnet','bottle','proxy_tools','streamlit.web.bootstrap','streamlit.runtime.scriptrunner.magic_funcs','psycopg2.pool','cryptography.hazmat.primitives.asymmetric.ed25519','cryptography.hazmat.primitives.serialization','barcode.codex','barcode.charsets.code128','PIL.ImageFont','PIL.ImageDraw','sqlite3','ssl','msvcrt','pandas','numpy','openpyxl','qrcode','requests','bcrypt','reportlab'],excludes=['views','main','offline_store','branch_auth','auto_sync','Cython','Cython.Compiler','cython'],noarchive=False)
a.datas=[entry for entry in a.datas if not entry[0].casefold().endswith(('.py','.pyw','.pyx','.pyi'))]
pyz=PYZ(a.pure)
exe=EXE(pyz,a.scripts,a.binaries,a.datas,[],name='pos',debug=False,strip=False,upx=False,console=False)
'''
(STAGE/'SHERIF.spec').write_text(spec,encoding='utf-8')
with (STAGE/'pyinstaller.log').open('w',encoding='utf-8') as f:r=subprocess.run([sys.executable,'-m','PyInstaller','--noconfirm','--distpath',str(DIST),'--workpath',str(STAGE/'work'),str(STAGE/'SHERIF.spec')],stdout=f,stderr=subprocess.STDOUT)
if r.returncode:raise RuntimeError('PyInstaller failed; see pyinstaller.log')
out=DIST/'pos.exe'
if not out.is_file():raise RuntimeError('Onefile executable missing')
print('ONEFILE candidate:',out,flush=True)
