"""Windows launcher shell only; all business operations stay in their modules."""
import ctypes,hashlib,json,os,subprocess,sys,threading,time,urllib.request,webbrowser,types
from ctypes import wintypes as w
from pathlib import Path
RESTORE=0x8001
POWER=0x218
RESUME={7,18}

def host_class(root):return 'SherifPOSHost_'+hashlib.sha256(str(Path(root).resolve()).casefold().encode()).hexdigest()[:20]

def api():
 u=ctypes.WinDLL('user32',use_last_error=True);k=ctypes.WinDLL('kernel32',use_last_error=True)
 u.FindWindowW.argtypes=[w.LPCWSTR,w.LPCWSTR];u.FindWindowW.restype=w.HWND
 u.PostMessageW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM]
 u.DefWindowProcW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM];u.DefWindowProcW.restype=ctypes.c_ssize_t
 u.CreateWindowExW.argtypes=[w.DWORD,w.LPCWSTR,w.LPCWSTR,w.DWORD,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.HWND,w.HMENU,w.HINSTANCE,w.LPVOID];u.CreateWindowExW.restype=w.HWND
 u.GetWindowThreadProcessId.argtypes=[w.HWND,ctypes.POINTER(w.DWORD)]
 u.ShowWindow.argtypes=[w.HWND,ctypes.c_int];u.SetForegroundWindow.argtypes=[w.HWND]
 u.IsWindowVisible.argtypes=[w.HWND];u.DestroyWindow.argtypes=[w.HWND]
 u.MessageBoxW.argtypes=[w.HWND,w.LPCWSTR,w.LPCWSTR,w.UINT]
 u.GetForegroundWindow.restype=w.HWND
 u.GetMessageW.argtypes=[ctypes.POINTER(w.MSG),w.HWND,w.UINT,w.UINT]
 u.TranslateMessage.argtypes=[ctypes.POINTER(w.MSG)];u.DispatchMessageW.argtypes=[ctypes.POINTER(w.MSG)];u.DispatchMessageW.restype=ctypes.c_ssize_t
 k.GetModuleHandleW.argtypes=[w.LPCWSTR];k.GetModuleHandleW.restype=w.HMODULE
 return u,k

def restore_existing(root):
 u,_=api();hwnd=u.FindWindowW(host_class(root),None)
 if hwnd and u.PostMessageW(hwnd,RESTORE,0,0):return True
 # A previous launcher has no shell; do not create another application or tab.
 u.MessageBoxW(None,'برنامج SHERIF POS مفتوح بالفعل','SHERIF POS',0x40)
 return False

def browser_path():
 for base,rel in ((os.environ.get('ProgramFiles(x86)',''),'Microsoft/Edge/Application/msedge.exe'),(os.environ.get('ProgramFiles',''),'Microsoft/Edge/Application/msedge.exe'),(os.environ.get('ProgramFiles',''),'Google/Chrome/Application/chrome.exe'),(os.environ.get('LOCALAPPDATA',''),'Google/Chrome/Application/chrome.exe')):
  p=Path(base)/rel
  if base and p.is_file():return p
 return None

class DesktopShell:
 def __init__(self,root,port,engine,on_restore=None,on_resume=None):
  self.root=Path(root);self.port=int(port);self.engine=engine;self.browser=None
  self.wake=threading.Event();self.stop=threading.Event();self.ready=threading.Event()
  self.on_restore=on_restore;self.on_resume=on_resume;self.resumed_at=0;self.hwnd=None
  self.url='http://127.0.0.1:'+str(port)

 def record(self,state):
  try:self.engine.atomic_json(self.root/'.updates/desktop-shell.json',{'state':state,'pid':os.getpid(),'time':int(time.time())})
  except Exception:pass

 def show_browser(self):
  if self.on_restore:self.on_restore();return True
  if self.browser is not None and self.show_pid(self.browser.pid):return True
  u,_=api();u.MessageBoxW(None,'برنامج SHERIF POS مفتوح بالفعل','SHERIF POS',0x40)
  return False

 def show_pid(self,pid):
  u,_=api();found=[]
  callback=ctypes.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
  @callback
  def visit(hwnd,_):
   owner=w.DWORD();u.GetWindowThreadProcessId(hwnd,ctypes.byref(owner))
   if owner.value==pid and u.IsWindowVisible(hwnd):found.append(hwnd)
   return True
  u.EnumWindows.argtypes=[callback,w.LPARAM];u.EnumWindows(visit,0)
  if found:
   u.ShowWindow(found[0],9)
   if u.SetForegroundWindow(found[0]) or u.GetForegroundWindow()==found[0]:return True
  return False

 def launch_browser(self):
  deadline=time.monotonic()+60
  while not self.stop.is_set() and time.monotonic()<deadline:
   if self.healthy():break
   self.stop.wait(.5)
  else:self.record('local_server_start_failed');return
  browser=browser_path()
  if browser:
   try:
    previous=self.engine.read_json(self.root/'.updates/browser-window.json')
    pid=int(previous.get('pid',0))
    if previous.get('root')==str(self.root.resolve()) and previous.get('port')==self.port and self.browser_owner_matches(pid,browser) and self.show_pid(pid):
     self.browser=types.SimpleNamespace(pid=pid);self.record('browser_app_restored');return
   except (OSError,ValueError,TypeError):pass
   # Separate app window has a real taskbar entry, without a console owner.
   profile=Path(os.environ.get('LOCALAPPDATA',str(self.root/'.updates')))/'SHERIFPOS/Browser'/host_class(self.root)
   self.browser=subprocess.Popen([str(browser),'--app='+self.url,'--user-data-dir='+str(profile),'--no-first-run','--no-default-browser-check','--start-maximized'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True)
   self.engine.atomic_json(self.root/'.updates/browser-window.json',{'root':str(self.root.resolve()),'port':self.port,'pid':self.browser.pid})
   self.record('browser_app_started')
  else:webbrowser.open(self.url);self.record('default_browser_fallback')

 def browser_owner_matches(self,pid,browser):
  if pid<=0:return False
  k=ctypes.WinDLL('kernel32',use_last_error=True)
  k.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];k.OpenProcess.restype=w.HANDLE
  k.QueryFullProcessImageNameW.argtypes=[w.HANDLE,w.DWORD,w.LPWSTR,ctypes.POINTER(w.DWORD)]
  k.CloseHandle.argtypes=[w.HANDLE]
  handle=k.OpenProcess(0x1000,False,pid)
  if not handle:return False
  try:
   name=ctypes.create_unicode_buffer(32768);size=w.DWORD(len(name))
   return bool(k.QueryFullProcessImageNameW(handle,0,name,ctypes.byref(size))) and Path(name.value).resolve()==Path(browser).resolve()
  finally:k.CloseHandle(handle)

 def healthy(self):
  try:
   with urllib.request.urlopen(self.url+'/_stcore/health',timeout=2) as response:return response.status==200
  except Exception:return False

 def resume(self):
  self.resumed_at=time.monotonic();self.wake.set()

 def pulse_existing_services(self):
  if self.on_resume:self.on_resume();return
  # Reuse authenticated existing entry points; never recreate invoices/queues.
  sync=sys.modules.get('auto_sync');store=sys.modules.get('offline_store')
  token=getattr(store,'API_TOKEN',None)
  if sync is not None and token:
   try:sync.request_sync('resume',token=token)
   except Exception:self.record('resume_sync_request_failed')
  try:self.engine.check_and_stage(self.root)
  except Exception:self.record('resume_update_check_failed')

 def recover_local(self):
  if self.engine.quiescing():return
  try:
   from streamlit.runtime import Runtime
   runtime=Runtime.instance()
   if self.engine.recover_unexpected_runtime(self.root,runtime):return
   reason=self.engine.session_idle_reason(self.engine.installation_sessions(runtime),updating=True)
   if reason:self.record('local_recovery_blocked_'+reason);return
   if not self.engine._SCHEDULED:
    helper=self.engine.python_helper(self.root)
    if not helper:self.record('recovery_host_missing');return
    if not self.engine.schedule_after_exit(self.root,helper,'apply',restart=True,runtime_recovery=True):return
   if not self.engine.try_idle_shutdown(self.root,runtime,recovery=True):
    self.record('local_recovery_blocked_'+str(self.engine._STATUS.get('idle_blocked_by') or 'operation_running'))
  except Exception:self.record('local_recovery_safety_not_confirmed')

 def watch(self):
  previous=time.time();failures=0;started=time.monotonic()
  while not self.stop.wait(10):
   now=time.time()
   if now-previous>45:self.resume()
   previous=now
   if self.wake.is_set():
    self.wake.clear();self.record('resume_detected')
    threading.Thread(target=self.pulse_existing_services,name='sherif-resume-services',daemon=True).start()
   if time.monotonic()-max(started,self.resumed_at)<30:continue
   if self.healthy():failures=0;continue
   failures+=1
   if failures>=3:
    self.recover_local();failures=0

 def message_loop(self):
  u,k=api();proc=ctypes.WINFUNCTYPE(ctypes.c_ssize_t,w.HWND,w.UINT,w.WPARAM,w.LPARAM)
  class WC(ctypes.Structure):
   _fields_=[('style',w.UINT),('proc',proc),('cbClsExtra',ctypes.c_int),('cbWndExtra',ctypes.c_int),('instance',w.HINSTANCE),('icon',w.HICON),('cursor',w.HANDLE),('background',w.HBRUSH),('menu',w.LPCWSTR),('name',w.LPCWSTR)]
  @proc
  def handler(hwnd,msg,wp,lp):
   if msg==RESTORE:self.show_browser();return 0
   if msg==POWER and wp in RESUME:self.resume();return 1
   if msg==0x10:self.stop.set();u.DestroyWindow(hwnd);return 0
   if msg==2:u.PostQuitMessage(0);return 0
   return u.DefWindowProcW(hwnd,msg,wp,lp)
  self._handler=handler;instance=k.GetModuleHandleW(None);name=host_class(self.root)
  wc=WC();wc.proc=handler;wc.instance=instance;wc.name=name
  u.RegisterClassW.argtypes=[ctypes.POINTER(WC)];u.RegisterClassW(ctypes.byref(wc))
  # Hidden top-level window receives power broadcasts; never prevents sleep.
  self.hwnd=u.CreateWindowExW(0x80,name,'SHERIF POS',0,0,0,0,0,None,None,instance,None)
  self.ready.set()
  if not self.hwnd:self.record('desktop_host_window_failed');return
  msg=w.MSG()
  while u.GetMessageW(ctypes.byref(msg),None,0,0)>0:
   u.TranslateMessage(ctypes.byref(msg));u.DispatchMessageW(ctypes.byref(msg))

 def start(self):
  threading.Thread(target=self.message_loop,name='sherif-desktop-host',daemon=True).start()
  threading.Thread(target=self.launch_browser,name='sherif-browser-app',daemon=True).start()
  threading.Thread(target=self.watch,name='sherif-resume-watch',daemon=True).start()
