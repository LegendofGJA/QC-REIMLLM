"""
excel_core.py — Isi data ke template Excel FORM_REIMBURSE.

Menangani:
  - header info (Name/Department/Purpose/Bank Acc),
  - periode E6/E7 (timestamp struk pertama & terakhir),
  - penulisan baris data mulai DATA_START_ROW,
  - perluasan baris otomatis bila data > baris tersedia,
  - total otomatis (formula SUM).
"""

import calendar
from collections import Counter
import io
import os
import re
import zipfile
from datetime import date, datetime

import openpyxl

from reim_extract_core import (
    DEFAULT_PERTALITE_PRICE,
    _as_date,
    compute_pertalite_amount,
)

TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "FORM_REIMBURSE_template.xlsx",
)
DATA_START_ROW = 12
DATA_END_ROW_DEFAULT = 61
TOTAL_ROW_DEFAULT = 62
SHEET_NAME = "FORM"

# Sheet index (1-based, urutan di workbook.xml) yang punya gambar header.
# template FORM_REIMBURSE menaruh logo perusahaan di sheet pertama.
_SHEET_XML = "xl/worksheets/sheet1.xml"
_SHEET_RELS = "xl/worksheets/_rels/sheet1.xml.rels"
_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_DRAWING_NS = ("http://schemas.openxmlformats.org/officeDocument/2006/"
               "relationships/drawing")


def _guess_sheet(ws):
    return ws


def _reinsert_media(out_bytes: bytes, src_path: str) -> bytes:
    """
    openpyxl membuang gambar yang ada di dalam *grouped shape* (grpSp) saat
    load+save -- logo header FORM_REIMBURSE hilang. Fungsi ini menyalin
    kembali part drawing + media + rels dari template ASLI ke hasil openpyxl,
    lalu menambal referensi <drawing> di sheet + [Content_Types].xml.

    Dipakai supaya logo & alamat perusahaan tetap muncul di file hasil unduh.
    """
    try:
        src = zipfile.ZipFile(src_path)
    except Exception:
        return out_bytes

    src_names = set(src.namelist())
    # Ambil SEMUA part di bawah xl/drawings/ (termasuk _rels/*.rels yang
    # menghubungkan <a:blip r:embed="..."> ke file gambar) + xl/media/.
    # Kalau _rels drawing tidak ikut tersalin, logo jadi gambar rusak
    # (relasi rId tidak ketemu) walau file image1.png ada.
    drawing_parts = sorted(n for n in src_names
                           if n.startswith("xl/drawings/"))
    media_parts = sorted(n for n in src_names if n.startswith("xl/media/"))
    if not drawing_parts and not media_parts:
        return out_bytes  # template memang tanpa gambar

    out = zipfile.ZipFile(io.BytesIO(out_bytes))
    out_names = set(out.namelist())

    # Kalau openpyxl sudah membawa drawing (template non-grouped, mis. audit),
    # tidak perlu intervensi.
    if any(n.startswith("xl/drawings/") for n in out_names):
        return out_bytes

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in out.infolist():
            data = out.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = _patch_content_types(data, media_parts, drawing_parts)
            elif item.filename == _SHEET_XML:
                data = _patch_sheet_drawing(data)
            dst.writestr(item, data)

        # Salin drawing + media + rels apa adanya dari template asli.
        for n in drawing_parts + media_parts:
            dst.writestr(n, src.read(n))

        # Rels sheet -> drawing (dan drawing -> media ikut tersalin di atas).
        sheet_rels_name = _SHEET_RELS
        if sheet_rels_name in src_names:
            dst.writestr(sheet_rels_name, src.read(sheet_rels_name))
        else:
            dst.writestr(sheet_rels_name, _make_sheet_rels(len(drawing_parts)))

    buf.seek(0)
    return buf.getvalue()


def _patch_sheet_drawing(sheet_xml: bytes) -> bytes:
    text = sheet_xml.decode("utf-8")

    # Pastikan namespace "r:" terdeklarasi di <worksheet ...> supaya
    # atribut r:id pada <drawing> tidak jadi "unbound prefix".
    if "xmlns:r=" not in text:
        text = re.sub(
            r"<worksheet\b",
            '<worksheet xmlns:r="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships"',
            text,
            count=1,
        )

    if "<drawing" in text:
        return text.encode("utf-8")

    tag = '<drawing r:id="rId1"/>'
    if "</worksheet>" in text:
        text = text.replace("</worksheet>", tag + "</worksheet>", 1)
    else:
        text = text + tag
    return text.encode("utf-8")


def _patch_content_types(ct_xml: bytes, media_parts, drawing_parts) -> bytes:
    text = ct_xml.decode("utf-8")
    additions = []
    if ".png" in " ".join(media_parts) and 'Extension="png"' not in text:
        additions.append('<Default Extension="png" '
                         'ContentType="image/png"/>')
    for n in drawing_parts:
        if not n.endswith(".xml"):
            continue  # hanya part drawing XML yang butuh Override
        override = ('<Override PartName="/%s" ContentType="application/'
                    'vnd.openxmlformats-officedocument.drawing+xml"/>' % n)
        if ('PartName="/%s"' % n) not in text:
            additions.append(override)
    if additions:
        text = text.replace("</Types>", "".join(additions) + "</Types>", 1)
    return text.encode("utf-8")


def _make_sheet_rels(n_drawings: int) -> bytes:
    rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<Relationships xmlns="%s">' % _REL_NS]
    for i in range(n_drawings):
        rels.append('<Relationship Id="rId%d" Type="%s" '
                    'Target="../drawings/drawing%d.xml"/>'
                    % (i + 1, _DRAWING_NS, i + 1))
    rels.append("</Relationships>")
    return "".join(rels).encode("utf-8")


def _is_na(v):
    try:
        import pandas as pd

        return bool(pd.isna(v))
    except Exception:
        return False


def _copy_cell_style(src_cell, dst_cell) -> None:
    dst_cell.number_format = src_cell.number_format
    if src_cell.has_style:
        dst_cell.font = src_cell.font.copy()
        dst_cell.border = src_cell.border.copy()
        dst_cell.fill = src_cell.fill.copy()
        dst_cell.alignment = src_cell.alignment.copy()


def _month_period_bounds(valid_dates: list) -> tuple:
    """Hitung awal & akhir bulan dari bulan dominan pada daftar tanggal."""
    if not valid_dates:
        today = date.today()
        last_day = calendar.monthrange(today.year, today.month)[1]
        return date(today.year, today.month, 1), date(today.year, today.month, last_day)

    counts = Counter((d.year, d.month) for d in valid_dates)
    # Pilih (tahun, bulan) terbanyak; jika seri, pilih bulan paling baru.
    year, month = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def fill_excel_template(
    df,
    template_path: str,
    header_info: dict,
    include_pertalite_col: bool = True,
    pertalite_price: float = DEFAULT_PERTALITE_PRICE,
) -> bytes:
    wb = openpyxl.load_workbook(template_path)
    ws = wb[SHEET_NAME]

    header_info = header_info or {}
    if header_info.get("name"):
        ws["C6"] = header_info["name"]
    if header_info.get("department"):
        ws["C7"] = header_info["department"]
    if header_info.get("purpose"):
        ws["C8"] = header_info["purpose"]
    if header_info.get("bank_acc"):
        ws["C9"] = header_info["bank_acc"]

    # Periode E6 = awal bulan, E7 = akhir bulan (dari bulan dominan data).
    valid_dates = []
    if not df.empty and "date" in df.columns:
        for raw_d in df["date"]:
            d = _as_date(raw_d)
            if d:
                valid_dates.append(d)
    period_start, period_end = _month_period_bounds(valid_dates)
    for cell, val in (("E6", period_start), ("E7", period_end)):
        ws[cell].number_format = "d mmm yyyy"
        ws[cell] = val

    n = len(df)
    available_rows = DATA_END_ROW_DEFAULT - DATA_START_ROW + 1

    if n > available_rows:
        extra = n - available_rows
        ws.insert_rows(DATA_END_ROW_DEFAULT + 1, amount=extra)
        for i in range(extra):
            src_row = DATA_END_ROW_DEFAULT
            dst_row = DATA_END_ROW_DEFAULT + 1 + i
            for col in range(2, 6):
                _copy_cell_style(
                    ws.cell(row=src_row, column=col),
                    ws.cell(row=dst_row, column=col),
                )
        total_row = TOTAL_ROW_DEFAULT + extra
        data_end_row = DATA_END_ROW_DEFAULT + extra
    else:
        total_row = TOTAL_ROW_DEFAULT
        data_end_row = DATA_END_ROW_DEFAULT

    for i, (_, row) in enumerate(df.iterrows()):
        r = DATA_START_ROW + i
        d = _as_date(row.get("date"))
        cat = row.get("category")
        desc = row.get("description")
        nom = row.get("nominal")

        ws.cell(row=r, column=2, value=d)
        if d:
            ws.cell(row=r, column=2).number_format = "d mmm yyyy"
        ws.cell(row=r, column=3, value=cat)
        ws.cell(row=r, column=4, value=desc)
        e_cell = ws.cell(row=r, column=5, value=nom)
        e_cell.number_format = "#,##0"

        if include_pertalite_col:
            pertalite_val = compute_pertalite_amount(
                cat, desc, nom, pertalite_price=pertalite_price
            )
            f_cell = ws.cell(row=r, column=6, value=pertalite_val)
            _copy_cell_style(e_cell, f_cell)
            f_cell.number_format = "#,##0"

    e_total = ws.cell(row=total_row, column=5, value=f"=SUM(E{DATA_START_ROW}:E{data_end_row})")

    if include_pertalite_col:
        f_total = ws.cell(row=total_row, column=6, value=f"=SUM(F{DATA_START_ROW}:F{data_end_row})")
        _copy_cell_style(e_total, f_total)
        f_total.number_format = "#,##0"

        f_label = ws.cell(row=total_row + 1, column=6, value="harga pertalite")
        if e_total.has_style:
            f_label.font = e_total.font.copy()
        ws.column_dimensions["F"].width = 20

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    out = buf.getvalue()

    # openpyxl membuang gambar grouped-shape (logo header) saat save.
    # Kembalikan dari template asli supaya logo & alamat tetap tampil.
    out = _reinsert_media(out, template_path)

    return out
