"""Unified public release numbers; internal replay counters are never reset."""
import json,re,hashlib
from pathlib import Path
VERSION_PATTERN=r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
BASE_VERSION='1.0.1'
NUMBERING_EPOCH=2
NUMBERING_BASE_SEQ=49

def update_number(value):
    sequence=value.get('release_seq')
    if type(sequence) is not int or sequence<0:raise ValueError('Invalid internal update sequence')
    return sequence-NUMBERING_BASE_SEQ+1 if sequence>=NUMBERING_BASE_SEQ else sequence

def release_metadata(value,component=None):
    component=component or value.get('component')
    if component not in ('windows','server') or not re.fullmatch(VERSION_PATTERN,str(value.get('version',''))):
        raise ValueError('Invalid release metadata')
    number=update_number(value);sequence=value['release_seq']
    epoch=NUMBERING_EPOCH if sequence>=NUMBERING_BASE_SEQ else 1
    if value.get('numbering_epoch',epoch)!=epoch or value.get('update_number',number)!=number:
        raise ValueError('Release numbering does not match its internal sequence')
    return {'version':value['version'],'release_seq':sequence,'component':component,
            'numbering_epoch':epoch,'update_number':number}

def installed_release(root,component):
    p=Path(root)/'APP_VERSION.json'
    if not p.is_file():raise ValueError('Installed release metadata is missing')
    value=json.loads(p.read_text(encoding='utf-8-sig'))
    if value.get('component')!=component:raise ValueError('Wrong installed component')
    return release_metadata(value,component)

def installed_source_release(root):
    """Read a source deployment's declared component without weakening validation."""
    path=Path(root)/'APP_VERSION.json'
    if not path.is_file():raise ValueError('Installed release metadata is missing')
    value=json.loads(path.read_text(encoding='utf-8-sig'))
    component=value.get('component')
    if component not in ('windows','server'):raise ValueError('Invalid release component')
    return installed_release(root,component)

def display_update_number(value):
    return update_number(value)


def status_text(release,confirmed=False,state='',available=None):
    number=display_update_number(release)
    prefix='SHERIF POS | إصدار '+str(release['version'])+' | تحديث '+str(number)
    if confirmed:
        return prefix+' 🟢','البرنامج محدث'
    if state in ('install_failed','offline_or_rejected','blocked_release'):
        return prefix+' 🔴','تعذر التحديث'
    if state == 'downloading':
        message='جارٍ تنزيل التحديث'
    elif state in ('installing','restarting_for_update'):
        message='جارٍ تثبيت التحديث'
    elif state in ('ready_after_exit','shutdown_waiting_for_safe_exit'):
        message='التحديث جاهز بعد إغلاق البرنامج'
    elif state in ('trust_not_configured','device_required','outside_distribution',
                   'exe_requires_supervisor','helper_required','bootstrap_required'):
        message='التحديث غير مهيأ'
    elif type(available) is int and available>release['release_seq']:
        message='تحديث متاح'
    elif state == 'channel_behind':
        message='حالة التحديث غير متاحة'
    else:
        message='جارٍ التحقق من التحديث'
    return prefix+' 🟠',message


def server_installation_confirmed(root,release):
    try:
        from central_updater import verify_envelope
        root=Path(root);keys=root/'update_public_keys.json'
        if not keys.is_file():keys=root.parents[1]/'keys/release_public_keys.json'
        manifest=verify_envelope(json.loads((root/'update_releases/latest-server.json').read_text()),json.loads(keys.read_text()))
        if manifest['release_seq']!=release['release_seq']:return False
        for row in manifest['files']:
            path=root/row['path']
            if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():return False
            if hashlib.sha256(path.read_bytes()).hexdigest()!=row['sha256']:return False
        return True
    except (OSError,ValueError,KeyError,TypeError):return False

def release_badge(root,component,info=None):
    release=installed_release(root,component)
    if component=='server':return status_text(release,server_installation_confirmed(root,release))
    from central_updater import status,confirmed_current
    value=status() if info is None else info
    return status_text(release,confirmed_current(value,root),value.get('state',''),value.get('available_release_seq'))

def login_footer(root,component=None):
    """Render the compact login version below the form and an adaptive developer credit."""
    import html
    import streamlit as st
    try:
        release=installed_source_release(root) if component is None else installed_release(root,component)
        from central_updater import status,confirmed_current
        state=status() if release['component']=='windows' else {}
        confirmed=(confirmed_current(state,root) if release['component']=='windows'
                   else server_installation_confirmed(root,release))
        number=display_update_number(release)
        label='SHERIF POS '+str(release['version'])+' | إصدار رقم '+str(number)
        if confirmed:message,color='البرنامج محدث','#15803d'
        elif state.get('state') in ('install_failed','offline_or_rejected','blocked_release'):
            message,color='تعذر التحديث','#b91c1c'
        elif state.get('state') in ('downloading','installing','restarting_for_update'):
            message,color='جارٍ تحديث البرنامج','#b45309'
        else:message,color='حالة الإصدار غير متاحة','#b45309'
    except (OSError,ValueError,TypeError):
        label='SHERIF POS'
        message,color='حالة الإصدار غير متاحة','#b45309'
    st.markdown(
        '<div class="sherif-login-release" dir="rtl"><span>'+html.escape(label)+'</span>'
        '<span style="color:'+color+'">'+html.escape(message)+'</span></div>'
        '<div class="sherif-developer-credit" dir="ltr">Developed by Eng. Sherif Farouk | 00218931050639</div>'
        '<style>.sherif-login-release{margin:10px auto 0;text-align:center;display:flex;gap:.35rem;flex-direction:column;align-items:center;font-size:17px;font-weight:700;line-height:1.45;color:var(--text-color,#111827)}'
        '.sherif-developer-credit{position:fixed;bottom:40px;left:0;width:100%;text-align:center;font:600 13px Arial,sans-serif;color:var(--text-color,#111827);background:transparent;line-height:20px;pointer-events:none;z-index:25}</style>',
        unsafe_allow_html=True)
    st.html('''<script>(()=>{const el=document.querySelector('.sherif-developer-credit');if(!el)return;const lum=c=>{const m=c.match(/[0-9.]+/g);if(!m||m.length<3)return 1;const v=m.slice(0,3).map(Number).map(x=>{x/=255;return x<=.04045?x/12.92:Math.pow((x+.055)/1.055,2.4)});return .2126*v[0]+.7152*v[1]+.0722*v[2]};const set=()=>{let n=el;while(n&&getComputedStyle(n).backgroundColor.includes('0)'))n=n.parentElement;const bg=n?getComputedStyle(n).backgroundColor:'rgb(255,255,255)';el.style.color=lum(bg)<.42?'#ffffff':'#111827'};set();new MutationObserver(set).observe(document.documentElement,{attributes:true,subtree:true,attributeFilter:['class','style','data-theme']})})();</script>''',unsafe_allow_javascript=True)

