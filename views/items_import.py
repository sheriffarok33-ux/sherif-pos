_PAGE_ERROR_UI_REVISION = 70
from views.page_guard import show_operation_error
from views.ui_feedback import ui_field, ui_form, ui_submit, notify_success, reset_page_fields
from views.ui_common import back_button
from datetime import date, datetime
import io
import sqlite3

import pandas as pd
import streamlit as st

from database import get_db_connection


REQUIRED_COLUMNS = [
    "كود الصنف",
    "اسم الصنف",
    "الوحدة",
    "الكمية",
    "سعر الشراء",
    "سعر البيع",
]


def clean_code(value):
    """Preserve text identifiers; remove Excel's trailing .0 on numeric codes."""
    from views.inventory import normalize_barcode
    if pd.isna(value):return ''
    return normalize_barcode(value)


def clean_text(value):
    if pd.isna(value):
        return ""
    return str(value).strip()


def clean_number(value, default=0.0):
    if pd.isna(value) or str(value).strip() == "":
        return float(default)
    value = str(value).strip().replace(",", "")
    return float(value)


def clean_unit(value):
    value = clean_text(value).lower()
    piece_values = {"قطعة", "قطعه", "piece", "pcs", "pc"}
    kg_values = {"كجم", "كيلو", "كيلوجرام", "kg", "kilogram"}

    if value in piece_values:
        return "piece"
    if value in kg_values:
        return "kg"

    raise ValueError("الوحدة يجب أن تكون قطعة أو كجم فقط.")


def unit_arabic(unit_type):
    return "قطعة" if unit_type == "piece" else "كجم"


def clean_expiry(value):
    if pd.isna(value) or str(value).strip() == "":
        return None

    try:
        return pd.to_datetime(value).date()
    except Exception:
        raise ValueError(f"تاريخ الصلاحية ({value}) غير صحيح.")


def ensure_inventory_batches(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS inventory_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL,
            branch_id INTEGER NOT NULL,
            quantity NUMERIC DEFAULT 0,
            remaining_quantity NUMERIC DEFAULT 0,
            received_date DATE DEFAULT CURRENT_DATE,
            expiry_date DATE,
            unit_cost NUMERIC DEFAULT 0,
            source_type TEXT DEFAULT 'inventory',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (item_id) REFERENCES items(id) ON DELETE CASCADE,
            FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_inventory_batches_expiry
        ON inventory_batches(branch_id, expiry_date)
    """)


def add_batch(conn, item_id, branch_id, qty, buy_price, expiry_date,
              source_type="excel_import"):
    if expiry_date is None or float(qty) <= 0:
        return

    conn.execute("""
        INSERT INTO inventory_batches (
            item_id, branch_id, quantity, remaining_quantity,
            received_date, expiry_date, unit_cost, source_type
        )
        VALUES (?, ?, ?, ?, CURRENT_DATE, ?, ?, ?)
    """, (
        item_id, branch_id, qty, qty,
        expiry_date, buy_price, source_type
    ))


def excel_template_bytes():
    df = pd.DataFrame([
        {
            "كود الصنف": "1001",
            "اسم الصنف": "مثال قطعة",
            "كود الميزان": "",
            "سعر الميزان": "",

            "الوحدة": "قطعة",
            "الكمية": 24,
            "سعر الشراء": 2.5,
            "سعر البيع": 4.0,
            "تاريخ الصلاحية": "",
        },
        {
            "كود الصنف": "2001",
            "اسم الصنف": "مثال بالكيلو",
            "كود الميزان": "90",
            "سعر الميزان": 25.0,

            "الوحدة": "كجم",
            "الكمية": 10.5,
            "سعر الشراء": 18.0,
            "سعر البيع": 25.0,
            "تاريخ الصلاحية": date.today(),
        },
    ])

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="الأصناف")
        ws = writer.book["الأصناف"]
        widths = [18, 30, 18, 18, 15, 15, 18, 18, 20]
        for i, width in enumerate(widths, 1):
            ws.column_dimensions[chr(64 + i)].width = width

    return output.getvalue()


def get_branches():
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT id, branch_name FROM branches ORDER BY branch_name"
        ).fetchall()
    finally:
        conn.close()


def _optional_number(value):
    if pd.isna(value) or str(value).strip() == "":
        return None
    return clean_number(value)


def _reduce_inventory_batches(conn, item_id, branch_id, reduction, old_quantity):
    """Reduce stock first from untracked quantity, then from earliest-expiry lots."""
    reduction = float(reduction)
    if reduction <= 0:
        return
    tracked = float(conn.execute(
        "SELECT COALESCE(SUM(CAST(remaining_quantity AS REAL)),0) FROM inventory_batches WHERE item_id=? AND branch_id=?",
        (item_id, branch_id),
    ).fetchone()[0] or 0)
    if tracked > float(old_quantity) + 1e-6:
        raise ValueError("كميات دفعات الصلاحية غير متسقة مع رصيد الصنف؛ لم يُحدّث الرصيد.")
    untracked = max(float(old_quantity) - tracked, 0.0)
    reduction = max(reduction - min(reduction, untracked), 0.0)
    if reduction <= 1e-9:
        return
    batches = conn.execute(
        "SELECT id,remaining_quantity FROM inventory_batches WHERE item_id=? AND branch_id=? AND CAST(remaining_quantity AS REAL)>0 ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END, expiry_date, id",
        (item_id, branch_id),
    ).fetchall()
    for batch in batches:
        available = max(float(batch["remaining_quantity"] or 0), 0.0)
        take = min(available, reduction)
        if take:
            conn.execute(
                "UPDATE inventory_batches SET remaining_quantity=? WHERE id=?",
                (max(available - take, 0.0), batch["id"]),
            )
            reduction -= take
        if reduction <= 1e-9:
            break
    if reduction > 1e-6:
        raise ValueError("تعذر مطابقة الرصيد الجديد مع دفعات الصلاحية؛ لم يُحدّث الرصيد.")


def show_page():
    back_button(key="back_items_import")
    st.title("📥 استيراد الأصناف من Excel")

    branches = get_branches()
    if not branches:
        st.warning("لا توجد فروع مسجلة.")
        return

    branch_map = {row["branch_name"]: row["id"] for row in branches}
    all_branches_label = "جميع الفروع"
    branch_options = [all_branches_label] + list(branch_map.keys())
    selected_branch = st.session_state.get("items_import_branch")
    if selected_branch not in branch_options:
        legacy_prefix = "_entry_items_import:168_"
        legacy_keys = [key for key in st.session_state if str(key).startswith(legacy_prefix)]
        for legacy_key in reversed(legacy_keys):
            previous = st.session_state.get(legacy_key)
            if isinstance(previous, str):
                if previous.startswith("جميع الفروع"):
                    selected_branch = all_branches_label
                    break
                if previous in branch_map:
                    selected_branch = previous
                    break
    if selected_branch not in branch_options:
        selected_branch = all_branches_label
    st.session_state.setdefault("items_import_branch", selected_branch)
    branch_name = ui_field(
        st.selectbox, "items_import:168", "الفرع", branch_options,
        index=branch_options.index(st.session_state["items_import_branch"]),
        key="items_import_branch",
    )
    all_branches = branch_name == all_branches_label
    target_branches = list(branch_map.items()) if all_branches else [(branch_name, branch_map[branch_name])]

    st.download_button(
        "⬇️ تحميل نموذج Excel",
        excel_template_bytes(),
        "نموذج_استيراد_الأصناف_قطعة_او_كجم.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )

    uploaded = ui_field(
        st.file_uploader, "items_import:216", "اختر ملف Excel",
        type=["xlsx"], key="items_import_excel",
    )
    if uploaded is None:
        return

    try:
        df = _read_items_excel(uploaded)
    except Exception as exc:
        show_operation_error(exc, announce=True, context="views/items_import.py:read")
        return

    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        st.error("الأعمدة التالية غير موجودة في الملف: " + "، ".join(missing))
        return
    if df.empty:
        st.error("لا توجد أصناف في الملف.")
        return

    code_counts = {}
    for value in df["كود الصنف"]:
        code = clean_code(value)
        if code:
            code_counts[code] = code_counts.get(code, 0) + 1
    duplicates = sorted(code for code, count in code_counts.items() if count > 1)
    if duplicates:
        st.error("كود الصنف مكرر في الملف: " + "، ".join(duplicates[:20]))
        return

    st.markdown("### معاينة")
    st.dataframe(df, use_container_width=True, hide_index=True)
    if not st.button("استيراد وتحديث الأصناف", type="primary", use_container_width=True):
        return

    conn = get_db_connection()
    imported_count = 0
    new_count = 0
    updated_count = 0
    skipped = []
    scale_updates = {}
    try:
        ensure_inventory_batches(conn)
        progress = st.progress(0)
        status = st.empty()
        total = max(len(df) * len(target_branches), 1)
        processed = 0

        for idx, row in df.iterrows():
            for target_branch_name, branch_id in target_branches:
                processed += 1
                excel_row = idx + 2
                savepoint = f"import_row_{processed}"
                try:
                    conn.execute(f"SAVEPOINT {savepoint}")
                    code = clean_code(row["كود الصنف"])
                    name = clean_text(row["اسم الصنف"])
                    unit_type = clean_unit(row["الوحدة"])
                    qty_value = _optional_number(row["الكمية"])
                    if qty_value is None:
                        raise ValueError("الكمية مطلوبة.")
                    qty = float(qty_value)
                    buy_value = _optional_number(row["سعر الشراء"])
                    sale_value = _optional_number(row["سعر البيع"])
                    scale_code = clean_code(row.get("كود الميزان", "")) or None
                    expiry = clean_expiry(row.get("تاريخ الصلاحية"))
                    scale_value = row.get("سعر الميزان")
                    scale_present = not (pd.isna(scale_value) or str(scale_value).strip() == "")

                    if not code:
                        raise ValueError("كود الصنف فارغ.")
                    if not name:
                        raise ValueError("اسم الصنف فارغ.")
                    if qty < 0:
                        raise ValueError("الكمية لا يمكن أن تكون سالبة.")
                    if expiry is not None and expiry < date.today():
                        raise ValueError("تاريخ الصلاحية منتهٍ.")
                    from views.inventory import assert_barcode_available
                    assert_barcode_available(conn, code, name)

                    raw = getattr(conn, "_conn", conn)
                    lock_clause = "" if isinstance(raw, sqlite3.Connection) else " FOR UPDATE"
                    matches = conn.execute(
                        "SELECT id,item_code,item_name,quantity,buy_price,avg_cost,sale_price,scale_code,scale_price,COALESCE(unit_type,'piece') AS unit_type FROM items WHERE branch_id=? AND item_code=? ORDER BY id" + lock_clause,
                        (branch_id, code),
                    ).fetchall()
                    if len(matches) > 1:
                        raise ValueError("كود الصنف مرتبط بأكثر من صنف في الفرع.")

                    if matches:
                        existing = matches[0]
                        stored_unit = existing["unit_type"] or "piece"
                        if stored_unit != unit_type:
                            raise ValueError(
                                f"وحدة الصنف الحالية {unit_arabic(stored_unit)} ولا يمكن تغييرها إلى {unit_arabic(unit_type)} من الاستيراد."
                            )
                        item_id = existing["id"]
                        old_qty = float(existing["quantity"] or 0)
                        if old_qty < 0:
                            raise ValueError("رصيد الصنف الحالي غير صالح.")
                        old_buy = float(existing["buy_price"] or 0)
                        buy_price = old_buy if buy_value is None else float(buy_value)
                        sale_price = float(existing["sale_price"] or 0) if sale_value is None else float(sale_value)
                        if buy_price < 0:
                            raise ValueError("سعر الشراء لا يمكن أن يكون سالبًا.")
                        if sale_price <= 0:
                            raise ValueError("سعر البيع يجب أن يكون أكبر من صفر.")

                        if all_branches:
                            new_qty = old_qty
                            new_avg = float(existing["avg_cost"] or old_buy)
                        else:
                            new_qty = qty
                            old_avg = float(existing["avg_cost"] or old_buy)
                            if new_qty > old_qty:
                                increase = new_qty - old_qty
                                new_avg = ((old_qty * old_avg) + (increase * buy_price)) / new_qty if new_qty else buy_price
                            else:
                                new_avg = old_avg
                                if new_qty < old_qty:
                                    _reduce_inventory_batches(conn, item_id, branch_id, old_qty - new_qty, old_qty)

                        conn.execute(
                            "UPDATE items SET item_name=?,quantity=?,buy_price=?,avg_cost=?,sale_price=?,unit_type=?,scale_code=COALESCE(?,scale_code),pieces_per_carton=1 WHERE id=?",
                            (name, new_qty, buy_price, new_avg, sale_price, unit_type, scale_code, item_id),
                        )
                        if not all_branches and new_qty > old_qty:
                            add_batch(conn, item_id, branch_id, new_qty - old_qty, buy_price, expiry, "excel_import")
                        updated_count += 1
                    else:
                        buy_price = 0.0 if buy_value is None else float(buy_value)
                        sale_price = 0.0 if sale_value is None else float(sale_value)
                        if buy_price < 0:
                            raise ValueError("سعر الشراء لا يمكن أن يكون سالبًا.")
                        if sale_price <= 0:
                            raise ValueError("سعر البيع يجب أن يكون أكبر من صفر.")
                        initial_qty = 0.0 if all_branches else qty
                        inserted = conn.execute(
                            "INSERT INTO items (branch_id,item_code,item_name,quantity,buy_price,avg_cost,sale_price,unit_type,scale_code,pieces_per_carton) VALUES (?,?,?,?,?,?,?,?,?,1) RETURNING id",
                            (branch_id, code, name, initial_qty, buy_price, buy_price, sale_price, unit_type, scale_code),
                        ).fetchone()
                        item_id = inserted["id"]
                        if initial_qty > 0:
                            add_batch(conn, item_id, branch_id, initial_qty, buy_price, expiry, "excel_import")
                        new_count += 1

                    if scale_present:
                        from views.scale_prices import valid_price
                        normalized_scale = valid_price(scale_value)
                        if normalized_scale is None:
                            scale_present = False
                        elif unit_type != "kg":
                            raise ValueError("سعر الميزان مخصص للأصناف بالكيلو فقط.")
                        else:
                            scale_updates.setdefault(branch_id, []).append({"كود الصنف": code, "سعر الميزان": str(normalized_scale)})

                    imported_count += 1
                    conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                except Exception as exc:
                    try:
                        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                    except Exception:
                        pass
                    skipped.append({
                        "صف Excel": excel_row,
                        "الفرع": target_branch_name,
                        "كود الصنف": clean_text(row.get("كود الصنف", "")),
                        "اسم الصنف": clean_text(row.get("اسم الصنف", "")),
                        "سبب التخطي": str(exc),
                    })
                progress.progress(min(processed / total, 1.0))
                status.write(f"تمت معالجة {processed} من {total}")

        if scale_updates:
            from views.scale_prices import import_prices
            actor_id = st.session_state.get("user_id")
            for branch_id, rows in scale_updates.items():
                import_prices(conn, actor_id, [branch_id], rows)
        conn.commit()
        progress.progress(1.0)
        status.empty()
    except Exception as exc:
        conn.rollback()
        show_operation_error(exc, announce=True, context="views/items_import.py:import")
        return
    finally:
        conn.close()

    notify_success(
        f"انتهى الاستيراد — نجح: {imported_count} | جديد: {new_count} | محدث: {updated_count} | تم تخطيه: {len(skipped)}",
        reset=imported_count > 0,
    )
    if skipped:
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            pd.DataFrame(skipped).to_excel(writer, index=False, sheet_name="Skipped_Rows")
        st.session_state["_operation_success"]["report"] = output.getvalue()
    st.rerun()

def _read_items_excel(uploaded):
    """Keep textual identifiers and Excel zero-padding; never rewrite the workbook."""
    import re
    from openpyxl import load_workbook
    from views.inventory import normalize_barcode
    raw=uploaded.getvalue() if hasattr(uploaded,'getvalue') else uploaded.read()
    df=pd.read_excel(io.BytesIO(raw),dtype=object)
    book=load_workbook(io.BytesIO(raw),read_only=True,data_only=True)
    try:
        sheet=book.worksheets[0]
        headers={str(cell.value or '').strip():idx+1 for idx,cell in enumerate(next(sheet.iter_rows(min_row=1,max_row=1)))}
        for name in ('كود الصنف','كود الميزان'):
            if name not in df.columns or name not in headers:continue
            values=[]
            for index in range(len(df)):
                cell=sheet.cell(row=index+2,column=headers[name]);value=cell.value
                if isinstance(value,(int,float)) and abs(value)>=10**15:
                    raise ValueError('باركود Excel الطويل يجب حفظه كنص لتجنب فقد دقة الأرقام.')
                code=normalize_barcode(value)
                if isinstance(value,(int,float)) and not isinstance(value,bool) and re.fullmatch(r'0{2,40}',cell.number_format or ''):
                    code=code.zfill(len(cell.number_format))
                values.append(code)
            df[name]=values
    finally:book.close()
    return df
