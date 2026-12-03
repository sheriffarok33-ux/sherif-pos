"""Administration UI for per-company program labels."""
import streamlit as st
from views.ui_common import back_button
from views.ui_feedback import ui_form

def show_page(menu_groups):
    if st.session_state.get('role') not in ('Super_Admin','Admin'):
        st.error('صلاحية مدير مطلوبة.');return
    back_button(key='back_program_labels')
    st.header('تخصيص مسميات البرنامج')
    from sherif_program_labels import menu_label_defaults,read_local_labels,save_local_labels,request_sync
    defaults=menu_label_defaults(menu_groups)
    current=read_local_labels()
    with ui_form('sherif_program_labels_form'):
        values={key:st.text_input(default,value=current.get(key,default),max_chars=100,key='sherif_label_'+key.replace(':','_')) for key,default in defaults.items()}
        col1,col2=st.columns(2)
        with col1:save=st.form_submit_button('حفظ المسميات',type='primary',use_container_width=True)
        with col2:reset=st.form_submit_button('استعادة الافتراضي',use_container_width=True)
    if save or reset:
        try:
            changes=defaults if reset else values
            save_local_labels(changes,st.session_state.get('user_id'))
            st.success('تم حفظ المسميات.' if not reset else 'تمت استعادة المسميات الافتراضية.')
            if reset:request_sync()
            st.rerun()
        except Exception as exc:
            st.error(str(exc))

