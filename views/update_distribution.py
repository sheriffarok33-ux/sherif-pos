"""Super Admin distribution controls for the existing signed updater."""
import os
import logging
from pathlib import Path
from concurrent.futures import Future
import threading
import streamlit as st
from views.technical_visibility import technical_details_allowed, require_technical_reader


_WINDOW_LOAD_KEY='_sherif_update_scope_load'
_WINDOW_CACHE_KEY='_sherif_update_scope_cache'
_WINDOW_SAVE_KEY='_sherif_update_scope_save'
_WINDOW_LOAD_ERROR_KEY='_sherif_update_scope_load_error'
_WINDOW_SAVE_ERROR_KEY='_sherif_update_scope_save_error'

def _run_future(key,callable_):
    future=Future();st.session_state[key]=future
    def worker():
        try:future.set_result(callable_())
        except BaseException as error:future.set_exception(error)
    threading.Thread(target=worker,name='sherif-update-scope',daemon=True).start()
    return future

def _poll_scope_jobs():
    changed=False
    for key,cache_key in ((_WINDOW_LOAD_KEY,_WINDOW_CACHE_KEY),(_WINDOW_SAVE_KEY,None)):
        future=st.session_state.get(key)
        if future is not None and future.done():
            try:
                result=future.result()
                if cache_key:st.session_state[cache_key]=result
                else:
                    st.session_state.pop(_WINDOW_CACHE_KEY,None)
                    st.session_state['_sherif_update_scope_notice']='تم حفظ نطاق التحديث'
            except Exception as error:
                logging.getLogger(__name__).error(
                    'Update distribution background request failed (%s)',
                    type(error).__name__,
                    exc_info=(type(error), error, error.__traceback__),
                )
                error_key=_WINDOW_LOAD_ERROR_KEY if key==_WINDOW_LOAD_KEY else _WINDOW_SAVE_ERROR_KEY
                st.session_state[error_key]='server_not_configured' if isinstance(error,ConnectionError) and 'لم يُهيأ سيرفر' in str(error) else type(error).__name__
            st.session_state.pop(key,None);changed=True
    if changed:st.rerun()
    st.caption('يتم تنفيذ الطلب في الخلفية…')

if hasattr(st,'fragment'):
    _poll_scope_jobs=st.fragment(run_every='1s')(_poll_scope_jobs)

def _windows_distribution(refresh_label='تحديث نطاق التحديث',refresh_key='update_scope_refresh'):
    if st.button(refresh_label,key=refresh_key):
        active=any(
            (future:=st.session_state.get(key)) is not None and not future.done()
            for key in (_WINDOW_LOAD_KEY,_WINDOW_SAVE_KEY)
        )
        if active:
            st.info('طلب التحديث جارٍ؛ ستظهر نتيجته تلقائيًا.')
        else:
            st.session_state.pop(_WINDOW_LOAD_KEY,None)
            st.session_state.pop(_WINDOW_CACHE_KEY,None)
            st.session_state.pop(_WINDOW_LOAD_ERROR_KEY,None)
            st.session_state.pop(_WINDOW_SAVE_ERROR_KEY,None)
    cache=st.session_state.get(_WINDOW_CACHE_KEY)
    if st.session_state.get(_WINDOW_LOAD_KEY) is not None or st.session_state.get(_WINDOW_SAVE_KEY) is not None:
        _poll_scope_jobs()
    future=st.session_state.get(_WINDOW_LOAD_KEY)
    if future is None and cache is None and not st.session_state.get(_WINDOW_LOAD_ERROR_KEY):
        from sherif_network import server_enabled
        if server_enabled():
            def load():
                from branch_auth import admin_update_distribution
                return admin_update_distribution()
            future=_run_future(_WINDOW_LOAD_KEY,load)
        else:
            st.session_state[_WINDOW_LOAD_ERROR_KEY]='server_not_configured'
    if future is not None and future.done():
        try:
            cache=future.result();st.session_state[_WINDOW_CACHE_KEY]=cache
            st.session_state.pop(_WINDOW_LOAD_KEY,None)
        except Exception as error:
            logging.getLogger(__name__).error(
                'Update distribution load failed (%s)', type(error).__name__,
                exc_info=(type(error), error, error.__traceback__),
            )
            st.session_state[_WINDOW_LOAD_ERROR_KEY]=type(error).__name__
            st.session_state.pop(_WINDOW_LOAD_KEY,None)
    save_error=st.session_state.pop(_WINDOW_SAVE_ERROR_KEY,None)
    if save_error:st.warning('تعذر حفظ نطاق التحديث؛ أعد المحاولة عند توفر الاتصال.')
    notice=st.session_state.pop('_sherif_update_scope_notice',None)
    if notice:st.success(notice)
    if cache is None:
        load_error=st.session_state.get(_WINDOW_LOAD_ERROR_KEY)
        if load_error=='server_not_configured':
            st.info('المزامنة غير مهيأة.')
            return None
        if load_error:
            st.warning('تعذر تحديث نطاق التوزيع؛ أعد المحاولة عند توفر الاتصال.')
            return None
        st.info('يتم تحميل نطاق التحديث؛ يمكنك متابعة العمل.')
        if hasattr(st,'fragment'):_poll_scope_jobs()
        else:st.button('إعادة عرض الحالة',key='update_scope_poll')
        return None
    return cache

def _start_windows_scope_save(sequence,mode,bid):
    if st.session_state.get(_WINDOW_SAVE_KEY) is not None:
        st.info('يتم حفظ النطاق الحالي.')
        return
    def save():
        from branch_auth import admin_set_update_distribution
        return admin_set_update_distribution(sequence,mode,bid)
    _run_future(_WINDOW_SAVE_KEY,save)
    st.info('جارٍ حفظ نطاق التحديث.')

def render_distribution():
    from views.dashboard import _validated_role
    role=_validated_role()
    if role=='Admin':
        render_installation_dashboard();return
    if role!='Super_Admin':return
    with st.container(border=True):
        st.subheader('تحديثات البرنامج وأجهزة الفروع')
        try:
            if os.name=='nt':
                data=_windows_distribution()
                if data is None:return
                save=_start_windows_scope_save
            else:
                # This source tree has no server_update_service module. Keep the
                # central page usable and explain the missing capability without
                # throwing a Streamlit exception or pretending the scope was saved.
                import importlib.util
                if importlib.util.find_spec('server_update_service') is None:
                    st.info('إدارة نطاق التحديث المركزي غير مهيأة.')
                    logging.getLogger(__name__).warning('Update scope unavailable: server_update_service module is absent')
                    return
                from database import get_db_connection
                from server_update_service import create_update_router,set_distribution_scope
                from views.device_registry import super_admin
                actor=st.session_state.get('user_id');root=Path(__file__).resolve().parents[1]/'update_releases'
                def devices():
                    c=get_db_connection()
                    try:return [dict(r) for r in c.execute('SELECT d.device_id,d.branch_id,d.device_number,b.branch_name FROM branch_devices d JOIN branches b ON b.id=d.branch_id WHERE d.is_active ORDER BY d.branch_id,d.device_number').fetchall()]
                    finally:c.close()
                c=get_db_connection()
                try:super_admin(c,actor)
                finally:c.close()
                router=create_update_router(root,lambda:None,lambda:None,devices)
                data=next(route.endpoint for route in router.routes if route.path=='/admin/updates')({'id':actor})
                def save(sequence,mode,bid):
                    c=get_db_connection()
                    try:super_admin(c,actor)
                    finally:c.close()
                    return set_distribution_scope(root,sequence,mode,bid,actor)
            sequence=int(data.get('release_seq') or 0)
            render_release_summary(data)
            branches={int(d['branch_id']):d.get('branch_name') or str(d['branch_id']) for d in data.get('devices',[])}
            with st.form('signed_update_scope'):
                mode=st.selectbox('نطاق التحديث',['all','branch'],index=1 if data.get('scope',{}).get('mode')=='branch' else 0,format_func=lambda value:'جميع الفروع والأجهزة المسجلة' if value=='all' else 'فرع محدد بجميع أجهزته')
                ids=list(branches);selected=data.get('scope',{}).get('branch_id')
                bid=st.selectbox('فرع التوزيع',ids,index=ids.index(selected) if selected in ids else 0,format_func=lambda value:branches[value]) if ids else None
                confirmed=st.checkbox('أؤكد نطاق التوزيع؛ الأجهزة خارجه لن تتمكن من تنزيل الحزمة')
                submit=st.form_submit_button('حفظ نطاق التحديث')
            if submit:
                if not confirmed:st.error('أكد نطاق التحديث أولًا')
                elif mode=='branch' and bid is None:st.error('لا يوجد فرع له أجهزة نشطة')
                else:save(sequence,mode,bid if mode=='branch' else None)
            rows=data.get('devices',[])
            if rows:st.dataframe([{'الفرع':r.get('branch_name') or r['branch_id'],**row,'حالة التحديث':r.get('update_status','بانتظار التحديث')} for r,row in zip(rows,device_status_rows(rows))],hide_index=True,use_container_width=True)
            else:st.info('لا توجد أجهزة مسجلة للعرض')
        except Exception as error:
            logging.getLogger(__name__).exception('Failed to load update distribution controls (%s)',type(error).__name__)
            st.info('تعذر تحميل إدارة نطاق التحديث.')

def installation_time(value):
    if value is None:return 'غير محفوظ في الإيصالات القديمة'
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(float(value),ZoneInfo('Africa/Tripoli')).strftime('%Y-%m-%d %H:%M:%S')


def render_release_summary(data):
    info=data.get('software',data);server=info.get('server') or {}
    st.caption('السيرفر الجاري: '+str(server.get('version','غير متوفر'))+' — تحديث '+str((4 if server.get('release_seq') in (53,54,55,56) else server.get('update_number',server.get('release_seq','غير متوفر'))))+
        ' | تحديث Windows المنشور للتوزيع: '+str((4 if info.get('release_seq') in (53,54,55,56) else info.get('update_number',info.get('release_seq','غير متوفر')))))


def device_status_rows(devices):
    return [{'الفرع':d.get('branch_name') or str(d['branch_id']),
        'رقم الجهاز':d['device_number'],'Device ID':d['device_id'],
        'الحالة':'نشط' if d.get('is_active',True) else 'تاريخي غير نشط',
        'حالة الاتصال':d.get('connection_state','غير معروف'),
        'آخر اتصال موثّق':installation_time(d.get('last_device_activity_at')) if d.get('last_device_activity_at') is not None else str(d.get('last_seen_at') or 'غير متوفر'),
        'مصدر رصد الاتصال':d.get('activity_source') or 'غير متوفر',
        'الإصدار المثبت فعليًا':d.get('installed_version') or 'غير مؤكد',
        'التحديث المثبت المؤكد':(4 if d.get('installed_release_seq') in (53,54,55,56) else d.get('installed_update_number',d.get('installed_release_seq'))) if d.get('installed_release_seq') is not None else 'غير مؤكد',
        'الترقيم':'الجديد' if d.get('row_numbering_epoch')==2 else 'القديم',
        'آخر تحديث معتمد':(4 if d.get('latest_available_release_seq') in (53,54,55,56) else d.get('latest_update_number','غير مؤكد')),
        'وقت تأكيد التثبيت':installation_time(d.get('installation_confirmed_at')),
        'حالة التحديث':d.get('update_state','ينتظر التحديث'),
        'سبب انتظار التثبيت':d.get('update_wait_reason') or '',
        'سبب الفشل':d.get('update_failure_reason') or '',
        'تفاصيل الحالة':{'ready_after_exit':'الحزمة جاهزة وبانتظار الإغلاق الآمن','deferred_until_safe':'بانتظار الوضع الآمن للتثبيت','downloading':'جارٍ التنزيل','current':'آخر فحص للجهاز'}.get(d.get('update_detail'),d.get('update_detail') or ''),
        'آخر تسلسل مُبلّغ':d.get('reported_release_seq') if d.get('reported_release_seq') is not None else 'لم يبلّغ',
        'آخر بلاغ تحديث':installation_time(d.get('last_update_report_at')) if d.get('last_update_report_at') else 'لم يبلّغ'} for d in devices]


def render_installation_dashboard():
    from views.dashboard import _validated_role
    if not technical_details_allowed():return
    with st.container(border=True):
        st.subheader('حالة تثبيت التحديثات على أجهزة الفروع')
        try:
            if os.name=='nt':
                data=_windows_distribution('تحديث حالة الأجهزة','fleet_installation_refresh')
                if data is None:return
            else:
                if st.button('تحديث حالة الأجهزة',key='fleet_installation_refresh'):st.rerun()
                from database import get_db_connection
                from server_update_service import installation_view
                from views.device_registry import super_admin
                c=get_db_connection()
                try:
                    require_technical_reader(c,st.session_state.get('user_id'),st.session_state.get('role'))
                    heartbeat=c.execute("SELECT to_regclass('branch_device_heartbeats') AS tbl").fetchone()['tbl']
                    extra=',h.last_seen_at,EXTRACT(EPOCH FROM (LOCALTIMESTAMP-h.last_seen_at)) AS heartbeat_age_seconds' if heartbeat else ',NULL AS last_seen_at,NULL AS heartbeat_age_seconds'
                    join=' LEFT JOIN branch_device_heartbeats h ON h.device_id=d.device_id AND h.branch_id=d.branch_id' if heartbeat else ''
                    rows=[dict(x) for x in c.execute('SELECT d.device_id,d.branch_id,d.device_number,d.is_active,b.branch_name'+extra+' FROM branch_devices d JOIN branches b ON b.id=d.branch_id'+join+' ORDER BY d.branch_id,d.device_number').fetchall()]
                finally:c.close()
                data=installation_view(Path(__file__).resolve().parents[1]/'update_releases',rows)
            render_release_summary(data)
            rows=data.get('devices',[])
            cols=st.columns(5)
            for col,label in zip(cols,('محدّث','ينتظر التحديث','فشل التحديث','متصل','غير متصل')):
                count=sum(d.get('connection_confirmed')==(label=='متصل') for d in rows) if label in ('متصل','غير متصل') else sum(d.get('update_state')==label for d in rows)
                col.metric(label,count)
            if rows:st.dataframe(device_status_rows(rows),hide_index=True,use_container_width=True)
            else:st.info('لا توجد أجهزة مسجلة')
        except Exception:
            st.warning('حالة التحديث غير متاحة.')
