"""Super Admin device registry; branch moves require the workstation's approval."""
_PAGE_ERROR_UI_REVISION = 60
from views.page_guard import show_operation_error
import os
from concurrent.futures import Future
import threading
import streamlit as st

_DEVICE_REGISTRY_FUTURE_KEY='_branch_device_registry_future'
_DEVICE_REGISTRY_CACHE_KEY='_branch_device_registry_cache'
_DEVICE_ACTION_KEY='_branch_device_action_future'
_DEVICE_INVOICES_FUTURE_KEY='_branch_device_invoices_future'
_DEVICE_INVOICES_CACHE_KEY='_branch_device_invoices_cache'
_DEVICE_INVOICES_REFRESH_KEY='_branch_device_invoices_refresh'

def _poll_device_action():
    future=st.session_state.get(_DEVICE_ACTION_KEY)
    if future is not None and future.done():
        try:
            result,success=future.result()
            st.session_state['_device_registry_notice']=str(result.get('message') or success)
            st.session_state['_device_registry_notice_level']='success'
        except Exception as error:
            st.session_state['_device_registry_action_error']=type(error).__name__
        st.session_state.pop(_DEVICE_ACTION_KEY,None)
        st.rerun()
    st.caption('يتم حفظ التغيير في الخلفية…')

if hasattr(st,'fragment'):
    _poll_device_action=st.fragment(run_every='1s')(_poll_device_action)

def _queue_device_action(callback,success):
    current=st.session_state.get(_DEVICE_ACTION_KEY)
    if current is not None and not current.done():
        st.info('يوجد طلب قيد التنفيذ.')
        return False
    future=Future();st.session_state[_DEVICE_ACTION_KEY]=future
    def run():
        try:future.set_result((callback(),success))
        except BaseException as error:future.set_exception(error)
    threading.Thread(target=run,name='sherif-device-admin-action',daemon=True).start()
    st.info('جارٍ تنفيذ الطلب.')
    return True


def _poll_device_invoice_load():
    entry=st.session_state.get(_DEVICE_INVOICES_FUTURE_KEY)
    if entry is not None and entry['future'].done():
        try:
            st.session_state[_DEVICE_INVOICES_CACHE_KEY]={'key':entry['key'],'data':entry['future'].result()}
            st.session_state.pop('_device_invoice_load_error',None)
        except Exception as error:
            st.session_state['_device_invoice_load_error']=type(error).__name__
        if st.session_state.get(_DEVICE_INVOICES_FUTURE_KEY) is entry:
            st.session_state.pop(_DEVICE_INVOICES_FUTURE_KEY,None)
        st.rerun()
    st.caption('جار تحميل الفواتير في الخلفية…')

if hasattr(st,'fragment'):
    _poll_device_invoice_load=st.fragment(run_every='1s')(_poll_device_invoice_load)

def _request_windows_invoice_page(device_id,branch_id,page):
    refresh=int(st.session_state.get(_DEVICE_INVOICES_REFRESH_KEY,0))
    request_key=(str(device_id),int(branch_id),int(page),refresh)
    cached=st.session_state.get(_DEVICE_INVOICES_CACHE_KEY)
    if isinstance(cached,dict) and cached.get('key')==request_key:
        return cached.get('data')
    entry=st.session_state.get(_DEVICE_INVOICES_FUTURE_KEY)
    if entry is None or entry.get('key')!=request_key:
        future=Future()
        entry={'key':request_key,'future':future}
        st.session_state[_DEVICE_INVOICES_FUTURE_KEY]=entry
        def load():
            try:
                from branch_auth import admin_device_invoices
                future.set_result(admin_device_invoices(device_id,branch_id,page))
            except BaseException as error:
                future.set_exception(error)
        threading.Thread(target=load,name='sherif-device-invoices',daemon=True).start()
    if entry['future'].done():
        try:
            data=entry['future'].result()
            st.session_state[_DEVICE_INVOICES_CACHE_KEY]={'key':request_key,'data':data}
            st.session_state.pop(_DEVICE_INVOICES_FUTURE_KEY,None)
            st.session_state.pop('_device_invoice_load_error',None)
            return data
        except Exception as error:
            st.session_state.pop(_DEVICE_INVOICES_FUTURE_KEY,None)
            st.session_state['_device_invoice_load_error']=type(error).__name__
            return None
    st.info('جار تحميل الفواتير؛ يمكنك متابعة العمل.')
    if hasattr(st,'fragment'):_poll_device_invoice_load()
    return None

def _fetch_windows_registry():
    from branch_auth import admin_device_registry,setup_branches
    return admin_device_registry(),setup_branches()

def _pending_registry_notice():
    future=st.session_state.get(_DEVICE_REGISTRY_FUTURE_KEY)
    if future is not None and future.done():
        try:st.session_state[_DEVICE_REGISTRY_CACHE_KEY]=future.result()
        except Exception as error:st.session_state['_branch_device_registry_error']=type(error).__name__
        st.session_state.pop(_DEVICE_REGISTRY_FUTURE_KEY,None)
        st.rerun()
    st.caption('يتم تحديث بيانات الأجهزة في الخلفية…')

if hasattr(st,'fragment'):
    _pending_registry_notice=st.fragment(run_every='1s')(_pending_registry_notice)

def _windows_registry_or_pending(key_suffix='main'):
    if st.button('تحديث قائمة الأجهزة',key='branch_device_registry_refresh_'+str(key_suffix)):
        st.session_state.pop(_DEVICE_REGISTRY_FUTURE_KEY,None)
    cached=st.session_state.get(_DEVICE_REGISTRY_CACHE_KEY)
    future=st.session_state.get(_DEVICE_REGISTRY_FUTURE_KEY)
    if future is None:
        future=Future();st.session_state[_DEVICE_REGISTRY_FUTURE_KEY]=future
        def load_registry():
            try:future.set_result(_fetch_windows_registry())
            except BaseException as error:future.set_exception(error)
        threading.Thread(target=load_registry,name='sherif-device-registry',daemon=True).start()
    if future.done():
        try:
            result=future.result();st.session_state[_DEVICE_REGISTRY_CACHE_KEY]=result
            st.session_state.pop(_DEVICE_REGISTRY_FUTURE_KEY,None)
            return result
        except Exception as error:
            st.session_state.pop(_DEVICE_REGISTRY_FUTURE_KEY,None)
            if cached is not None:
                st.caption('تعذر تحديث القائمة؛ تُعرض آخر بيانات محفوظة.')
                return cached
            show_operation_error(error,announce=True,context='views/branch_devices.py:registry')
            return ({'devices':[],'changes':[],'historical_devices':[],'replacements':[],'actions':[]},[])
    if cached is not None:
        st.caption('يتم تحديث قائمة الأجهزة في الخلفية؛ تُعرض آخر بيانات محفوظة.')
        return cached
    st.info('جار تحميل بيانات الأجهزة؛ يمكنك متابعة العمل.')
    if hasattr(st,'fragment'):_pending_registry_notice()
    else:st.button('إعادة عرض القائمة',key='branch_device_registry_poll')
    return ({'devices':[],'changes':[],'historical_devices':[],'replacements':[],'actions':[]},[])

def show_page():
    from views.dashboard import _validated_role
    if _validated_role() not in ('Super_Admin','Admin','Manager'):st.error('هذه الشاشة متاحة للإدارة المخولة فقط');return
    st.title('إدارة أجهزة الفروع')
    from sherif_network import server_enabled
    if os.name=='nt' and (not server_enabled() or st.session_state.get('connection_mode')!='online'):
        from branch_auth import local_device_info
        from offline_store import get_local_connection
        info=local_device_info()
        branch_id=info.get('bound_branch_id')
        branch_name='غير محدد'
        if branch_id is not None:
            local_conn=get_local_connection(queue_writes=False)
            try:
                row=local_conn.execute('SELECT branch_name FROM branches WHERE id=?',(int(branch_id),)).fetchone()
                if row:branch_name=str(row[0])
            finally:local_conn.close()
        st.caption('تشغيل مستقل — بيانات الجهاز محلية')
        from branch_auth import rename_local_device
        with st.form('standalone_device_display_name'):
            local_name=st.text_input('اسم الجهاز',value=str(info.get('device_name') or ''),max_chars=80)
            rename_local=st.form_submit_button('حفظ اسم الجهاز')
        if rename_local:
            try:
                rename_local_device(local_name,st.session_state.get('user_id'))
                st.session_state['_device_registry_notice']='تم حفظ اسم الجهاز'
                st.rerun()
            except Exception as error:show_operation_error(error,announce=True,context='views/branch_devices.py:local-name')
        cols=st.columns(3)
        cols[0].metric('الفرع',branch_name)
        cols[1].metric('رقم الجهاز',str(info.get('device_number') or '—'))
        cols[2].metric('هوية الجهاز',str(info.get('bound_device_id') or 'غير مجهزة'))
        st.info('إدارة التسجيل المركزي غير متاحة الآن. بيانات الجهاز محفوظة محليًا؛ إدارة الفروع من شاشة الفروع.') if server_enabled() else st.info('التسجيل المركزي غير مهيأ. إدارة الفروع المحلية متاحة من شاشة الفروع.')
        if st.button('فتح إدارة الفروع المحلية',key='device_admin_open_local_branches',use_container_width=True):
            st.session_state['page']='🏢 إدارة الفروع'
            st.rerun()
        if st.button('تجهيز هذا الجهاز محليًا',key='device_admin_open_local_setup',use_container_width=True):
            st.session_state['page']='__WORKSTATION_SETUP__'
            st.rerun()
        return
    actor=st.session_state.get('user_id');conn=None
    if st.session_state.get(_DEVICE_ACTION_KEY) is not None:_poll_device_action()
    if st.session_state.pop('_device_registry_action_error',None):st.error('تعذر حفظ التغيير؛ أعد المحاولة عند توفر الخدمة.')
    try:
        if os.name=='nt':
            from branch_auth import admin_request_device_change,admin_rename_device,admin_cancel_device_change,admin_request_device_action,admin_prepare_device
            loaded=_windows_registry_or_pending()
            if loaded is None:return
            registry,branches=loaded
            save=admin_request_device_change;rename=admin_rename_device;cancel=admin_cancel_device_change;action_request=admin_request_device_action;add=admin_prepare_device
        else:
            from database import get_db_connection
            from views.device_registry import list_registered,request_change,rename_device,cancel_change,register_device
            conn=get_db_connection();registry=list_registered(conn,actor)
            branches=[dict(r) for r in conn.execute('SELECT id,branch_name,is_active FROM branches ORDER BY id').fetchall()]
            from views.device_lifecycle import request_action
            def _with_fresh_conn(operation):
                c=get_db_connection()
                try:
                    result=operation(c);c.commit();return result
                except Exception:c.rollback();raise
                finally:c.close()
            def add(device_id,bid,number,name):return _with_fresh_conn(lambda c:register_device(c,actor,device_id,bid,number,name))
            def action_request(device_id,action,confirm):return _with_fresh_conn(lambda c:request_action(c,actor,device_id,action,confirm))
            def save(device_id,bid,number,name):return _with_fresh_conn(lambda c:request_change(c,actor,device_id,bid,number,name))
            def rename(device_id,bid,name):return _with_fresh_conn(lambda c:rename_device(c,actor,device_id,bid,name))
            def cancel(command_id):return _with_fresh_conn(lambda c:cancel_change(c,actor,command_id))
        if '_device_registry_notice' in st.session_state:
            notice=st.session_state.pop('_device_registry_notice')
            level=st.session_state.pop('_device_registry_notice_level','success')
            st.warning(notice) if level=='warning' else st.success(notice)
        devices=registry.get('devices',[]);changes=registry.get('changes',[])
        historical=registry.get('historical_devices',[])
        if historical:
            with st.expander('السجل التاريخي للأجهزة — محررة لإعادة الاستخدام'):
                st.dataframe([{'الهوية':d['device_id'],'الفرع السابق':d['branch_id'],
                    'الرقم السابق':d['device_number'],'الحالة':'محرر لإعادة الاستخدام'} for d in historical],hide_index=True,width='stretch')
        if any(d.get('registration_state')=='unregistered' for d in devices):
            show_removed=st.checkbox('عرض الأجهزة المحذوف تسجيلها وسجلها التاريخي',key='show_unregistered_devices')
            if not show_removed:devices=[d for d in devices if d.get('registration_state')!='unregistered']
        labels={int(b['id']):str(b['branch_name']) for b in branches}
        for d in devices:labels.setdefault(int(d['branch_id']),'فرع #'+str(d['branch_id']))
        if not labels:st.info('لا توجد فروع مسجلة');return
        requested=st.session_state.pop('_device_branch_request',None)
        if requested in labels:st.session_state['device_admin_branch']=requested
        branch=st.selectbox('الفرع',list(labels),format_func=lambda bid:labels[bid],key='device_admin_branch')
        scoped=[d for d in devices if int(d['branch_id'])==branch]
        from views.update_distribution import render_release_summary,device_status_rows
        render_release_summary(registry)
        if scoped:
            st.dataframe([{'رقم الجهاز':d['device_number'],'Device ID':d['device_id'],'حالة التسجيل':'مسجل ونشط' if d['is_active'] else 'غير نشط — السجل محفوظ','آخر اتصال':d.get('last_seen_at') or 'لم يُسجل اتصال'} for d in scoped],hide_index=True,width='stretch')
            st.dataframe(device_status_rows(scoped),hide_index=True,width='stretch')
        scoped.sort(key=lambda d:(not bool(d['is_active']),int(d['device_number']),d['device_id']))
        active_count=sum(bool(d['is_active']) for d in scoped)
        st.caption(f'عدد أجهزة الفرع: {len(scoped)} — النشطة: {active_count} — غير النشطة: {len(scoped)-active_count}')
        pending={r['device_id']:r for r in changes if r['status'] in ('pending','awaiting_local_confirmation')}
        states={'pending':'بانتظار اعتماد الجهاز','awaiting_local_confirmation':'بانتظار إيصال التطبيق المحلي','failed':'فشل'}
        if _validated_role() in ('Super_Admin','Manager'):
            with st.expander('إضافة جهاز جديد'):
                with st.form('device_admin_add_'+str(branch)):
                    new_id=st.text_input('Device ID للجهاز الجديد',max_chars=36)
                    new_name=st.text_input('اسم الجهاز الجديد',max_chars=80)
                    new_number=st.number_input('رقم الجهاز الجديد داخل الفرع',min_value=1,max_value=999999999,value=1,step=1)
                    confirmed_add=st.checkbox('أؤكد أن المعرّف مأخوذ من الجهاز الجديد نفسه')
                    add_pressed=st.form_submit_button('إضافة الجهاز')
                if add_pressed:
                    if not confirmed_add:st.error('أكد هوية الجهاز الجديد أولًا')
                    else:
                        _queue_device_action(lambda:add(new_id.strip(),branch,new_number,new_name.strip()),'تم إرسال طلب إضافة الجهاز')
        st.caption('تبقى الفواتير محفوظة عند إلغاء تسجيل الجهاز.')
        if not scoped:st.info('لا توجد أجهزة مسجلة لهذا الفرع')
        else:
            st.dataframe([{'رقم الجهاز':d['device_number'],'اسم الجهاز':d.get('device_name') or 'غير مسمى','المعرّف':d['device_id'],'الحالة':('نشط' if d.get('credential_ready',True) else 'بانتظار التجهيز المحلي') if d['is_active'] else 'ملغى / تاريخي','آخر اتصال':d.get('last_seen_at') or 'غير متوفر','فواتير مؤكدة':d.get('confirmed_invoice_count',0),'فواتير لم تُسوّ':d.get('unsettled_confirmed_invoices',0),'فواتير معلقة بآخر اتصال':d.get('pending_invoices') if d.get('last_seen_at') else 'غير معروف','عمليات معلقة بآخر اتصال':d.get('pending_operations') if d.get('last_seen_at') else 'غير معروف','التعديل':states.get(pending.get(d['device_id'],{}).get('status'),'لا يوجد تعديل معلق')} for d in scoped],hide_index=True,use_container_width=True)
            if st.session_state.get('device_admin_selected') not in {d['device_id'] for d in scoped}:
                st.session_state.pop('device_admin_selected',None)
            chosen=st.selectbox('الجهاز المراد تعديل بياناته',[d['device_id'] for d in scoped],format_func=lambda identity:next(str(d['device_number'])+' — '+('نشط' if d['is_active'] else 'تاريخي غير نشط')+' — '+d['device_id'] for d in scoped if d['device_id']==identity),key='device_admin_selected')
            device=next(d for d in scoped if d['device_id']==chosen)
            if _validated_role()!='Admin':render_device_invoices(device,actor,conn)
            if not device['is_active'] and device.get('registration_state')!='unregistered' and _validated_role() in ('Super_Admin','Manager'):
                st.subheader('حذف تسجيل الجهاز القديم')
                with st.form('unregister_old_'+chosen):
                    remove_id=st.text_input('اكتب Device ID كاملًا لتأكيد حذف التسجيل')
                    remove_confirm=st.checkbox('أؤكد حذف تسجيل هذا الجهاز القديم فقط مع حفظ تاريخه')
                    remove_submit=st.form_submit_button('حذف تسجيل الجهاز القديم',type='primary')
                if remove_submit:
                    if not remove_confirm:st.error('أكد حذف التسجيل أولًا')
                    else:
                        _queue_device_action(lambda:action_request(chosen,'unregister',remove_id.strip()),'تم إرسال طلب حذف التسجيل')
            elif device.get('registration_state')=='unregistered':
                st.info('تسجيل الجهاز محذوف؛ السجل المعروض للمراجعة فقط. أضف نفس المعرّف من إضافة جهاز جديد ثم اعتمده من الجهاز نفسه.')
            targets={int(b['id']):str(b['branch_name']) for b in branches if b.get('is_active',1)}
            if device['is_active'] and _validated_role() in ('Super_Admin','Manager'):
                with st.form('device_name_only_'+chosen,clear_on_submit=False):
                    renamed=st.text_input('اسم الجهاز',value=device.get('device_name') or ('جهاز '+str(device['device_number'])),max_chars=80,key='device_name_only_value_'+chosen)
                    rename_submit=st.form_submit_button('حفظ اسم الجهاز')
                if rename_submit:
                    _queue_device_action(lambda:rename(chosen,int(device['branch_id']),renamed.strip()),'تم حفظ اسم الجهاز')
            if targets and device['is_active'] and _validated_role() in ('Super_Admin','Manager'):
                with st.form('device_admin_edit_'+chosen,clear_on_submit=False):
                    bid=st.selectbox('الفرع المرتبط',list(targets),index=list(targets).index(int(device['branch_id'])) if int(device['branch_id']) in targets else 0,format_func=lambda value:targets[value])
                    number=st.number_input('رقم الجهاز داخل الفرع',min_value=1,max_value=999999999,value=int(device['device_number']),step=1)
                    approved=st.checkbox('أؤكد حفظ طلب التعديل لهذه الهوية؛ يُطبق من الجهاز نفسه بعد تأمين عملياته')
                    submitted=st.form_submit_button('حفظ طلب تعديل الجهاز')
                if submitted:
                    if not approved:st.error('يلزم تأكيد الهوية وطلب التعديل')
                    else:
                        current_name=str(device.get('device_name') or ('جهاز '+str(device['device_number'])))
                        _queue_device_action(lambda:save(chosen,bid,number,current_name),'تم إرسال طلب تعديل الجهاز')
            else:st.info('الجهاز غير النشط يحتاج اعتمادًا إداريًا.')

            if device['is_active'] and _validated_role() in ('Super_Admin','Manager'):
                st.subheader('إلغاء التسجيل أو إعادة التهيئة')
                st.info('يلزم استلام إيصال التطبيق قبل اعتماد الجهاز البديل.')
                for action,title in [('retire','إلغاء تسجيل الجهاز'),('reinitialize','إعادة تهيئة الجهاز')]:
                    with st.form('device_lifecycle_'+action+'_'+chosen):
                        st.markdown('**'+title+'**')
                        confirmation=st.text_input('اكتب Device ID كاملًا لتأكيد '+title)
                        confirmed_action=st.checkbox('أؤكد اختيار هذه الهوية؛ لا تُحذف الفواتير التاريخية')
                        submitted_action=st.form_submit_button(title)
                    if submitted_action:
                        if not confirmed_action:st.error('يلزم التأكيد قبل حفظ الطلب')
                        else:
                            _queue_device_action(lambda:action_request(chosen,action,confirmation.strip()),'تم إرسال طلب '+title)

        if scoped:
            active=list(scoped)
            if active:
                st.subheader('استبدال الجهاز أو إعادة تسجيله بعد الصيانة')
                with st.form('device_replacement_request'):
                    purpose=st.radio('نوع التفويض',['استبدال جهاز بجهاز آخر','إعادة التسجيل بعد صيانة الكمبيوتر أو تغيير الهارد / Windows'])
                    old_id=st.selectbox('الجهاز السابق',[d['device_id'] for d in active],format_func=lambda value:next(str(d['device_number'])+' — '+d['device_id'] for d in active if d['device_id']==value))
                    new_id=st.text_input('Device ID للجهاز البديل كما يظهر في تجهيز Windows',max_chars=36)
                    old_confirm=st.text_input('اكتب Device ID للجهاز السابق كاملًا لتأكيد الاستبدال')
                    immediate=st.checkbox('استكمال التشغيل فور تأمين المعلقات، من آخر حالة مؤكدة على السيرفر، دون تصفير أو إعادة ترقيم')
                    approved_replace=st.checkbox('أؤكد الاستبدال مع حفظ الهوية السابقة وسجل الفواتير')
                    replace=st.form_submit_button('حفظ طلب استبدال الجهاز')
                if replace:
                    if not approved_replace:st.error('يلزم تأكيد الاستبدال')
                    else:
                        if os.name=='nt':
                            from branch_auth import admin_request_device_replacement
                            _queue_device_action(lambda:admin_request_device_replacement(old_id,new_id.strip(),old_confirm.strip(),immediate=immediate),'تم إرسال طلب استبدال الجهاز')
                            return
                        else:
                            from views.device_lifecycle import request_replacement
                            result=request_replacement(conn,actor,old_id,new_id.strip(),old_confirm.strip(),immediate=immediate);conn.commit()
                        st.session_state['_device_registry_notice']=result.get('message') or ('الاستبدال متوقف حتى تأمين العمليات ووصول إيصال الجهاز السابق؛ لم يُلغَ اعتماده بعد.' if result.get('status')=='waiting_for_safe_retirement' else 'تم تأمين الجهاز السابق. اعتمد البديل ليبدأ من آخر حالة مركزية مؤكدة دون تصفير أو نقل فواتير.')
                        st.session_state['_device_registry_notice_level']='warning' if result.get('status')=='waiting_for_safe_retirement' else 'success'
                        st.rerun()
        replacements=[row for row in registry.get('replacements',[]) if int(row['branch_id'])==branch]
        if replacements:
            st.subheader('طلبات استبدال الأجهزة')
            st.dataframe([{'الطلب':row['command_id'],'الجهاز السابق':row['old_device_id'],'الجهاز البديل':row['new_device_id'],'الرقم':row['device_number'],'الحالة':('تم الاستبدال' if row['status']=='completed' else 'جاهز لاعتماد البديل' if row.get('safety_confirmed') else 'بانتظار تأمين الجهاز السابق'),'متابعة مالية':'معلقات السابق محفوظة للتسوية؛ لم تُعتبر متزامنة' if row.get('financial_review_required') else 'وفق إيصال التأمين'} for row in replacements],hide_index=True,width='stretch')
        branch_changes=[r for r in changes if int(r['from_branch_id'])==branch or int(r['to_branch_id'])==branch]
        if branch_changes:
            st.subheader('طلبات تعديل تسجيل الأجهزة')
            st.dataframe([{'معرّف الطلب':r['command_id'],'معرّف الجهاز':r['device_id'],'الفرع المطلوب':labels.get(int(r['to_branch_id']),r['to_branch_id']),'الرقم المطلوب':r['to_device_number'],'الاسم المطلوب':r['device_name'],'الحالة':states.get(r['status'],r['status']),'السبب':r.get('error') or ''} for r in branch_changes],hide_index=True,use_container_width=True)
            cancellable=[r['command_id'] for r in branch_changes if r['status']=='pending']
            if cancellable:
                command=st.selectbox('طلب لم يُطبق ويمكن إلغاؤه',cancellable,key='device_admin_cancel_id')
                if st.button('إلغاء طلب التعديل المحدد'):
                    _queue_device_action(lambda:cancel(command),'تم إلغاء الطلب؛ لم تتغير هوية الجهاز أو بياناته')
        actions=[a for a in registry.get('actions',[]) if int(a['branch_id'])==branch]
        if actions:
            st.subheader('حالة إلغاء التسجيل وإعادة التهيئة')
            st.dataframe([{'معرّف الطلب':a['command_id'],'الجهاز':a['device_id'],'الرقم':a['device_number'],'الإجراء':'إعادة التهيئة' if a['action']=='reinitialize' else 'إلغاء التسجيل','الحالة':{'applied':'تم التطبيق','cancelled_unregistered':'أُلغي بعد حذف التسجيل'}.get(a['status'],'بانتظار اتصال الجهاز واعتماد الإدارة'),'السبب':a.get('error') or ''} for a in actions],hide_index=True,use_container_width=True)
        st.info('اعتماد الجهاز البديل ينتظر تأمين العمليات المعلقة وإيصال التطبيق.')
    except Exception as error:
        if conn is not None:conn.rollback()
        from views.device_registry import device_error_message
        show_operation_error(error, announce=True, context='views/branch_devices.py:174')
    finally:
        if conn is not None:conn.close()


def render_device_invoices(device,actor,conn=None):
    st.subheader('الفواتير الحقيقية المؤكدة لهذا الجهاز')
    page=int(st.number_input('صفحة الفواتير — 50 سجلًا',min_value=1,max_value=100000,value=1,key='device_invoice_page_'+device['device_id']))
    if st.button('تحديث الفواتير',key='device_invoice_refresh_'+device['device_id']):
        st.session_state[_DEVICE_INVOICES_REFRESH_KEY]=int(st.session_state.get(_DEVICE_INVOICES_REFRESH_KEY,0))+1
        st.session_state.pop(_DEVICE_INVOICES_CACHE_KEY,None)
        st.rerun()
    if os.name=='nt':
        data=_request_windows_invoice_page(device['device_id'],device['branch_id'],page)
        if data is None:
            if st.session_state.pop('_device_invoice_load_error',None):
                st.warning('تعذر تحميل الفواتير؛ أعد المحاولة عند توفر الخدمة.')
            return
    else:
        from views.device_registry import device_invoice_page
        data=device_invoice_page(conn,actor,device['device_id'],device['branch_id'],page)
    rows=data['invoices']
    if not rows:st.info('لا توجد فواتير مالية محفوظة في هذه الصفحة');return
    st.dataframe([{'رقم الفاتورة الأصلي':r.get('invoice_number') or 'غير محفوظ','تاريخ ووقت الإصدار':r.get('sold_at'),
        'القيمة':r.get('total_amount'),'الوردية المسجلة':r.get('shift_status'),'معرّف الوردية':r.get('shift_uuid') or 'غير محفوظ',
        'الكاشير':r.get('user_id'),'حالة المزامنة':r['sync_status'],'وقت إيصال الرفع':r.get('received_at') or 'غير متوفر'} for r in rows],hide_index=True,use_container_width=True)
    selected=st.selectbox('تفاصيل الفاتورة',[r['id'] for r in rows],format_func=lambda value:next(str(r.get('invoice_number') or r['id']) for r in rows if r['id']==value),key='device_invoice_detail_'+device['device_id'])
    invoice=next(r for r in rows if r['id']==selected)
    if invoice['items']:
        st.dataframe([{'الصنف':i.get('name') or i.get('item_name') or i.get('id'),'الكمية':i.get('qty',i.get('quantity')),'السعر':i.get('price'),'الإجمالي المحفوظ':i.get('total')} for i in invoice['items']],hide_index=True,use_container_width=True)
    else:st.info('لا توجد تفاصيل أصناف محفوظة يمكن عرضها لهذه الفاتورة؛ لم تُستنتج بيانات بديلة.')


def render_branch_devices(branch_id):
    from views.dashboard import _validated_role
    if _validated_role() not in ('Super_Admin','Admin','Manager'):return
    if os.name=='nt':
        loaded=_windows_registry_or_pending('branch_'+str(branch_id))
        if loaded is None:return
        registry,_=loaded
    else:
        from database import get_db_connection
        from views.device_registry import list_registered
        c=get_db_connection()
        try:registry=list_registered(c,st.session_state.get('user_id'))
        finally:c.close()
    from views.update_distribution import render_release_summary,device_status_rows
    st.subheader('أجهزة الفرع والتحديثات')
    render_release_summary(registry)
    devices=[d for d in registry.get('devices',[]) if int(d['branch_id'])==int(branch_id) and d.get('registration_state')!='unregistered']
    if devices:st.dataframe(device_status_rows(devices),hide_index=True,use_container_width=True)
    else:st.info('لا توجد أجهزة مسجلة لهذا الفرع')
    if st.button('فتح أجهزة هذا الفرع وفواتيرها',key='open_branch_devices_'+str(branch_id)):
        current=st.session_state.get('page','🏢 إدارة الفروع')
        history=list(st.session_state.get('_nav_history',[]))
        if not history or history[-1]!=current:history.append(current)
        st.session_state['_nav_history']=history[-30:]
        st.session_state['_device_branch_request']=int(branch_id)
        st.session_state['page']='__BRANCH_DEVICE_ADMIN__'
        st.rerun()

