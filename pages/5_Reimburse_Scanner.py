"""
Halaman Reimburse Scanner — Scan & Ekstraksi Reimburse Struk.

Modul core (prefixed `reim_` supaya tidak bentrok dengan core audit):
  - reim_llm_core.py    : koneksi provider + ping sungguhan + call vision (retry/timeout)
  - reim_extract_core.py: prompt + aturan ekstraksi + dedup Flazz + skip top up
  - reim_excel_core.py  : isi template Excel FORM_REIMBURSE
  - reim_pdf_core.py    : gabung gambar asli -> PDF tanpa kompresi
  - reim_gps_core.py    : baca lokasi GPS dari EXIF foto (dipertahankan)
"""

from collections import Counter
import hashlib
import os
from datetime import date

import pandas as pd
import streamlit as st

from style import inject_css, inject_sidebar_brand, inject_footer
import reim_excel_core

TEMPLATE_PATH = getattr(
    reim_excel_core,
    "TEMPLATE_PATH",
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "FORM_REIMBURSE_template.xlsx",
    ),
)
fill_excel_template = getattr(reim_excel_core, "fill_excel_template", None)
from reim_extract_core import (
    DEFAULT_PERTALITE_PRICE,
    EXTRACTION_PROMPT,
    FLAZZ_PROMPT,
    _as_date,
    build_rows,
    compute_pertalite_amount,
    merge_receipts_and_flazz,
    parse_nominal,
    receipt_sort_key,
)
from reim_gps_core import gps_location_name, gps_short_address, read_gps
from reim_llm_core import PROVIDERS, fetch_all_models, fetch_vision_models, ping_model
from reim_llm_core import call_vision
from reim_pdf_core import merge_images_to_pdf

st.set_page_config(page_title="Reimburse Scanner", page_icon="🧾", layout="wide")
inject_css()
inject_sidebar_brand()

st.markdown(
    """
    <div class="page-head">
        <div class="page-head-icon">🧾</div>
        <h2>Reimburse Scanner</h2>
        <p>Upload foto struk (bensin, parkir, Teazzi) dan screenshot Flazz/e-money atau tabel Copilot.
        Sistem mengekstrak data, menggabungkan lokasi terbaik, mengurutkan kronologis, mengisi template Excel,
        dan menggabungkan bukti asli ke satu PDF tanpa kompresi.</p>
    </div>
    """,
    unsafe_allow_html=True,
)

if not PROVIDERS:
    st.error(
        "Belum ada API key yang dikonfigurasi. Buat file `.streamlit/secrets.toml` "
        "(lihat `.streamlit/secrets.toml.example`) atau set environment variable "
        "KAGIRO_API_KEY / BANDEL_API_KEY / ROUTER9_API_KEY, lalu jalankan ulang aplikasi."
    )
    st.stop()


# ─────────────────────────────────────────────────────────────────────────
# Sidebar: data pemohon & opsi Kolom Pertalite
# ─────────────────────────────────────────────────────────────────────────
with st.sidebar:
    st.subheader("Data Pemohon")

    def _default(key: str, fallback: str = "") -> str:
        try:
            if key in st.secrets:
                return str(st.secrets[key])
        except Exception:
            pass
        return os.environ.get(key, fallback)

    name = st.text_input("Name", value=_default("DEFAULT_NAME"))
    department = st.text_input("Department", value=_default("DEFAULT_DEPARTMENT"))
    purpose = st.text_input("Purpose", value=_default("DEFAULT_PURPOSE", "Reimburse"))
    bank_acc = st.text_input("Bank Acc.", value=_default("DEFAULT_BANK_ACC"))
    st.caption("Periode (kolom E6 & E7) diisi otomatis: awal & akhir bulan dari bulan dominan data.")

    st.divider()
    st.subheader("Konversi Harga Pertalite")
    include_pertalite_col = st.checkbox(
        "Sertakan Kolom F (harga pertalite)",
        value=True,
        help="Mengonversi bensin non-Pertalite (Pertamax / Pertamax Turbo) ke harga Pertalite/liter di Kolom F Excel.",
    )
    pertalite_price = st.number_input(
        "Harga Pertalite / Liter (Rp)",
        min_value=1000,
        max_value=100000,
        value=int(DEFAULT_PERTALITE_PRICE),
        step=500,
        disabled=not include_pertalite_col,
    )


# ─────────────────────────────────────────────────────────────────────────
# Session state
# ─────────────────────────────────────────────────────────────────────────
DEFAULTS = {
    "extracted_items": [],
    "ordered_pdf_images": [],
    "failed_scans": [],
    "flazz_rows": [],
    "flazz_kept": [],
    "flazz_skipped": 0,
    "reim_merge_stats": {},
    "reim_editor_version": 0,
    "reim_excel_bytes": None,
    "reim_excel_err": None,
    "reim_excel_sig": None,
    "reim_excel_ready": False,
    "reim_pdf_bytes": None,
    "reim_pdf_err": None,
    "reim_pdf_sig": None,
    "reim_pdf_ready": False,
}
for k, v in DEFAULTS.items():
    if k not in st.session_state:
        st.session_state[k] = v


# ─────────────────────────────────────────────────────────────────────────
# Provider & model
# ─────────────────────────────────────────────────────────────────────────
st.subheader("Pemilihan Provider OCR")

provider_name = st.selectbox("Pilih Provider OCR", list(PROVIDERS.keys()))

# Mode daftar model:
#   - "Vision saja"  : hasil scan /models difilter buang model non-vision
#                       (embedding/tts/rerank/dsb) — default.
#   - "Semua model"  : seluruh model asli dari server, tanpa filter apa pun.
#                       Dipakai kalau model vision yang dicari tidak terdeteksi
#                       otomatis (mis. id tidak lazim).
mode_col, ref_col = st.columns([3, 1])
with mode_col:
    model_mode = st.radio(
        "Tampilkan model",
        ["Vision saja (rekomendasi OCR)", "Semua model dari server"],
        horizontal=True,
    )
with ref_col:
    refresh_clicked = st.button("🔄 Refresh daftar model", use_container_width=True)

_show_all = model_mode.startswith("Semua")
# Daftar model di-cache per provider per mode supaya rerun Streamlit (mis. ganti
# widget) tidak memanggil ulang endpoint /models berulang-ulang.
_models_cache_key = f"reim_models_{provider_name}_{'all' if _show_all else 'vision'}"
if refresh_clicked or _models_cache_key not in st.session_state:
    try:
        if _show_all:
            st.session_state[_models_cache_key] = fetch_all_models(provider_name)
        else:
            st.session_state[_models_cache_key] = fetch_vision_models(provider_name)
    except Exception as e:
        st.session_state[_models_cache_key] = []
        st.warning(f"Gagal mengambil daftar model: {e}")

available_models = st.session_state[_models_cache_key]

selected_model = st.selectbox(
    "Pilih Model Vision",
    available_models if available_models else ["Model tidak tersedia"],
)

if available_models:
    _shown = len(available_models)
    st.caption(
        f"✅ Terdeteksi **{_shown} model** dari server `{PROVIDERS[provider_name]['base_url']}`."
        + ("" if _show_all else " (disaring: model non-vision seperti embedding/tts dibuang)")
    )
else:
    st.warning(
        "Tidak ada model yang terdeteksi dari server ini. Cek API Key/Base URL, "
        "atau coba mode **Semua model dari server** lalu tekan **Refresh**."
    )

st.caption(
    "Daftar diambil langsung dari endpoint `/models` provider. Tidak ada ping otomatis — "
    "kalau ingin menguji model terpilih, pakai tombol Cek API Hidup di bawah."
)

# Info konsumsi token — bisa dibuka/tutup (nilai default tetutup agar tidak
# memakan ruang layar). Sumber: log pemakaian provider Kagiro per 1 gambar.
with st.expander("💡 Konsumsi token per gambar (hemat vs boros) — klik untuk buka"):
    st.caption(
        "Rata-rata token terpakai per 1 gambar, diurutkan dari paling hemat. "
        "Pilih model di atas berdasarkan tabel ini kalau ingin menekan biaya."
    )
    st.markdown(
        """
| Peringkat | Model | Rata-rata token / gambar | Catatan |
|:--:|---|--:|---|
| 🥇 1 | **Kimi k2.7 Code** | ~6.433 | Paling hemat (70.763 token / 11 gambar) |
| 🥈 2 | **DS Vision** | 7.938 | Paling hemat kedua |
| 🥉 3 | **Kimi k2.6** | 8.643 | Hemat |
| 4 | **Kimi k3** | 20.628 | Sedang |
| 5 | **Gemini 3.7f** | 21.383 | Sedang |
| 6 | **Gemini 3.6f** | 37.020 | Paling boros |
"""
    )
    st.caption(
        "Kesimpulan: **Kimi k2.7 Code** paling hemat untuk OCR, disusul **DS Vision**. "
        "Hindari model Gemini lama (3.6f) untuk banyak gambar."
    )

if provider_name and selected_model != "Model tidak tersedia":
    with st.expander("🩺 Cek API hidup (ping sungguhan ke model terpilih)"):
        st.caption(
            "Ping hanya dijalankan saat tombol ini ditekan — tidak otomatis, "
            "tidak memakan token kecuali kamu eksekusi."
        )
        if st.button("🔄 Test ping model sekarang"):
            with st.spinner(f"Mengirim pesan 'hi' ke {provider_name} / {selected_model}..."):
                ok, pesan, _ms = ping_model(provider_name, selected_model)
            if ok:
                st.success(pesan)
            else:
                st.error(pesan)


# ─────────────────────────────────────────────────────────────────────────
# Uploader
# ─────────────────────────────────────────────────────────────────────────
st.subheader("Unggah Bukti")

# Tombol reset supaya uploader dikosongkan penuh (ganti key -> widget dibuat ulang).
if "reim_uploader_key" not in st.session_state:
    st.session_state.reim_uploader_key = 0

if st.button("Hapus Semua Bukti (Reset)"):
    st.session_state.reim_uploader_key += 1
    st.rerun()

col_receipt, col_flazz = st.columns(2)

with col_receipt:
    uploaded_files = st.file_uploader(
        "Unggah foto struk (Bensin, Parkir, Teazzi) untuk satu bulan",
        type=["png", "jpg", "jpeg"],
        accept_multiple_files=True,
        key=f"receipt_uploader_{st.session_state.reim_uploader_key}",
    )
    # Indikator hijau begitu file dipilih — sama seperti QC Image Inserter.
    if uploaded_files:
        st.success(f"{len(uploaded_files)} struk terupload")
    else:
        st.caption("Belum ada struk yang dipilih")

with col_flazz:
    flazz_files = st.file_uploader(
        "Unggah screenshot Flazz / e-money / tabel Copilot (opsional)",
        type=["png", "jpg", "jpeg"],
        accept_multiple_files=True,
        key=f"flazz_uploader_{st.session_state.reim_uploader_key}",
    )
    if flazz_files:
        st.success(f"{len(flazz_files)} screenshot Flazz/Copilot terupload")
    else:
        st.caption("Belum ada screenshot Flazz/Copilot yang dipilih")

_total_uploaded = len(uploaded_files or []) + len(flazz_files or [])
if _total_uploaded:
    st.success(f"Total {_total_uploaded} file terupload dan siap diproses")

st.info(
    """
**Aturan ekstraksi & format output:**
1. **Sorting kronologis:** hasil Excel diurutkan dari tanggal & jam transaksi paling awal ke akhir (bukan urutan upload).
2. **Bensin:** semua jenis BBM → description berisi jenis BBM + jumlah liter (underscore dirapikan, mis. `PERTAMAX TURBO`). Kolom F otomatis menghitung konversi harga Pertalite/liter untuk BBM non-Pertalite.
3. **Drink (Teazzi):** description berisi jenis minuman & nama outlet, nominal total akhir.
4. **Parkir & Dedup Lintas 3 Sumber (Struk ↔ SS Copilot ↔ myBCA Flazz):**
   - Kolom `LOKASI` di tabel Copilot otomatis menjadi `Description`.
   - Transaksi sama antar sumber digabung jadi 1 baris dengan prioritas lokasi: **OCR Struk → SS Copilot → EXIF GPS → `-`**.
   - Struk parkir yang angka `TOTAL`-nya kosong/tidak tercetak otomatis dicocokkan nominalnya dengan Flazz/Copilot berdasarkan tanggal & jam berdekatan.
   - `Top Up` / `Isi ulang` / `+Rp` & baris ringkasan (`Total isi ulang`, `Total pengeluaran`) selalu di-skip.
5. **Preview Editable:** kamu bisa langsung edit nama lokasi/kategori/nominal, tambah, atau hapus baris sebelum klik **Proses Excel**.
6. **Periode E6/E7:** otomatis diisi **awal & akhir bulan** (mis. `1 Oct 2026` – `31 Oct 2026`).
7. **PDF gabungan:** seluruh foto struk **dan** screenshot Flazz/Copilot digabung ke satu PDF **tanpa kompresi/downsizing**.
    """
)


# ─────────────────────────────────────────────────────────────────────────
# Proses
# ─────────────────────────────────────────────────────────────────────────
if st.button("🚀 Mulai Proses OCR, Sorting, Generate Excel & PDF", type="primary"):
    if not uploaded_files and not flazz_files:
        st.warning("Silakan unggah minimal satu foto struk atau screenshot Flazz/Copilot.")
    elif not available_models or selected_model == "Model tidak tersedia":
        st.error("Provider tidak aktif atau model tidak ditemukan. Gagal memproses.")
    else:
        extracted_items = []
        failures = []

        # PDF: setiap foto struk disimpan sebagai (urutan tanggal, bytes) supaya
        # halaman PDF bisa diurutkan kronologis. Foto yang gagal OCR masuk daftar
        # terpisah (tanpa tanggal) -> ditaruh di akhir PDF.
        receipt_pdf_pairs = []   # (sort_key, filename, img_bytes)
        failed_pdf_images = []   # (filename, img_bytes)

        total_files = len(uploaded_files or [])
        if total_files:
            ok_count = 0
            progress_bar = st.progress(0, text=f"0 dari {total_files} struk diproses...")
            with st.spinner("Memproses foto struk dengan AI Vision..."):
                for i, file in enumerate(uploaded_files):
                    img_bytes = file.getvalue()
                    try:
                        parsed = call_vision(provider_name, selected_model, img_bytes, EXTRACTION_PROMPT)
                        if isinstance(parsed, dict) and (parsed.get("type") or "").strip().lower() == "parkir":
                            loc = (parsed.get("location_name") or "").strip()
                            if not loc or loc == "-":
                                # Simpan EXIF sebagai fallback (prioritas: OCR Struk > SS Copilot > EXIF GPS).
                                gps_name = gps_location_name(img_bytes)
                                if gps_name:
                                    parsed["_exif_location"] = gps_name
                        extracted_items.append(parsed)
                        sort_key = receipt_sort_key(parsed)
                        receipt_pdf_pairs.append((sort_key, file.name, img_bytes))
                        ok_count += 1
                    except Exception as e:
                        failures.append((file.name, str(e)))
                        failed_pdf_images.append((file.name, img_bytes))
                    done = i + 1
                    progress_bar.progress(
                        done / total_files,
                        text=f"{done} dari {total_files} struk diproses...",
                    )
            st.success(f"{total_files} struk terupload, {ok_count} berhasil di-OCR")

        # Screenshot Flazz / Copilot — simpan per file agar dedup antar-screenshot akurat
        # (2 screenshot tumpang tindih atau Flazz + Copilot menangkap riwayat yang sama).
        # Screenshot e-money SELALU ditaruh di akhir PDF (bukan bukti struk fisik).
        flazz_items_by_file = []
        flazz_pdf_images = []
        if flazz_files:
            total_flazz = len(flazz_files)
            flazz_bar = st.progress(0, text=f"0 dari {total_flazz} screenshot Flazz/Copilot diproses...")
            with st.spinner("Memproses screenshot Flazz/e-money/Copilot..."):
                for i, file in enumerate(flazz_files):
                    img_bytes = file.getvalue()
                    flazz_pdf_images.append((file.name, img_bytes))
                    try:
                        parsed = call_vision(provider_name, selected_model, img_bytes, FLAZZ_PROMPT)
                        if isinstance(parsed, dict):
                            parsed = [parsed]
                        flazz_items_by_file.append(parsed if isinstance(parsed, list) else [])
                    except Exception as e:
                        failures.append((file.name, str(e)))
                        flazz_items_by_file.append([])
                    done = i + 1
                    flazz_bar.progress(
                        done / total_flazz,
                        text=f"{done} dari {total_flazz} screenshot Flazz/Copilot diproses...",
                    )
            st.success(f"{total_flazz} screenshot Flazz/Copilot terupload")

        if failures:
            st.warning(
                f"⚠️ {len(failures)} file gagal di-scan dan tetap dimasukkan ke akhir PDF "
                f"(baris Excel untuk file ini tidak ada):"
            )
            with st.expander(f"Lihat {len(failures)} file yang gagal di-scan"):
                for fname, err in failures:
                    st.write(f"- **{fname}**: {err}")

        # Gabung & dedup cerdas lintas 3 sumber (Struk <-> SS Copilot <-> myBCA Flazz)
        # + skip Top Up / Isi ulang / baris summary + isi nominal struk kosong.
        final_items, flazz_kept, flazz_skipped, matched, merge_stats = merge_receipts_and_flazz(
            extracted_items, flazz_items_by_file
        )

        # Urutan halaman PDF:
        #   1) struk fisik, kronologis sesuai tanggal & jam pada struk
        #   2) screenshot Flazz/Copilot (selalu di akhir)
        #   3) foto yang gagal OCR (tanpa tanggal, paling akhir)
        receipt_pdf_pairs.sort(key=lambda p: p[0])
        ordered_images = [b for _, _, b in receipt_pdf_pairs]
        ordered_images += [b for _, b in flazz_pdf_images]
        ordered_images += [b for _, b in failed_pdf_images]

        st.session_state.extracted_items = final_items
        st.session_state.ordered_pdf_images = ordered_images
        st.session_state.failed_scans = [fname for fname, _ in failures]
        st.session_state.flazz_kept = flazz_kept
        st.session_state.flazz_skipped = flazz_skipped
        st.session_state.reim_merge_stats = merge_stats
        st.session_state.reim_editor_version += 1
        # Data baru -> hasil Excel/PDF lama tidak valid, wajib proses ulang.
        st.session_state.reim_excel_ready = False
        st.session_state.reim_excel_sig = None
        st.session_state.reim_excel_bytes = None
        st.session_state.reim_pdf_ready = False
        st.session_state.reim_pdf_sig = None
        st.session_state.reim_pdf_bytes = None

        msg = f"Ekstraksi selesai: {len(extracted_items)} struk fisik, {len(flazz_kept)} transaksi Flazz/Copilot ditambahkan"
        if flazz_skipped:
            msg += f", {flazz_skipped} duplikat digabung/di-skip"
        if merge_stats.get("enriched_nominal"):
            msg += f", {merge_stats['enriched_nominal']} struk tanpa total diisi dari Flazz/Copilot"
        if merge_stats.get("enriched_location_copilot"):
            msg += f", {merge_stats['enriched_location_copilot']} lokasi dilengkapi dari Copilot"
        st.success(msg + ".")


# ─────────────────────────────────────────────────────────────────────────
# Hasil (Editable Preview) & download
# ─────────────────────────────────────────────────────────────────────────
if st.session_state.extracted_items:
    base_df = build_rows(st.session_state.extracted_items)
    editor_source = base_df[["date", "category", "description", "nominal"]].copy()

    st.subheader("Preview & Edit Data Sebelum Proses Excel")
    st.caption(
        "Kamu bisa langsung mengedit **Tanggal**, **Kategori**, **Description** (mis. koreksi nama lokasi), "
        "**Amount**, menambah baris baru, atau menghapus baris yang tidak direimburse sebelum menekan **Proses Excel**."
    )

    edited_df = st.data_editor(
        editor_source,
        key=f"reim_table_editor_{st.session_state.reim_editor_version}",
        num_rows="dynamic",
        use_container_width=True,
        column_config={
            "date": st.column_config.DateColumn("Tanggal", format="DD MMM YYYY"),
            "category": st.column_config.SelectboxColumn(
                "Kategori",
                options=["bensin", "parkir", "drink", "-"],
                required=True,
            ),
            "description": st.column_config.TextColumn("Description", width="large"),
            "nominal": st.column_config.NumberColumn(
                "Amount (Kolom E)",
                min_value=0,
                step=500,
                format="Rp %d",
            ),
        },
    )

    # Normalisasi hasil editan user -> final_df siap masuk Excel.
    cleaned_rows = []
    for idx_pos, (_, row) in enumerate(edited_df.iterrows()):
        d_val = _as_date(row.get("date"))
        cat_raw = row.get("category")
        cat_val = str(cat_raw).strip().lower() if cat_raw is not None and not pd.isna(cat_raw) else "-"
        if not cat_val:
            cat_val = "-"
        desc_raw = row.get("description")
        desc_val = str(desc_raw).strip() if desc_raw is not None and not pd.isna(desc_raw) else "-"
        if not desc_val:
            desc_val = "-"
        nom_val = parse_nominal(row.get("nominal"))
        # Abaikan baris kosong hasil klik "+ Add row" yang belum diisi.
        if d_val is None and desc_val == "-" and nom_val == 0.0:
            continue
        cleaned_rows.append(
            {
                "date": d_val,
                "category": cat_val,
                "description": desc_val,
                "nominal": nom_val,
                "_orig_idx": idx_pos,
            }
        )

    # Stable sort kronologis berdasarkan tanggal (baris bertanggal sama jaga urutan asli).
    cleaned_rows.sort(key=lambda r: (r["date"] or date.max, r["_orig_idx"]))
    for r in cleaned_rows:
        r.pop("_orig_idx", None)

    final_df = pd.DataFrame(
        cleaned_rows,
        columns=["date", "category", "description", "nominal"],
    )

    total_actual = float(final_df["nominal"].sum()) if not final_df.empty else 0.0
    pertalite_vals = [
        compute_pertalite_amount(
            r["category"],
            r["description"],
            r["nominal"],
            pertalite_price=pertalite_price,
        )
        for r in cleaned_rows
    ]
    total_pertalite = float(sum(pertalite_vals))

    def _fmt_rp(val: float) -> str:
        return f"Rp {val:,.0f}".replace(",", ".")

    if include_pertalite_col:
        mcol1, mcol2, mcol3 = st.columns(3)
        mcol1.metric("Jumlah Baris", f"{len(final_df)}")
        mcol2.metric("Total Aktual (Kolom E)", _fmt_rp(total_actual))
        selisih = total_pertalite - total_actual
        mcol3.metric(
            f"Total Harga Pertalite (Kolom F @ {_fmt_rp(pertalite_price)}/L)",
            _fmt_rp(total_pertalite),
            delta=_fmt_rp(selisih) if abs(selisih) >= 1 else None,
            delta_color="off",
        )
        converted_rows = [
            {
                "Tanggal": r["date"].strftime("%d %b %Y") if r["date"] else "-",
                "Description": r["description"],
                "Aktual (Kolom E)": _fmt_rp(r["nominal"]),
                "Harga Pertalite (Kolom F)": _fmt_rp(pv),
            }
            for r, pv in zip(cleaned_rows, pertalite_vals)
            if abs(pv - r["nominal"]) >= 1
        ]
        if converted_rows:
            with st.expander(f"⛽ Rincian konversi BBM non-Pertalite ({len(converted_rows)} baris)"):
                st.dataframe(pd.DataFrame(converted_rows), use_container_width=True, hide_index=True)
    else:
        mcol1, mcol2 = st.columns(2)
        mcol1.metric("Jumlah Baris", f"{len(final_df)}")
        mcol2.metric("Total Aktual (Kolom E)", _fmt_rp(total_actual))

    # GPS dari foto struk → tampilkan nama jalan & kota (bukan koordinat mentah)
    gps_list = []
    for f in uploaded_files or []:
        g = read_gps(f.getvalue())
        if not g:
            continue
        try:
            addr = gps_short_address(f.getvalue())
        except Exception:
            addr = ""
        gps_list.append((f.name, addr))
    if gps_list:
        with st.expander("📍 Lokasi GPS dari EXIF foto"):
            for fname, addr in gps_list:
                if addr:
                    st.write(f"- **{fname}**: {addr}")
                else:
                    st.write(f"- **{fname}**: _(nama jalan/kota tidak terbaca)_")

    # ── Proses Excel & PDF secara manual → baru muncul tombol download ───────
    # Tombol "Proses" menghasilkan file sekali; hasilnya disimpan di
    # session_state. Tombol "Download" baru muncul SETELAH proses selesai,
    # sehingga klik download tidak pernah "ketelan" dan byte-nya stabil
    # (tidak dibuat ulang di tengah rerun).
    _rows_digest = hashlib.md5(
        repr(
            [
                (str(r["date"]), r["category"], r["description"], round(r["nominal"], 2))
                for r in cleaned_rows
            ]
        ).encode("utf-8")
    ).hexdigest()
    _excel_sig = (
        _rows_digest,
        bool(include_pertalite_col),
        float(pertalite_price),
        name,
        department,
        purpose,
        bank_acc,
    )
    _pdf_sig = (len(st.session_state.get("ordered_pdf_images") or []),)

    st.divider()
    st.markdown("#### Proses & unduh hasil")
    st.caption(
        "Klik **Proses Excel** / **Proses PDF** dulu. Kalau proses selesai, "
        "tombol **Download** akan muncul."
    )

    _BULAN_ID = [
        "Januari", "Februari", "Maret", "April", "Mei", "Juni",
        "Juli", "Agustus", "September", "Oktober", "November", "Desember",
    ]
    # Nama file unduhan memakai bulan & tahun dominan dari data (fallback: hari ini),
    # contoh: "Reimburse Oktober 2026.xlsx" / "Invoice Oktober 2026.pdf".
    _valid_dates = [r["date"] for r in cleaned_rows if r["date"] is not None]
    if _valid_dates:
        _ym_counts = Counter((d.year, d.month) for d in _valid_dates)
        _dom_year, _dom_month = max(_ym_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
        _period_label = f"{_BULAN_ID[_dom_month - 1]} {_dom_year}"
    else:
        _period_label = f"{_BULAN_ID[date.today().month - 1]} {date.today().year}"
    pcol1, pcol2 = st.columns(2)

    # ── Excel ────────────────────────────────────────────────────────────────
    with pcol1:
        if st.button(
            "📊 Proses Excel",
            key="reim_proc_excel",
            use_container_width=True,
            type="primary",
        ):
            with st.spinner("Membuat file Excel…"):
                try:
                    if fill_excel_template is None:
                        raise RuntimeError(
                            "Fungsi `fill_excel_template` tidak ditemukan di `reim_excel_core.py`. "
                            "Pastikan file `reim_excel_core.py` di repositori GitHub tidak tertimpa file lain."
                        )
                    st.session_state.reim_excel_bytes = fill_excel_template(
                        final_df,
                        TEMPLATE_PATH,
                        {
                            "name": name,
                            "department": department,
                            "purpose": purpose,
                            "bank_acc": bank_acc,
                        },
                        include_pertalite_col=include_pertalite_col,
                        pertalite_price=pertalite_price,
                    )
                    st.session_state.reim_excel_err = None
                    st.session_state.reim_excel_sig = _excel_sig
                    st.session_state.reim_excel_ready = True
                except Exception as e:  # pragma: no cover - tergantung template
                    st.session_state.reim_excel_bytes = None
                    st.session_state.reim_excel_err = str(e)
                    st.session_state.reim_excel_ready = False

        _excel_stale = st.session_state.get("reim_excel_sig") != _excel_sig
        if _excel_stale:
            st.session_state.reim_excel_ready = False

        if st.session_state.get("reim_excel_err"):
            st.error(f"Gagal membuat Excel: {st.session_state.reim_excel_err}")
        elif st.session_state.get("reim_excel_ready") and not _excel_stale:
            st.success("Excel siap.")
            st.download_button(
                "📥 Download Excel Reimburse",
                data=st.session_state.reim_excel_bytes,
                file_name=f"Reimburse {_period_label}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="reim_dl_excel",
                on_click="ignore",
                use_container_width=True,
            )
        else:
            st.caption("Belum diproses.")

    # ── PDF ──────────────────────────────────────────────────────────────────
    with pcol2:
        _ordered_images = st.session_state.get("ordered_pdf_images") or []
        _has_images = bool(_ordered_images)

        if st.button(
            "🧾 Proses PDF",
            key="reim_proc_pdf",
            use_container_width=True,
            type="primary",
            disabled=not _has_images,
            help=None if _has_images else "Tidak ada gambar bukti untuk PDF.",
        ):
            with st.spinner("Menggabungkan PDF (tanpa kompresi)…"):
                try:
                    st.session_state.reim_pdf_bytes = merge_images_to_pdf(
                        _ordered_images
                    )
                    st.session_state.reim_pdf_err = None
                    st.session_state.reim_pdf_sig = _pdf_sig
                    st.session_state.reim_pdf_ready = True
                except Exception as e:  # pragma: no cover
                    st.session_state.reim_pdf_bytes = None
                    st.session_state.reim_pdf_err = str(e)
                    st.session_state.reim_pdf_ready = False

        _pdf_stale = st.session_state.get("reim_pdf_sig") != _pdf_sig
        if _pdf_stale:
            st.session_state.reim_pdf_ready = False

        if st.session_state.get("reim_pdf_err"):
            st.error(f"Gagal membuat PDF: {st.session_state.reim_pdf_err}")
            st.caption("Excel tetap bisa diproses & diunduh di kiri.")
        elif st.session_state.get("reim_pdf_ready") and not _pdf_stale:
            st.success("PDF siap.")
            st.download_button(
                "📥 Download PDF Bukti Gabungan (tanpa kompresi)",
                data=st.session_state.reim_pdf_bytes,
                file_name=f"Invoice {_period_label}.pdf",
                mime="application/pdf",
                key="reim_dl_pdf",
                on_click="ignore",
                use_container_width=True,
                help="Urutan halaman: struk kronologis → screenshot Flazz → foto gagal scan.",
            )
        elif not _has_images:
            st.caption("Tidak ada gambar bukti untuk PDF.")
        else:
            st.caption("Belum diproses.")

    failed_scans = st.session_state.get("failed_scans") or []
    if failed_scans:
        st.warning(
            f"⚠️ {len(failed_scans)} foto gagal di-scan (tidak ada baris Excel-nya). "
            f"Foto ini tetap ditaruh di **akhir PDF**: " + ", ".join(failed_scans)
        )

inject_footer()
