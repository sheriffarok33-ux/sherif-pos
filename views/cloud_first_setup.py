"""First-run setup for the persistent Online PostgreSQL database."""
import streamlit as st


def show_cloud_first_setup():
    st.title('إعداد SHERIF لأول مرة')
    with st.form('sherif_cloud_first_setup', clear_on_submit=False):
        company = st.text_input('اسم المنشأة', max_chars=120)
        activity = st.text_input('نوع النشاط', max_chars=120)
        branch = st.text_input('اسم الفرع', max_chars=120)
        username = st.text_input('اسم المدير', max_chars=100)
        pin = st.text_input('الرقم السري للمدير (4 أرقام)', type='password', max_chars=4)
        confirm = st.text_input('تأكيد الرقم السري', type='password', max_chars=4)
        submit = st.form_submit_button('حفظ وبدء الاستخدام', use_container_width=True)
    if not submit:
        return
    if pin != confirm:
        st.error('الرقمان السريان غير متطابقين.')
        return
    conn = None
    try:
        from database import get_remote_connection
        from sherif_cloud_identity import provision_cloud_company
        conn = get_remote_connection()
        provision_cloud_company(conn, company, activity, branch, username, pin)
    except ValueError as exc:
        st.error(str(exc))
        return
    except Exception:
        import logging
        logging.getLogger('sherif.database').exception('Online initial setup failed')
        st.error('تعذر حفظ بيانات التهيئة. لم تُعلن العملية ناجحة؛ أعد المحاولة بعد التحقق من الاتصال.')
        return
    finally:
        if conn is not None:
            conn.close()
    st.cache_data.clear()
    st.success('تم حفظ بيانات المنشأة على قاعدة البيانات الدائمة.')
    st.rerun()
