"""Cashier-only break area. No POS database writes or network calls."""
import os
import random
import sys
import streamlit as st
from pathlib import Path

SURAHS = {
    'الفاتحة': 'بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ ۝ الْحَمْدُ لِلَّهِ رَبِّ الْعَالَمِينَ ۝ الرَّحْمَٰنِ الرَّحِيمِ ۝ مَالِكِ يَوْمِ الدِّينِ ۝ إِيَّاكَ نَعْبُدُ وَإِيَّاكَ نَسْتَعِينُ ۝ اهْدِنَا الصِّرَاطَ الْمُسْتَقِيمَ ۝ صِرَاطَ الَّذِينَ أَنْعَمْتَ عَلَيْهِمْ غَيْرِ الْمَغْضُوبِ عَلَيْهِمْ وَلَا الضَّالِّينَ',
    'الإخلاص': 'بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ ۝ قُلْ هُوَ اللَّهُ أَحَدٌ ۝ اللَّهُ الصَّمَدُ ۝ لَمْ يَلِدْ وَلَمْ يُولَدْ ۝ وَلَمْ يَكُنْ لَهُ كُفُوًا أَحَدٌ',
    'الفلق': 'بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ ۝ قُلْ أَعُوذُ بِرَبِّ الْفَلَقِ ۝ مِنْ شَرِّ مَا خَلَقَ ۝ وَمِنْ شَرِّ غَاسِقٍ إِذَا وَقَبَ ۝ وَمِنْ شَرِّ النَّفَّاثَاتِ فِي الْعُقَدِ ۝ وَمِنْ شَرِّ حَاسِدٍ إِذَا حَسَدَ',
    'الناس': 'بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ ۝ قُلْ أَعُوذُ بِرَبِّ النَّاسِ ۝ مَلِكِ النَّاسِ ۝ إِلَٰهِ النَّاسِ ۝ مِنْ شَرِّ الْوَسْوَاسِ الْخَنَّاسِ ۝ الَّذِي يُوَسْوِسُ فِي صُدُورِ النَّاسِ ۝ مِنَ الْجِنَّةِ وَالنَّاسِ',
}

def _css():
    st.markdown('''<style>
    .stApp {background:radial-gradient(ellipse at 20% 10%,#39210f,#110b09 70%) !important;}
    [data-testid="stHeader"],[data-testid="stSidebar"],[data-testid="stSidebarCollapsedControl"] {display:none !important;}
    [data-testid="stMainBlockContainer"] {max-width:1040px !important;padding:1rem 1.5rem 3rem !important;}
    [data-testid="stToolbar"], [data-testid="stDecoration"] {display:none !important;}
    [data-testid="stMain"] {overflow-y:auto !important;}
    .break-head {text-align:center;border:1px solid #ad803a;border-radius:20px;padding:26px;background:#21150f;box-shadow:0 10px 32px #0007;}
    .break-head h1 {color:#f5ca7e !important;font-size:clamp(27px,4vw,45px) !important;}
    .break-head p,.break-head small {color:#eed6ad !important;}
    [data-testid="stMain"] p,[data-testid="stMain"] label,[data-testid="stMain"] h3 {color:#f1d6a9 !important;}
    [data-testid="stMain"] div.stButton button {background:linear-gradient(120deg,#a46c27,#e4b864) !important;color:#211208 !important;border-radius:12px;}
    </style>''', unsafe_allow_html=True)

def _unlock():
    st.subheader('🔒 العودة للعمل')
    st.caption('أدخل كلمة مرور الكاشير للمتابعة.')
    with st.form('break_unlock_form', clear_on_submit=True):
        password = st.text_input('كلمة مرور الكاشير', type='password')
        submit = st.form_submit_button('🔓 فتح شاشة الكاشير', use_container_width=True)
    if submit:
        try:
            from branch_auth import local_login
            user = local_login(st.session_state.get('username', ''), password)
            if (user and str(user.get('id')) == str(st.session_state.get('user_id'))
                    and user.get('role') == 'Cashier'):
                st.session_state['cashier_break_locked'] = False
                st.session_state.pop('break_show_unlock', None)
                _clear_break_activity()
                st.session_state['pos_focus_barcode'] = True
                st.rerun()
            st.error('كلمة المرور غير صحيحة أو الحساب غير مطابق.')
        except Exception:
            st.error('تعذر التحقق محليًا من كلمة المرور. الاستراحة ستظل مقفولة.')

def _ttt():
    st.subheader('⭕ إكس أو — لاعب ضد الكمبيوتر')
    board = st.session_state.setdefault('break_ttt', [''] * 9)
    def winner(b):
        for a,c,d in ((0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)):
            if b[a] and b[a] == b[c] == b[d]: return b[a]
        return 'تعادل' if all(b) else ''
    result = winner(board)
    for r in range(3):
        cols = st.columns(3)
        for c in range(3):
            i = r*3+c
            if cols[c].button(board[i] or '·',key=f'break_ttt_{i}',disabled=bool(board[i] or result),use_container_width=True):
                board[i]='❌'
                if not winner(board):
                    empties=[j for j,v in enumerate(board) if not v]
                    if empties: board[random.choice(empties)]='⭕'
                st.rerun()
    result=winner(board)
    if result: st.info('النتيجة: '+result)
    if st.button('🔄 لعبة جديدة',key='break_ttt_reset'):
        st.session_state['break_ttt']=['']*9
        st.rerun()

def _memory():
    st.subheader('🧠 تحدي الذاكرة')
    if 'break_memory_target' not in st.session_state:
        st.session_state['break_memory_target'] = random.randint(1000,9999)
        st.session_state['break_memory_phase'] = 'show'
    if st.session_state['break_memory_phase']=='show':
        st.metric('احفظ الرقم',str(st.session_state['break_memory_target']))
        if st.button('حفظت الرقم — اختبرني'):
            st.session_state['break_memory_phase']='guess'
            st.rerun()
    else:
        guess=st.text_input('اكتب الرقم الذي حفظته',key='break_memory_guess')
        if st.button('تحقق'):
            st.success('ممتاز! 👏' if guess==str(st.session_state['break_memory_target']) else 'حاول مرة أخرى 🌟') if guess==str(st.session_state['break_memory_target']) else st.warning('الرقم الصحيح: '+str(st.session_state['break_memory_target']))
        if st.button('رقم جديد'):
            st.session_state['break_memory_target']=random.randint(1000,9999)
            st.session_state['break_memory_phase']='show'
            st.rerun()

def _sudoku():
    st.subheader('🔢 سودوكو مصغّرة — 4 × 4')
    puzzles = [
        ([[1,0,0,4],[0,4,1,0],[2,0,4,0],[0,3,0,1]], [[1,2,3,4],[3,4,1,2],[2,1,4,3],[4,3,2,1]]),
        ([[0,2,0,4],[3,0,1,0],[0,1,0,3],[4,0,2,0]], [[1,2,3,4],[3,4,1,2],[2,1,4,3],[4,3,2,1]]),
    ]
    idx = st.session_state.setdefault('break_sudoku_idx', 0)
    puzzle, solution = puzzles[idx % len(puzzles)]
    with st.form('break_sudoku_form'):
        guesses = []
        for r in range(4):
            cols = st.columns(4)
            row = []
            for c in range(4):
                if puzzle[r][c]:
                    cols[c].markdown(f'**{puzzle[r][c]}**')
                    row.append(puzzle[r][c])
                else:
                    row.append(cols[c].selectbox(f'صف {r+1} عمود {c+1}', [0,1,2,3,4],
                                                format_func=lambda x: '—' if x == 0 else str(x),
                                                key=f'break_sudoku_{idx}_{r}_{c}', label_visibility='collapsed'))
            guesses.append(row)
        check = st.form_submit_button('✔️ تحقق من الحل')
    if check:
        if guesses == solution:
            st.success('أحسنت! الحل صحيح 🎉')
        else:
            st.warning('لسه فيه خانات ناقصة أو أرقام غير صحيحة. حاول تاني.')
    if st.button('🆕 لغز جديد', key='break_sudoku_new'):
        st.session_state['break_sudoku_idx'] = idx + 1
        st.rerun()


def _words():
    st.subheader('🔤 ترتيب الكلمات')
    words = [('قهوة', 'مشروب تشتهر به المحامص'), ('فستق', 'نوع من المكسرات'),
             ('لوز', 'نوع من المكسرات'), ('تمر', 'فاكهة معروفة'),
             ('كاجو', 'نوع من المكسرات')]
    idx = st.session_state.setdefault('break_word_idx', 0)
    answer, hint = words[idx % len(words)]
    rng = random.Random(idx + 1307)
    letters = list(answer)
    rng.shuffle(letters)
    st.info('الحروف: ' + '  |  '.join(letters))
    with st.form('break_word_form', clear_on_submit=True):
        guess = st.text_input('اكتب الكلمة الصحيحة')
        submit = st.form_submit_button('تحقق')
    if submit:
        if guess.strip() == answer:
            st.success('إجابة صحيحة! 👏')
        else:
            st.warning('حاول مرة ثانية')
    if st.button('الكلمة التالية', key='break_word_next'):
        st.session_state['break_word_idx'] = idx + 1
        st.rerun()


import json
import html

# Assets are optional and are deliberately outside the POS database.
_BREAK_ASSETS = Path(__file__).resolve().parent / 'cashier_break_assets'

def _load_quran():
    """Read a locally provided, verified JSON corpus; never generate sacred text."""
    path = _BREAK_ASSETS / 'quran.json'
    if not path.is_file():
        return None, 'ملف المصحف الكامل غير موجود. ضع نسخة JSON موثوقة ومراجعة في views/cashier_break_assets/quran.json.'
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if isinstance(data, dict) and 'surahs' in data:
            data = data['surahs']
        if not isinstance(data, list) or len(data) != 114:
            raise ValueError('عدد السور يجب أن يكون 114')
        normalized=[]
        for index, surah in enumerate(data, 1):
            if not isinstance(surah, dict): raise ValueError('بنية السور غير صحيحة')
            number = int(surah.get('number', index))
            name = str(surah.get('name', '')).strip()
            ayahs = surah.get('ayahs', surah.get('verses'))
            if number != index or not name or not isinstance(ayahs,list) or not ayahs:
                raise ValueError('سورة غير مكتملة: '+str(index))
            texts=[]
            for a in ayahs:
                value = a.get('text', '') if isinstance(a,dict) else a
                if not isinstance(value,str) or not value.strip(): raise ValueError('آية فارغة')
                texts.append(value.strip())
            normalized.append((name,texts))
        return normalized, None
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return None, 'تعذر قراءة ملف المصحف: '+str(exc)

def _quran_full():
    st.subheader('📖 المصحف الكريم')
    data,error=_load_quran()
    if error:
        st.warning(error)
        surah=st.selectbox('اختر السورة', list(SURAHS), key='break_short_surah')
        st.markdown('<div style="direction:rtl;text-align:center;font-size:24px;line-height:2.5;color:#f4d6a1;background:#241710;padding:24px;border-radius:18px">'+html.escape(SURAHS[surah])+'</div>', unsafe_allow_html=True)
        return
    query=st.text_input('🔎 بحث باسم السورة',key='break_quran_search')
    choices=[(i,name) for i,(name,_) in enumerate(data,1) if query.strip() in name]
    if not choices:
        st.info('لا توجد سورة بهذا الاسم.')
        return
    chosen=st.selectbox('اختر السورة', choices, format_func=lambda x: f'{x[0]} - {x[1]}',key='break_full_surah')
    verses=data[chosen[0]-1][1]
    st.markdown('<div style="direction:rtl;text-align:center;font-size:23px;line-height:2.6;color:#f4d6a1;background:#241710;padding:24px;border-radius:18px">'+ ' ۞ '.join(html.escape(v) for v in verses)+'</div>',unsafe_allow_html=True)
    audio_dir=_BREAK_ASSETS/'audio'
    for suffix in ('.mp3','.ogg','.wav'):
        audio_path=audio_dir/(f'{chosen[0]:03d}'+suffix)
        if audio_path.is_file():
            st.audio(str(audio_path));break

def _chess_initial():
    return [list('rnbqkbnr'),list('pppppppp'),list('........'),list('........'),list('........'),list('........'),list('PPPPPPPP'),list('RNBQKBNR')]

def _chess_owner(p):
    if p=='.':return None
    return 'w' if p.isupper() else 'b'

def _chess_moves(b,r,c,attacks=False):
    p=b[r][c]
    if p=='.':return []
    side=_chess_owner(p); kind=p.lower(); result=[]
    def add(rr,cc):
        if 0<=rr<8 and 0<=cc<8 and (attacks or _chess_owner(b[rr][cc])!=side):
            if attacks or b[rr][cc]=='.' or b[rr][cc].lower()!='k': result.append((rr,cc))
    if kind=='p':
        d=-1 if side=='w' else 1
        if attacks:
            for dc in (-1,1):add(r+d,c+dc)
        else:
            if 0<=r+d<8 and b[r+d][c]=='.':
                add(r+d,c)
                if r==(6 if side=='w' else 1) and b[r+2*d][c]=='.':add(r+2*d,c)
            for dc in (-1,1):
                rr,cc=r+d,c+dc
                if 0<=rr<8 and 0<=cc<8 and b[rr][cc]!='.' and _chess_owner(b[rr][cc])!=side:add(rr,cc)
    elif kind=='n':
        for dr,dc in ((-2,-1),(-2,1),(2,-1),(2,1),(-1,-2),(-1,2),(1,-2),(1,2)):add(r+dr,c+dc)
    elif kind=='k':
        for dr in (-1,0,1):
            for dc in (-1,0,1):
                if dr or dc:add(r+dr,c+dc)
    else:
        dirs=[]
        if kind in ('r','q'):dirs += [(1,0),(-1,0),(0,1),(0,-1)]
        if kind in ('b','q'):dirs += [(1,1),(1,-1),(-1,1),(-1,-1)]
        for dr,dc in dirs:
            rr,cc=r+dr,c+dc
            while 0<=rr<8 and 0<=cc<8:
                if b[rr][cc]=='.':result.append((rr,cc))
                else:
                    if _chess_owner(b[rr][cc])!=side and (attacks or b[rr][cc].lower()!='k'):result.append((rr,cc))
                    break
                rr+=dr;cc+=dc
    return result

def _chess_check(b,side):
    king='K' if side=='w' else 'k'
    kings=[(r,c) for r in range(8) for c in range(8) if b[r][c]==king]
    if len(kings)!=1:return True
    square=kings[0]
    return any(square in _chess_moves(b,r,c,attacks=True) for r in range(8) for c in range(8) if b[r][c]!='.' and _chess_owner(b[r][c])!=side)

def _chess_apply(b, side, src, dst, ep=None, castle=None, promotion='q'):
    """Return a new board after a move, including special moves."""
    r,c=src; rr,cc=dst
    new=[row[:] for row in b]
    piece=new[r][c]
    new[r][c]='.'
    if piece.lower()=='p' and c!=cc and new[rr][cc]=='.' and ep==(rr,cc):
        new[r][cc]='.'  # en passant: captured pawn is on source rank
    new[rr][cc]=piece
    if piece.lower()=='k' and abs(cc-c)==2:
        if cc==6:
            new[r][5]=new[r][7];new[r][7]='.'
        elif cc==2:
            new[r][3]=new[r][0];new[r][0]='.'
    if piece=='P' and rr==0:new[rr][cc]=promotion.upper()
    if piece=='p' and rr==7:new[rr][cc]=promotion.lower()
    return new


def _chess_legal(b,side,r,c,ep=None,rights=None):
    if _chess_owner(b[r][c])!=side:return []
    rights=rights or set()
    piece=b[r][c]
    moves=list(_chess_moves(b,r,c))
    if piece.lower()=='p' and ep is not None:
        er,ec=ep
        d=-1 if side=='w' else 1
        if er==r+d and abs(ec-c)==1 and b[er][ec]=='.' and b[r][ec]==('p' if side=='w' else 'P'):
            moves.append((er,ec))
    if piece.lower()=='k' and not _chess_check(b,side):
        home=7 if side=='w' else 0
        if r==home and c==4:
            for letter,rook_col,empty,transit,dst in (
                ('K' if side=='w' else 'k',7,(5,6),5,6),
                ('Q' if side=='w' else 'q',0,(1,2,3),3,2),
            ):
                rook='R' if side=='w' else 'r'
                if letter in rights and b[home][rook_col]==rook and all(b[home][x]=='.' for x in empty):
                    # King cannot pass through check.
                    mid=_chess_apply(b,side,(r,c),(home,transit))
                    if not _chess_check(mid,side):moves.append((home,dst))
    legal=[]
    for rr,cc in moves:
        new=_chess_apply(b,side,(r,c),(rr,cc),ep)
        if not _chess_check(new,side):legal.append((rr,cc))
    return legal


def _chess():
    st.subheader('♟️ شطرنج — لاعبان على نفس الجهاز')
    b=st.session_state.setdefault('break_chess_board',_chess_initial())
    side=st.session_state.setdefault('break_chess_side','w')
    rights=st.session_state.setdefault('break_chess_rights',set('KQkq'))
    ep=st.session_state.get('break_chess_ep')
    selected=st.session_state.get('break_chess_selected')
    all_moves=[(r,c,rr,cc) for r in range(8) for c in range(8) if _chess_owner(b[r][c])==side for rr,cc in _chess_legal(b,side,r,c,ep,rights)]
    if not all_moves:
        st.error('كش مات — انتهت اللعبة' if _chess_check(b,side) else 'تعادل — لا توجد حركات قانونية')
    else:
        st.info(('دور الأبيض' if side=='w' else 'دور الأسود')+(' — الملك في كش!' if _chess_check(b,side) else ''))
    symbols={'K':'♔','Q':'♕','R':'♖','B':'♗','N':'♘','P':'♙','k':'♚','q':'♛','r':'♜','b':'♝','n':'♞','p':'♟','.' :'·'}
    possible=_chess_legal(b,side,*selected,ep,rights) if selected else []
    for r in range(8):
        cols=st.columns(8,gap='small')
        for c in range(8):
            icon=symbols[b[r][c]]
            marker='🟨' if selected==(r,c) else '🟢' if (r,c) in possible else ('⬜' if (r+c)%2 else '🟫')
            if cols[c].button(marker+icon,key=f'break_chess_{r}_{c}',use_container_width=True,disabled=not bool(all_moves)):
                if selected and (r,c) in possible:
                    sr,sc=selected
                    piece=b[sr][sc]
                    captured=b[r][c]
                    next_rights=set(rights)
                    if piece=='K':next_rights.difference_update('KQ')
                    if piece=='k':next_rights.difference_update('kq')
                    for sq,flag in [((7,0),'Q'),((7,7),'K'),((0,0),'q'),((0,7),'k')]:
                        if (sr,sc)==sq or (r,c)==sq:next_rights.discard(flag)
                    st.session_state['break_chess_board']=_chess_apply(b,side,(sr,sc),(r,c),ep)
                    st.session_state['break_chess_rights']=next_rights
                    st.session_state['break_chess_ep']=((r+sr)//2,c) if piece.lower()=='p' and abs(r-sr)==2 else None
                    st.session_state['break_chess_side']='b' if side=='w' else 'w'
                    st.session_state['break_chess_selected']=None
                else:
                    st.session_state['break_chess_selected']=(r,c) if _chess_owner(b[r][c])==side else None
                st.rerun()
    if st.button('🔄 بدء مباراة جديدة',key='break_chess_reset'):
        st.session_state['break_chess_board']=_chess_initial()
        st.session_state['break_chess_side']='w'
        st.session_state['break_chess_selected']=None
        st.session_state['break_chess_rights']=set('KQkq')
        st.session_state['break_chess_ep']=None
        st.rerun()


def _chess_notice():
    st.subheader('♟️ الشطرنج')
    st.info('الشطرنج الكامل يحتاج محرك لعب وواجهة مستقلة؛ لم نضفه في هذه النسخة حتى لا نعرض لعبة غير مكتملة.')


def can_access():
    if not st.session_state.get("logged_in"):
        return False
    role = st.session_state.get("role", "")
    if role in ("Cashier", "Super_Admin", "Admin"):
        return True
    user_id = st.session_state.get("user_id")
    branch_id = st.session_state.get("branch_id")
    if user_id is None:
        return False
    conn = None
    try:
        from offline_store import get_local_connection
        from views.scoped_permissions import has_scoped_permission, scoped_branch_ids
        conn = get_local_connection()
        if branch_id is not None:
            return has_scoped_permission(conn, user_id, branch_id, "cashier_break_access")
        return bool(scoped_branch_ids(conn, user_id, "cashier_break_access"))
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()


def _media_directories():
    root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
    folders = {
        "audio": root / "Media" / "Audio",
        "images": root / "Media" / "Images",
        "videos": root / "Media" / "Videos",
    }
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    return folders


def _media_files(folder, extensions):
    try:
        return sorted(
            (path for path in folder.iterdir()
             if path.is_file() and not path.is_symlink() and path.suffix.lower() in extensions),
            key=lambda path: path.name.casefold(),
        )
    except OSError:
        return []


def _display_file_name(path):
    return Path(path).stem


def _media_playlist(files, state_key, key_prefix, page_size=12):
    names=[path.name for path in files]
    if not names:return None
    if st.session_state.get(state_key) not in names:
        st.session_state[state_key]=names[0]
    pages=max(1,(len(files)+page_size-1)//page_size)
    page_key=key_prefix+'_page'
    page=max(0,min(int(st.session_state.get(page_key,0)),pages-1))
    if pages>1:
        st.select_slider('الصفحة',options=list(range(1,pages+1)),value=page+1,
                         key=page_key+'_select',on_change=lambda:st.session_state.__setitem__(page_key,st.session_state[page_key+'_select']-1))
        page=int(st.session_state.get(page_key,page))
    start=page*page_size
    for offset,path in enumerate(files[start:start+page_size]):
        index=start+offset
        cols=st.columns(3)
        if cols[offset%3].button(_display_file_name(path),key=f'{key_prefix}_file_{index}',use_container_width=True):
            st.session_state[state_key]=path.name
            st.session_state['_break_autoplay']=True
    selected=st.session_state.get(state_key)
    return next((path for path in files if path.name==selected),files[0])


def _next_file(names, state_key, mode, step):
    current=st.session_state.get(state_key,names[0])
    index=names.index(current) if current in names else 0
    st.session_state[state_key]=random.choice(names) if mode=='عشوائي' else names[(index+step)%len(names)]
    st.session_state['_break_autoplay']=True
    st.rerun()


def _audio_section(folder):
    files=_media_files(folder,{'.mp3','.wav','.m4a'})
    if not files:
        st.info('لا توجد ملفات صوتية.')
        return
    selected=_media_playlist(files,'break_audio_track','break_audio')
    st.subheader(_display_file_name(selected))
    repeat=st.checkbox('تكرار الملف',key='break_audio_repeat')
    autoplay=bool(st.session_state.pop('_break_autoplay',False))
    try:st.audio(str(selected),loop=repeat,autoplay=autoplay)
    except TypeError:st.audio(str(selected),loop=repeat)
    mode=st.selectbox('ترتيب التشغيل',['متتابع','عشوائي'],key='break_audio_mode')
    previous,next_col,random_col=st.columns(3)
    names=[path.name for path in files]
    if previous.button('⏮ السابق',key='break_audio_prev',use_container_width=True):_next_file(names,'break_audio_track',mode,-1)
    if next_col.button('التالي ⏭',key='break_audio_next',use_container_width=True):_next_file(names,'break_audio_track',mode,1)
    if random_col.button('🔀 عشوائي',key='break_audio_random',use_container_width=True):_next_file(names,'break_audio_track','عشوائي',1)


def _open_full_image(path):
    if not hasattr(st,'dialog'):
        st.image(str(path),use_container_width=True)
        return
    @st.dialog(_display_file_name(path),width='large')
    def _dialog():
        st.image(str(path),use_container_width=True)
        if st.button('إغلاق العرض',key='break_image_full_close'):
            st.rerun()
    _dialog()


def _images_section(folder):
    files=_media_files(folder,{'.jpg','.jpeg','.png','.webp'})
    if not files:
        st.info('لا توجد صور.')
        return
    selected=_media_playlist(files,'break_image_file','break_images',page_size=9)
    mode=st.selectbox('العرض',['يدوي','شرائح متتابعة','شرائح عشوائية'],key='break_images_mode')
    delay=st.slider('مدة عرض الصورة بالثواني',2,30,5,key='break_image_delay') if mode!='يدوي' else None
    names=[path.name for path in files]
    key='break_image_file'
    if mode=='يدوي':
        left,right=st.columns(2)
        if left.button('⏮ السابقة',key='break_image_prev',use_container_width=True):_next_file(names,key,'متتابع',-1)
        if right.button('التالية ⏭',key='break_image_next',use_container_width=True):_next_file(names,key,'متتابع',1)
        selected=next((p for p in files if p.name==st.session_state.get(key)),files[0])
        st.image(str(selected),caption=_display_file_name(selected),use_container_width=True)
    elif hasattr(st,'fragment'):
        @st.fragment(run_every=delay)
        def _slideshow():
            index=next((i for i,p in enumerate(files) if p.name==st.session_state.get(key)),0)
            current=files[index]
            st.image(str(current),caption=_display_file_name(current),use_container_width=True)
            if mode=='شرائح عشوائية':
                choices=[i for i in range(len(files)) if i!=index]
                index=random.choice(choices) if choices else index
            else:index=(index+1)%len(files)
            st.session_state[key]=files[index].name
        _slideshow()
    else:
        st.image(str(selected),caption=_display_file_name(selected),use_container_width=True)
    if st.button('⛶ ملء الشاشة',key='break_image_fullscreen',use_container_width=True):
        current=next((p for p in files if p.name==st.session_state.get(key)),selected)
        _open_full_image(current)


def _video_section(folder):
    files=_media_files(folder,{'.mp4','.webm'})
    if not files:
        st.info('لا توجد ملفات فيديو.')
        return
    selected=_media_playlist(files,'break_video_file','break_video')
    st.subheader(_display_file_name(selected))
    repeat=st.checkbox('تكرار الفيديو',key='break_video_repeat')
    autoplay=bool(st.session_state.pop('_break_autoplay',False))
    try:st.video(str(selected),loop=repeat,autoplay=autoplay)
    except TypeError:st.video(str(selected),loop=repeat)
    mode=st.selectbox('ترتيب التشغيل',['متتابع','عشوائي'],key='break_video_mode')
    previous,next_col=st.columns(2)
    names=[path.name for path in files]
    if previous.button('⏮ السابق',key='break_video_prev',use_container_width=True):_next_file(names,'break_video_file',mode,-1)
    if next_col.button('التالي ⏭',key='break_video_next',use_container_width=True):_next_file(names,'break_video_file',mode,1)

def _snake():
    size = 8
    game = st.session_state.setdefault("break_snake", {
        "body": [(3, 3), (2, 3), (1, 3)], "food": (5, 4), "direction": (1, 0), "over": False,
    })
    controls = st.columns(4)
    for col, label, direction in zip(controls, ("⬆️", "⬅️", "➡️", "⬇️"),
                                     ((0, -1), (-1, 0), (1, 0), (0, 1))):
        if col.button(label, key="break_snake_dir_" + label):
            game["direction"] = direction
    if st.button("تحريك", key="break_snake_step", disabled=game["over"]):
        head = game["body"][0]
        dx, dy = game["direction"]
        nxt = (head[0] + dx, head[1] + dy)
        if (not 0 <= nxt[0] < size or not 0 <= nxt[1] < size or nxt in game["body"]):
            game["over"] = True
        else:
            game["body"].insert(0, nxt)
            if nxt == game["food"]:
                empty = [(x, y) for x in range(size) for y in range(size) if (x, y) not in game["body"]]
                game["food"] = random.choice(empty) if empty else nxt
            else:
                game["body"].pop()
        st.rerun()
    if game["over"]:
        st.warning("انتهت اللعبة.")
    grid = []
    for y in range(size):
        grid.append(["🐍" if (x, y) == game["body"][0] else
                     "🟩" if (x, y) in game["body"] else
                     "🍎" if (x, y) == game["food"] else "·" for x in range(size)])
    st.dataframe(grid, hide_index=True, use_container_width=True)
    if st.button("لعبة جديدة", key="break_snake_reset"):
        del st.session_state["break_snake"]
        st.rerun()


def _tetris():
    width, height = 8, 12
    game = st.session_state.setdefault("break_tetris", {
        "board": [[0] * width for _ in range(height)], "piece": 0, "rotation": 0,
    })
    shapes = [
        [(0, 0), (1, 0), (0, 1), (1, 1)],
        [(0, 0), (1, 0), (2, 0), (3, 0)],
        [(0, 0), (1, 0), (2, 0), (1, 1)],
    ]
    piece = shapes[game["piece"] % len(shapes)][:]
    for _ in range(game.get("rotation", 0) % 4):
        piece = [(max(y for _x, y in piece) - y, x) for x, y in piece]
        min_x, min_y = min(x for x, _y in piece), min(y for _x, y in piece)
        piece = [(x - min_x, y - min_y) for x, y in piece]
    max_x = max(dx for dx, _dy in piece)
    max_y = max(dy for _dx, dy in piece)
    xkey, ykey = "break_tetris_x", "break_tetris_y"
    x = min(max(0, int(st.session_state.get(xkey, 2))), width - max_x - 1)
    y = min(max(0, int(st.session_state.get(ykey, 0))), height - max_y - 1)

    def fits(candidate_x, candidate_y):
        return all(
            0 <= candidate_x + dx < width
            and 0 <= candidate_y + dy < height
            and not game["board"][candidate_y + dy][candidate_x + dx]
            for dx, dy in piece
        )

    controls = st.columns(4)
    if controls[0].button("⬅️", key="break_tetris_left"):
        x = max(0, x - 1)
    if controls[1].button("➡️", key="break_tetris_right"):
        x = min(width - max_x - 1, x + 1)
    if controls[2].button("⬇️", key="break_tetris_down"):
        if fits(x, y + 1):
            y += 1
    if controls[3].button("تدوير", key="break_tetris_rotate"):
        game["rotation"] = (game.get("rotation", 0) + 1) % 4
        st.rerun()
    if st.button("إسقاط القطعة", key="break_tetris_drop"):
        while fits(x, y + 1):
            y += 1
        if fits(x, y):
            for dx, dy in piece:
                game["board"][y + dy][x + dx] = 1
            complete = [row for row in game["board"] if not all(row)]
            game["board"] = [[0] * width for _ in range(height - len(complete))] + complete
            game["piece"] += 1
            game["rotation"] = 0
            x, y = 2, 0
        else:
            st.warning("انتهت اللعبة.")
    st.session_state[xkey], st.session_state[ykey] = x, y
    visible = [row[:] for row in game["board"]]
    if fits(x, y):
        for dx, dy in piece:
            visible[y + dy][x + dx] = 2
    st.dataframe(
        [["🟨" if cell == 2 else "🟦" if cell else "·" for cell in row] for row in visible],
        hide_index=True, use_container_width=True,
    )
    if st.button("لعبة جديدة", key="break_tetris_reset"):
        st.session_state.pop("break_tetris", None)
        st.session_state.pop(xkey, None)
        st.session_state.pop(ykey, None)
        st.rerun()


def _solitaire():
    """Offline single-card Klondike with stock, tableau, and four foundations."""
    key = "break_solitaire"
    if key not in st.session_state:
        deck = [(rank, suit) for suit in "♠♥♦♣" for rank in range(1, 14)]
        random.shuffle(deck)
        tableau = []
        for column in range(7):
            tableau.append([(deck.pop(), row == column) for row in range(column + 1)])
        st.session_state[key] = {
            "stock": [(card, False) for card in deck], "waste": [],
            "tableau": tableau, "foundations": {suit: [] for suit in "♠♥♦♣"},
            "selected": None,
        }
    game = st.session_state[key]

    def label(card):
        return {1: "A", 11: "J", 12: "Q", 13: "K"}.get(card[0], str(card[0])) + card[1]

    def selected_card():
        source = game["selected"]
        if not source:
            return None
        kind, column, offset = source
        if kind == "waste":
            return [game["waste"][-1][0]] if game["waste"] else None
        return [card for card, _face in game["tableau"][column][offset:]]

    st.caption("رتّب الأوراق بالألوان المتبادلة، واجمع الأنواع من الآس إلى الملك.")
    stock, waste = st.columns(2)
    if stock.button("سحب من المجموعة (" + str(len(game["stock"])) + ")", key="break_sol_stock"):
        if game["stock"]:
            game["waste"].append((game["stock"].pop()[0], True))
        elif game["waste"]:
            game["stock"] = [(card, False) for card, _face in reversed(game["waste"])]
            game["waste"] = []
        game["selected"] = None
    if game["waste"]:
        if waste.button(label(game["waste"][-1][0]), key="break_sol_waste"):
            game["selected"] = ("waste", None, None)
    foundation_cols = st.columns(4)
    for suit, col in zip("♠♥♦♣", foundation_cols):
        pile = game["foundations"][suit]
        if col.button(label(pile[-1]) if pile else "A" + suit, key="break_sol_foundation_" + suit):
            cards = selected_card()
            if cards and len(cards) == 1 and cards[0][1] == suit:
                if (not pile and cards[0][0] == 1) or (pile and cards[0][0] == pile[-1][0] + 1):
                    source = game["selected"]
                    if source[0] == "waste":
                        game["waste"].pop()
                    else:
                        game["tableau"][source[1]].pop()
                        if game["tableau"][source[1]]:
                            top, _ = game["tableau"][source[1]][-1]
                            game["tableau"][source[1]][-1] = (top, True)
                    pile.append(cards[0])
                    game["selected"] = None
    columns = st.columns(7)
    for index, pile in enumerate(game["tableau"]):
        with columns[index]:
            if st.button("وضع هنا", key="break_sol_target_" + str(index)):
                cards = selected_card()
                target = game["tableau"][index]
                if cards:
                    first = cards[0]
                    target_card = target[-1][0] if target and target[-1][1] else None
                    target_color = target_card[1] in "♥♦" if target_card else None
                    first_color = first[1] in "♥♦"
                    valid = ((target_card is None and first[0] == 13) or
                             (target_card and target_card[0] == first[0] + 1 and target_color != first_color))
                    source = game["selected"]
                    if valid and not (source[0] == "tableau" and source[1] == index):
                        if source[0] == "waste":
                            target.append((game["waste"].pop()[0], True))
                        else:
                            moved = game["tableau"][source[1]][source[2]:]
                            del game["tableau"][source[1]][source[2]:]
                            target.extend(moved)
                            if game["tableau"][source[1]]:
                                top, _ = game["tableau"][source[1]][-1]
                                game["tableau"][source[1]][-1] = (top, True)
                        game["selected"] = None
            for offset, (card, face_up) in enumerate(pile):
                name = label(card) if face_up else "🂠"
                if st.button(name, key=f"break_sol_card_{index}_{offset}"):
                    game["selected"] = ("tableau", index, offset) if face_up else None
    if st.button("لعبة جديدة", key="break_sol_reset"):
        st.session_state.pop(key, None)
        st.rerun()


def _games_section():
    games=[('⭕','إكس أو'),('🔢','سودوكو'),('♟️','الشطرنج'),('🃏','سوليتير'),
           ('🐍','الثعبان'),('🧱','تتريس'),('🧠','تحدي الذاكرة'),('🔤','ترتيب الكلمات')]
    selected=st.session_state.get('break_game','إكس أو')
    columns=st.columns(4)
    for index,(icon,name) in enumerate(games):
        if columns[index%4].button(icon+'\n'+name,key='break_game_pick_'+str(index),use_container_width=True):
            st.session_state['break_game']=name
            selected=name
    st.subheader(selected)
    if selected=='إكس أو':_ttt()
    elif selected=='سودوكو':_sudoku()
    elif selected=='الشطرنج':_chess()
    elif selected=='سوليتير':_solitaire()
    elif selected=='الثعبان':_snake()
    elif selected=='تتريس':_tetris()
    elif selected=='تحدي الذاكرة':_memory()
    else:_words()


def _clear_break_activity():
    for key in list(st.session_state):
        if key.startswith(('break_','sherif_break_','_break_')):
            st.session_state.pop(key,None)

def show():
    if not can_access():
        st.error('لا تملك صلاحية فتح استراحة شريف.')
        st.stop()
    role=st.session_state.get('role','')
    _css()
    st.markdown('<div class="break-head"><h1>☕ استراحة شريف</h1></div>',unsafe_allow_html=True)
    if role=='Cashier':
        if st.button('العودة إلى نقطة البيع',key='break_back_top',use_container_width=True):
            for key in list(st.session_state):
                if key.startswith(('break_','_break_','sherif_break_')) and key!='break_show_unlock':st.session_state.pop(key,None)
            st.session_state['break_show_unlock']=True
            st.rerun()
        if st.session_state.get('break_show_unlock'):
            _unlock()
            st.stop()
    elif st.button('العودة إلى البرنامج',key='break_back_top',use_container_width=True):
        previous=st.session_state.pop('_cashier_break_return_page',None)
        st.session_state['cashier_break_locked']=False
        _clear_break_activity()
        if previous:st.session_state['page']=previous
        st.rerun()

    try:folders=_media_directories()
    except OSError:
        st.warning('مجلدات الوسائط غير متاحة.')
        folders=None
    sections=[('🎵','الصوتيات'),('🖼️','الصور'),('🎬','الفيديو'),('🎮','الألعاب')]
    st.markdown('<style>[data-testid="stMainBlockContainer"]{max-width:100%!important;padding:.5rem 1.2rem 1.5rem!important}.break-head{padding:10px 18px!important;margin-bottom:8px}.break-head h1{margin:0!important}.stApp [data-testid="stHorizontalBlock"] [data-testid="stButton"] button{min-height:58px!important;font-size:19px!important;font-weight:900!important}</style>',unsafe_allow_html=True)
    columns=st.columns(4)
    current=st.session_state.setdefault('sherif_break_section','الصوتيات')
    for index,(icon,label) in enumerate(sections):
        if columns[index].button(icon+'  '+label,key='sherif_break_section_'+str(index),use_container_width=True):
            st.session_state['sherif_break_section']=label
            st.session_state.pop('_break_autoplay',None)
            st.rerun()
    section=st.session_state.get('sherif_break_section',current)
    if section=='الصوتيات':
        if folders:_audio_section(folders['audio'])
        else:st.info('مجلد الصوتيات غير متاح.')
    elif section=='الصور':
        if folders:_images_section(folders['images'])
        else:st.info('مجلد الصور غير متاح.')
    elif section=='الفيديو':
        if folders:_video_section(folders['videos'])
        else:st.info('مجلد الفيديو غير متاح.')
    else:_games_section()
    st.stop()
