"""
extract_core.py — Aturan ekstraksi data struk & Flazz (bebas dari UI).

Berisi prompt + logika murni (testable tanpa Streamlit):
  - klasifikasi kategori (bensin / drink / parkir),
  - penyusunan description per kategori,
  - ekstraksi screenshot Flazz (JSON array),
  - dedup Flazz vs struk parkir berdasar (tanggal, nominal),
  - skip "Top Up".
"""

import re

from dateutil import parser as dateparser

# ─────────────────────────────────────────────────────────────────────────
# Prompt
# ─────────────────────────────────────────────────────────────────────────

DEFAULT_PERTALITE_PRICE = 10000

EXTRACTION_PROMPT = """Kamu adalah sistem OCR untuk struk belanja Indonesia.
Analisis gambar struk ini dan kembalikan HANYA JSON murni (tanpa markdown, tanpa teks tambahan) dengan struktur persis berikut:

{
  "date": "YYYY-MM-DD",
  "time": "HH:MM",
  "type": "bensin" | "parkir" | "drink",
  "nominal": <angka total akhir struk, tanpa titik/koma/Rp; isi 0 jika angka total kosong/tidak tercetak>,
  "fuel_type": "<nama jenis BBM apa adanya di struk tanpa garis bawah, contoh: Pertalite / Pertamax / Pertamax Turbo, atau null jika bukan bensin>",
  "liters": <jumlah liter sebagai angka, atau null jika tidak ada / bukan bensin>,
  "drink_name": "<jenis/menu minuman yang dibeli, atau null jika bukan drink>",
  "outlet_name": "<nama toko/outlet, contoh Teazzi, atau null jika bukan drink>",
  "location_name": "<nama tempat/lokasi parkir, atau null jika bukan parkir. Jika parkir tapi nama tempat tidak tertera, isi dengan '-'>"
}

Aturan klasifikasi "type":
- Struk pom bensin / SPBU -> "bensin"
- Struk parkir -> "parkir"
- Struk Teazzi atau minuman lain -> "drink"

Ambil "nominal" sebagai TOTAL AKHIR yang benar-benar dibayar pada struk. Jika baris TOTAL kosong/tidak tercetak di struk, isi 0 (jangan mengarang nominal).
Tanggal WAJIB diambil dari tanggal transaksi yang tertera di struk, bukan diasumsikan.
"time" WAJIB diisi jam transaksi (format 24 jam "HH:MM" atau "HH:MM:SS") jika struk mencantumkan jam.
Jika struk TIDAK mencantumkan jam sama sekali, isi "time" dengan null. Jangan mengarang jam.
Kembalikan JSON murni saja, tidak ada teks lain sebelum atau sesudahnya."""

FLAZZ_PROMPT = """Kamu adalah sistem OCR untuk screenshot riwayat transaksi e-money (myBCA Flazz maupun tabel mutasi Copilot/e-money).
Gambar ini berisi DAFTAR transaksi (mungkin banyak baris). Ekstrak SEMUA baris transaksi saja.

Kembalikan HANYA JSON array murni (tanpa markdown), setiap elemen:

{
  "date": "YYYY-MM-DD",
  "time": "HH:MM",
  "label": "<jenis/teks baris transaksi apa adanya, misal: Parking, Parkir, Pembayaran, Top Up, Isi ulang>",
  "location": "<isi kolom LOKASI apa adanya jika ada, atau null jika kosong / '—' / '-' / tidak ada kolom lokasi>",
  "nominal": <angka positif dari kolom NOMINAL transaksi, tanpa titik/koma/Rp/tanda minus; JANGAN ambil kolom SALDO>,
  "is_topup": true|false
}

Aturan:
- "is_topup" true jika baris itu Top Up / Isi ulang / Isi saldo / nominal bertanda positif (+Rp); false untuk pengeluaran (Parking, Parkir, Pembayaran, -Rp).
- ABAIKAN dan JANGAN masukkan baris header tabel atau baris ringkasan bawah seperti "Total isi ulang" atau "Total pengeluaran".
- Ambil angka dari kolom NOMINAL (bukan SALDO), ubah jadi angka positif murni (misal "-Rp 13.000" -> 13000, "IDR 4,000.00" -> 4000).
- Jika gambar adalah tabel mutasi (seperti Copilot) dengan kolom LOKASI, salin nama lokasinya ke "location". Jika kolom LOKASI bernilai "—" / "-" atau gambar adalah riwayat myBCA Flazz tanpa nama tempat, isi "location" dengan null.
- Ambil tanggal sesuai baris transaksi (format bisa "06 Oct 2026" atau "31/10/2026", konversi ke "YYYY-MM-DD").
- "time" diisi jam transaksi ("HH:MM" atau "HH:MM:SS", 24 jam) jika screenshot mencantumkan jam. Jika tidak ada jam pada baris tsb, isi null. Jangan mengarang jam.
- Urutkan elemen array sesuai urutan tampil di screenshot.
- Kembalikan JSON array murni saja, tidak ada teks lain sebelum/sesudahnya."""


# ─────────────────────────────────────────────────────────────────────────
# Pembersihan teks & Description per kategori (logika dipastikan di Python)
# ─────────────────────────────────────────────────────────────────────────

_LOCATION_PLACEHOLDERS = {
    "", "-", "—", "–", "--", "n/a", "na", "null", "none",
    "parking", "parkir", "pembayaran", "kartu",
}


def _clean_fuel_type(raw) -> str:
    """Rapikan nama BBM: hilangkan underscore (PERTAMAX_TURBO -> PERTAMAX TURBO)."""
    if not raw:
        return ""
    text = str(raw).replace("_", " ")
    return " ".join(text.split()).strip()


def _clean_location(raw) -> str:
    """Rapikan nama lokasi dari struk/Copilot/EXIF. Mengembalikan '' jika kosong/placeholder."""
    if raw is None:
        return ""
    text = " ".join(str(raw).split()).strip()
    if text.lower() in _LOCATION_PLACEHOLDERS:
        return ""
    # Bersihkan awalan "Parkir " / "Parking " (mis. "Parkir The Park Pejaten" -> "The Park Pejaten").
    stripped = re.sub(r"^(?:parkir|parking)\s+", "", text, flags=re.IGNORECASE).strip()
    if stripped and stripped.lower() not in _LOCATION_PLACEHOLDERS:
        text = stripped
    if text.lower() in _LOCATION_PLACEHOLDERS:
        return ""
    return text


def extract_liters_from_description(description: str):
    """Ekstrak angka liter dari teks description bensin (mis. 'PERTAMAX TURBO 2.551 Liter' -> 2.551)."""
    if not description:
        return None
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:liter|ltr|l)\b", str(description), flags=re.IGNORECASE)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", "."))
        return val if val > 0 else None
    except ValueError:
        return None


def compute_pertalite_amount(
    category: str,
    description: str,
    nominal,
    pertalite_price: float = DEFAULT_PERTALITE_PRICE,
) -> float:
    """Hitung nominal setara harga Pertalite (Kolom F).

    - parkir, drink, dan bensin PERTALITE -> sama dengan nominal aktual (Kolom E).
    - bensin non-Pertalite (PERTAMAX, PERTAMAX TURBO, dll.) -> round(liter * pertalite_price).
    - Jika liter tidak ditemukan di description -> fallback ke nominal aktual.
    """
    nom = parse_nominal(nominal)
    cat = (category or "").strip().lower()
    if cat != "bensin":
        return nom
    desc = (description or "").strip()
    if "pertalite" in desc.lower():
        return nom
    liters = extract_liters_from_description(desc)
    if liters is not None and pertalite_price and pertalite_price > 0:
        return float(round(liters * float(pertalite_price)))
    return nom


def build_description(item: dict) -> str:
    itype = (item.get("type") or "").strip().lower()

    if itype == "bensin":
        fuel = _clean_fuel_type(item.get("fuel_type"))
        liters = item.get("liters")
        if not fuel:
            return "-"
        if liters:
            try:
                liters_fmt = f"{float(liters):g}"
            except (TypeError, ValueError):
                liters_fmt = str(liters)
            return f"{fuel} {liters_fmt} Liter"
        return fuel

    if itype == "drink":
        drink = (item.get("drink_name") or "").strip()
        outlet = (item.get("outlet_name") or "").strip()
        parts = [p for p in [drink, outlet] if p]
        return " - ".join(parts) if parts else "-"

    if itype == "parkir":
        loc = _clean_location(item.get("location_name"))
        return loc if loc else "-"

    return "-"


# ─────────────────────────────────────────────────────────────────────────
# Parsing
# ─────────────────────────────────────────────────────────────────────────


def parse_date_safe(raw):
    """Parse tanggal struk Indonesia -> datetime.date, atau None.

    ATURAN PENTING (penyebab bug "tanggal berantakan"):

    Parser lama memakai `dayfirst=False, yearfirst=True`. Dua masalah:

      1. `yearfirst=True` membuat tahun 2 digit dibaca sebagai AWAL string,
         sehingga "2 Mar 26" -> 2002-03-26 dan "12/03/26" -> 2012-03-26.
         Baris-baris ini lalu terlempar ke tahun 2002/2012 saat disort,
         jadi urutan tanggal di Excel tampak kacau.
      2. `dayfirst=False` menukar hari/bulan pada format numerik seperti
         "12/03/2026" -> 2026-12-03 (12 Maret dibaca 3 Desember).

    Solusi: parser berlapis, paling spesifik dulu.
      - ISO `YYYY-MM-DD` (paling tidak ambigu) -> format eksplisit.
      - `DD/MM/YYYY` dan `DD-MM-YYYY` (4 digit tahun) -> format eksplisit.
      - Teks Indonesia ("2 Mar 2026", "02 Maret 26") -> dateutil dayfirst.
      - Fallback terakhir: dateutil dayfirst + normalisasi tahun 2 digit.
    Semua hasil selalu di-normalisasi supaya tahun 2 digit masuk abad 2000.
    """
    if not raw:
        return None
    if isinstance(raw, (int, float)):
        return None
    text = str(raw).strip()
    if not text:
        return None

    # Normalisasi ringan: buang spasi ganda & ganti nama bulan Indonesia.
    text = " ".join(text.split())
    text = _id_month_to_num(text)

    # 1) ISO / paling tidak ambigu: YYYY-MM-DD atau YYYY/MM/DD.
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        dt = _safe_date(y, mo, d)
        if dt:
            return dt
    # 1b) YYYYMMDD (8 digit rapat, format struk digital).
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        dt = _safe_date(y, mo, d)
        if dt:
            return dt

    # 2) Numerik dengan tahun 4 digit -> eksplisit DD/MM/YYYY (gaya Indonesia).
    m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", text)
    if m:
        d, mo, y = (int(x) for x in m.groups())
        dt = _safe_date(y, mo, d)
        if dt:
            return dt

    # 3) Numerik dengan tahun 2 digit -> DD/MM/YY (gaya Indonesia),
    #    tahun 2 digit dipetakan ke 2000-an.
    m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2})$", text)
    if m:
        d, mo, y2 = (int(x) for x in m.groups())
        dt = _safe_date(2000 + y2, mo, d)
        if dt:
            return dt

    # 4) Teks bebas ("2 Mar 2026", "02 Maret 26", "Mar 2, 2026").
    for kwargs in (
        {"dayfirst": True, "yearfirst": False},
        {"dayfirst": True},
    ):
        try:
            parsed = dateparser.parse(text, **kwargs)
        except Exception:
            parsed = None
        if parsed:
            # yearfirst bug tidak terpakai di sini, tapi jaga-jaga: tahun 2 digit
            # hasil dateutil kadang salah -> koreksi bila < 100 tahun terakhir.
            y = parsed.year
            if y < 100:
                y += 2000
            elif y < 1000:
                pass
            if 1900 <= y <= 2100:
                try:
                    return parsed.replace(year=y).date()
                except ValueError:
                    return parsed.date()
    return None


_ID_MONTHS = {
    "jan": 1, "januari": 1,
    "feb": 2, "februari": 2, "peb": 2, "pebruari": 2,
    "mar": 3, "maret": 3,
    "apr": 4, "april": 4,
    "mei": 5, "may": 5,
    "jun": 6, "juni": 6,
    "jul": 7, "juli": 7,
    "agu": 8, "ags": 8, "agustus": 8, "aug": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10,
    "nov": 11, "november": 11,
    "des": 12, "desember": 12, "dec": 12,
}


def _id_month_to_num(text: str) -> str:
    """Ganti nama bulan Indonesia -> angka supaya dateutil konsisten.

    Contoh: "2 Maret 2026" -> "2 3 2026", "02 Peb 26" -> "02 2 26"."""
    def repl(match):
        token = match.group(1).lower()
        return str(_ID_MONTHS[token]) if token in _ID_MONTHS else match.group(1)

    return re.sub(
        r"\b([A-Za-z]+)\b", repl, text
    )


def _safe_date(year: int, month: int, day: int):
    """Buat datetime.date dengan aman (hindari ValueError)."""
    from datetime import date as _date

    try:
        return _date(year, month, day)
    except ValueError:
        return None


def parse_time_safe(raw):
    """Parse kolom 'time' (HH:MM atau HH:MM:SS) -> datetime.timedelta sejak tengah
    malam, atau None bila kosong/tidak valid."""
    from datetime import time as _time, timedelta

    if not raw:
        return None
    if isinstance(raw, (int, float)):
        return None
    import datetime as _dt
    if isinstance(raw, _dt.timedelta):
        return raw
    if isinstance(raw, _dt.time):
        return timedelta(hours=raw.hour, minutes=raw.minute, seconds=raw.second)
    text = str(raw).strip()
    if not text:
        return None
    try:
        t = dateparser.parse(text)
        if t is None:
            return None
        return timedelta(hours=t.hour, minutes=t.minute, seconds=t.second)
    except Exception:
        return None


def parse_nominal(value):
    """Nominal -> float positif.

    Menangani format Rupiah/Indonesia maupun internasional:
      - "-Rp 13.000" / "Rp 13.000" / "13.000" -> 13000.0
      - "1.250.000" -> 1250000.0
      - "IDR 4,000.00" -> 4000.0
      - "Rp 4.000,00" -> 4000.0
      - -13000 / 13000 -> 13000.0
    """
    import math

    if value is None or _is_na(value):
        return 0.0
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        fval = float(value)
        return 0.0 if (math.isnan(fval) or math.isinf(fval)) else abs(fval)

    text = str(value).strip()
    if not text:
        return 0.0

    # Ambil hanya digit dan pemisah titik/koma (buang Rp, IDR, spasi, minus/plus).
    cleaned = re.sub(r"[^\d.,]", "", text)
    if not cleaned or not re.search(r"\d", cleaned):
        return 0.0

    has_dot = "." in cleaned
    has_comma = "," in cleaned

    if has_dot and has_comma:
        # Pemisah paling kanan adalah desimal, sisanya pemisah ribuan.
        if cleaned.rfind(".") > cleaned.rfind(","):
            num_str = cleaned.replace(",", "")
        else:
            num_str = cleaned.replace(".", "").replace(",", ".")
    elif has_dot:
        parts = cleaned.split(".")
        if len(parts) > 2:
            # Lebih dari satu titik (mis. 1.250.000) -> pemisah ribuan.
            num_str = "".join(parts)
        elif len(parts) == 2 and len(parts[1]) == 3:
            # Tepat 3 digit setelah titik (mis. 13.000, 9.500) -> ribuan Indonesia.
            num_str = "".join(parts)
        else:
            num_str = cleaned
    elif has_comma:
        parts = cleaned.split(",")
        if len(parts) > 2:
            num_str = "".join(parts)
        elif len(parts) == 2 and len(parts[1]) == 3:
            num_str = "".join(parts)
        else:
            num_str = cleaned.replace(",", ".")
    else:
        num_str = cleaned

    try:
        return abs(float(num_str))
    except ValueError:
        return 0.0


def _to_date(d):
    return d if d else __import__("datetime").date.max


def _as_date(v):
    """Normalisasi apa pun -> datetime.date atau None.

    Penting untuk stabilitas sort: OCR/dateutil kadang menghasilkan
    `datetime.datetime` (bukan `date`), dan mencampur date dengan datetime di
    dalam tuple sort bisa memicu TypeError sehingga pandas diam-diam tidak
    mengurutkan. Semua dijadikan `date` murni lebih dulu.
    """
    import datetime as _dt

    if v is None or _is_na(v):
        return None
    if isinstance(v, _dt.datetime):
        return v.date()
    if isinstance(v, _dt.date):
        return v
    return parse_date_safe(v)


def _time_seconds(v):
    """time (timedelta / time / str) -> detik sejak 00:00, atau -1 bila kosong."""
    import datetime as _dt

    if v is None or _is_na(v):
        return -1
    if isinstance(v, _dt.timedelta):
        return int(v.total_seconds())
    if isinstance(v, _dt.time):
        return v.hour * 3600 + v.minute * 60 + v.second
    td = parse_time_safe(v)
    if td is None:
        return -1
    return int(td.total_seconds())


def _sort_datetime(item):
    """Kunci sort gabungan: (date_obj atau date.max, detik atau -1).

    -1 dipakai untuk baris tanpa jam agar baris berjam muncul duluan di hari
    yang sama. Selalu mengembalikan tuple berisi (date, int) yang homogen
    supaya perbandingan antar-baris tidak pernah gagal."""
    import datetime as _dt

    d = _as_date(item.get("date")) or _dt.date.max
    return (d, _time_seconds(item.get("time")))


def _is_na(v):
    try:
        import pandas as pd

        return bool(pd.isna(v))
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────
# Struk fisik -> rows
# ─────────────────────────────────────────────────────────────────────────


def receipt_sort_key(parsed: dict):
    """Kunci urutan PDF untuk satu struk fisik, dari tanggal & jam hasil OCR.

    Memakai parser yang sama dengan build_rows supaya urutan halaman PDF selalu
    konsisten dengan urutan baris Excel. Struk tanpa tanggal valid diletakkan
    paling belakang (date.max)."""
    if not isinstance(parsed, dict):
        return _sort_datetime({})
    item = {
        "date": _as_date(parsed.get("date")),
        "time": parse_time_safe(parsed.get("time")),
    }
    return _sort_datetime(item)


def build_rows(extracted_items: list) -> list:
    """Ubah daftar hasil struk menjadi DataFrame (date, time, category, description,
    nominal, location_name) dan urutkan kronologis berdasarkan tanggal + jam.
    Baris tanpa tanggal diletakkan di akhir."""
    import pandas as pd

    rows = []
    for item in extracted_items:
        rows.append(
            {
                "date": _as_date(item.get("date")),
                "time": parse_time_safe(item.get("time")),
                "category": (item.get("type") or "-").strip().lower(),
                "description": build_description(item),
                "nominal": parse_nominal(item.get("nominal")),
                "location_name": _clean_location(item.get("location_name")),
            }
        )

    # Sort deterministik pakai Python murni (bukan df.sort_values atas kolom
    # tuple). `list.sort` bersifat STABLE, jadi baris dengan tanggal & jam sama
    # mempertahankan urutan asli input — tidak pernah "melompat" antar-rerun.
    rows.sort(key=_sort_datetime)

    df = pd.DataFrame(rows)
    if df.empty:
        # Pastikan kolom tetap ada walau tanpa baris.
        return pd.DataFrame(columns=["date", "time", "category", "description", "nominal", "location_name"])
    return df.reset_index(drop=True)


# ─────────────────────────────────────────────────────────────────────────
# Flazz & Copilot e-money: normalisasi + dedup lintas sumber + skip topup
# ─────────────────────────────────────────────────────────────────────────

_TOPUP_KEYWORDS = ("top up", "topup", "top-up", "top_up", "isi saldo", "isi ulang")
_SUMMARY_KEYWORDS = (
    "total isi ulang",
    "total pengeluaran",
    "total transaksi",
    "grand total",
    "subtotal",
)


def _is_topup(row: dict) -> bool:
    if row.get("is_topup") is True:
        return True
    label = (row.get("label") or "").strip().lower()
    loc = (row.get("location") or "").strip().lower()
    combined = f"{label} {loc}"
    if any(kw in combined for kw in _TOPUP_KEYWORDS):
        return True
    raw_nom = row.get("nominal")
    if isinstance(raw_nom, str) and raw_nom.strip().startswith("+"):
        return True
    return False


def _is_summary_row(row: dict) -> bool:
    if row.get("is_summary") is True:
        return True
    label = (row.get("label") or "").strip().lower()
    loc = (row.get("location") or "").strip().lower()
    for text in (label, loc):
        if not text:
            continue
        if any(kw in text for kw in _SUMMARY_KEYWORDS) or text.startswith("total "):
            return True
    return False


def _times_compatible(t1, t2, max_diff_sec: int = 300) -> bool:
    """True jika dua waktu cocok: salah satu kosong, atau selisih <= max_diff_sec."""
    s1 = _time_seconds(t1)
    s2 = _time_seconds(t2)
    if s1 < 0 or s2 < 0:
        return True
    return abs(s1 - s2) <= max_diff_sec


def _time_diff_or_inf(t1, t2) -> int:
    s1 = _time_seconds(t1)
    s2 = _time_seconds(t2)
    if s1 < 0 or s2 < 0:
        return 10**9
    return abs(s1 - s2)


def _pick_better_location(loc_a: str, loc_b: str) -> str:
    """Pilih nama lokasi terbaik di antara dua kandidat yang sudah dibersihkan."""
    a = _clean_location(loc_a)
    b = _clean_location(loc_b)
    if not a:
        return b
    if not b:
        return a
    # Jika salah satu terpotong dengan '...', utamakan yang tidak terpotong.
    a_trunc = a.endswith("...") or a.endswith("…")
    b_trunc = b.endswith("...") or b.endswith("…")
    if a_trunc and not b_trunc:
        return b
    if b_trunc and not a_trunc:
        return a
    return a


def normalise_flazz_rows(flazz_items: list) -> list:
    """Buang baris Top Up / Isi ulang / ringkasan total, lalu kembalikan baris
    pengeluaran sebagai list dict {date, time, nominal, label, location, is_parking}.

    flazz_items bisa berupa list flat (dict), ataupun list[list[dict]]
    (per-screenshot). Untuk flat, diperlakukan sebagai satu screenshot."""
    if not flazz_items:
        return []
    if isinstance(flazz_items[0], list):
        per_file = flazz_items
    else:
        per_file = [flazz_items]

    result = []
    for items in per_file:
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            if _is_topup(it) or _is_summary_row(it):
                continue
            nominal = parse_nominal(it.get("nominal"))
            if nominal <= 0:
                continue
            label = (it.get("label") or "").strip()
            location = _clean_location(it.get("location") or it.get("location_name"))
            is_parking = "park" in label.lower()
            result.append(
                {
                    "date": _as_date(it.get("date")),
                    "time": parse_time_safe(it.get("time")),
                    "nominal": nominal,
                    "label": label,
                    "location": location,
                    "is_parking": is_parking,
                }
            )
    return result


def _dedupe_emoney_across_files(per_file: list, max_time_diff_sec: int = 300) -> tuple:
    """Dedup baris e-money lintas screenshot (myBCA Flazz ↔ SS Copilot ↔ overlap SS).

    - Dua baris dari screenshot BERBEDA dengan (date, nominal) sama dan selisih jam
      <= max_time_diff_sec digabung jadi 1 baris, sambil mempertahankan nama
      lokasi yang tersedia (mis. LOKASI dari SS Copilot mengalahkan '-' dari Flazz).
    - Dua baris berbeda di dalam SATU screenshot tidak saling menghapus.

    Return (canonical_rows, skipped_count, matched_pairs).
    """
    merged = []
    skipped = 0
    matched = []

    for file_idx, items in enumerate(per_file):
        for it in items:
            d = it.get("date")
            nom = round(float(it.get("nominal") or 0), 2)
            t = it.get("time")

            best_idx = None
            best_score = None
            if d is not None:
                for idx, m in enumerate(merged):
                    if file_idx in m["_files"]:
                        continue
                    if m["date"] != d or round(float(m["nominal"]), 2) != nom:
                        continue
                    if not _times_compatible(m["time"], t, max_time_diff_sec):
                        continue
                    diff = _time_diff_or_inf(m["time"], t)
                    if best_score is None or diff < best_score:
                        best_score = diff
                        best_idx = idx

            if best_idx is not None:
                m = merged[best_idx]
                m["_files"].add(file_idx)
                m["location"] = _pick_better_location(m["location"], it.get("location", ""))
                if m["time"] is None and t is not None:
                    m["time"] = t
                if it.get("is_parking"):
                    m["is_parking"] = True
                skipped += 1
                matched.append((d, it["nominal"]))
            else:
                entry = dict(it)
                entry["_files"] = {file_idx}
                merged.append(entry)

    cleaned = []
    for m in merged:
        m.pop("_files", None)
        cleaned.append(m)
    return cleaned, skipped, matched


def dedupe_flazz_against_receipts(
    flazz_rows: list,
    receipt_rows: list,
    max_time_diff_sec: int = 300,
) -> tuple:
    """Cocokkan baris e-money (myBCA Flazz & SS Copilot) antar-screenshot dan ke
    struk parkir fisik secara 1-lawan-1 (sadar tanggal, nominal, & jam).

    flazz_rows dapat berupa:
      - list flat dict (hasil normalise_flazz_rows), atau
      - list[list[dict]] (per screenshot).

    receipt_rows: list dict hasil build_rows (memiliki date, time, category, nominal).

    Return (kept: list[dict], skipped: int, matched_pairs: list[tuple]).
    """
    if not flazz_rows:
        return [], 0, []
    if isinstance(flazz_rows[0], list):
        per_file = [normalise_flazz_rows(items) for items in flazz_rows]
    else:
        per_file = [normalise_flazz_rows(flazz_rows)]

    # 1) Dedup lintas screenshot e-money (Flazz <-> Copilot <-> overlap SS),
    #    mempertahankan lokasi terbaik yang tersedia.
    canonical, skipped, matched = _dedupe_emoney_across_files(
        per_file, max_time_diff_sec=max_time_diff_sec
    )

    # 2) Cocokkan 1-lawan-1 terhadap struk parkir fisik.
    receipt_candidates = []
    for idx, r in enumerate(receipt_rows or []):
        if (r.get("category") or r.get("type") or "").strip().lower() != "parkir":
            continue
        rd = _as_date(r.get("date"))
        rnom = parse_nominal(r.get("nominal"))
        if rd is None or rnom <= 0:
            continue
        receipt_candidates.append(
            {
                "idx": idx,
                "date": rd,
                "time": parse_time_safe(r.get("time")),
                "nominal": round(rnom, 2),
                "used": False,
            }
        )

    kept = []
    for fr in canonical:
        d = fr.get("date")
        nom = round(float(fr.get("nominal") or 0), 2)
        t = fr.get("time")

        best_rc = None
        best_score = None
        if d is not None:
            for rc in receipt_candidates:
                if rc["used"]:
                    continue
                if rc["date"] != d or rc["nominal"] != nom:
                    continue
                if not _times_compatible(rc["time"], t, max_time_diff_sec):
                    continue
                diff = _time_diff_or_inf(rc["time"], t)
                if best_score is None or diff < best_score:
                    best_score = diff
                    best_rc = rc

        if best_rc is not None:
            best_rc["used"] = True
            skipped += 1
            matched.append((d, fr["nominal"]))
        else:
            kept.append(fr)

    return kept, skipped, matched


def merge_receipts_and_flazz(
    extracted_items: list,
    flazz_items_by_file: list,
    max_time_diff_sec: int = 300,
) -> tuple:
    """Gabungkan struk fisik + screenshot myBCA Flazz + tabel Copilot secara cerdas.

    Prioritas lokasi saat transaksi yang sama muncul di beberapa sumber:
      1. Nama lokasi dari OCR Struk Kertas
      2. Kolom LOKASI dari SS Copilot
      3. EXIF GPS foto struk (`_exif_location`)
      4. "-"

    Kasus struk parkir fisik dengan TOTAL kosong/0 (mis. Baywalk Pluit):
      - Dicocokkan berdasarkan tanggal + selisih jam berdekatan (<= max_time_diff_sec)
        dengan baris e-money untuk mengisi nominal sekaligus mencegah duplikat.

    Return (final_items, flazz_kept, flazz_skipped, matched, stats).
    """
    receipts = [dict(it) for it in (extracted_items or []) if isinstance(it, dict)]

    if not flazz_items_by_file:
        per_file = []
    elif isinstance(flazz_items_by_file[0], list):
        per_file = [normalise_flazz_rows(items) for items in flazz_items_by_file]
    else:
        per_file = [normalise_flazz_rows(flazz_items_by_file)]

    # 1) Dedup lintas screenshot e-money (myBCA Flazz <-> SS Copilot <-> overlap SS).
    canonical, skipped, matched = _dedupe_emoney_across_files(
        per_file, max_time_diff_sec=max_time_diff_sec
    )

    stats = {
        "enriched_nominal": 0,
        "enriched_location_copilot": 0,
        "enriched_location_exif": 0,
    }

    used_emoney = set()

    # 2a) Cocokkan struk parkir yang punya nominal > 0 (1-lawan-1, sadar jam).
    for r in receipts:
        if (r.get("type") or "").strip().lower() != "parkir":
            continue
        rd = _as_date(r.get("date"))
        rnom = parse_nominal(r.get("nominal"))
        rt = parse_time_safe(r.get("time"))
        if rd is None or rnom <= 0:
            continue

        best_idx = None
        best_score = None
        for idx, fr in enumerate(canonical):
            if idx in used_emoney:
                continue
            if fr["date"] != rd or round(float(fr["nominal"]), 2) != round(rnom, 2):
                continue
            if not _times_compatible(rt, fr["time"], max_time_diff_sec):
                continue
            diff = _time_diff_or_inf(rt, fr["time"])
            if best_score is None or diff < best_score:
                best_score = diff
                best_idx = idx

        if best_idx is not None:
            fr = canonical[best_idx]
            used_emoney.add(best_idx)
            skipped += 1
            matched.append((rd, rnom))
            # Prioritas lokasi: OCR struk > SS Copilot.
            if not _clean_location(r.get("location_name")) and fr.get("location"):
                r["location_name"] = fr["location"]
                stats["enriched_location_copilot"] += 1

    # 2b) Cocokkan struk parkir yang nominalnya kosong/0 berdasarkan tanggal + jam dekat.
    for r in receipts:
        if (r.get("type") or "").strip().lower() != "parkir":
            continue
        rd = _as_date(r.get("date"))
        rnom = parse_nominal(r.get("nominal"))
        rt = parse_time_safe(r.get("time"))
        if rd is None or rnom > 0 or _time_seconds(rt) < 0:
            continue

        best_idx = None
        best_score = None
        for idx, fr in enumerate(canonical):
            if idx in used_emoney:
                continue
            if fr["date"] != rd or fr["nominal"] <= 0:
                continue
            if _time_seconds(fr["time"]) < 0:
                continue
            diff = _time_diff_or_inf(rt, fr["time"])
            if diff <= max_time_diff_sec and (best_score is None or diff < best_score):
                best_score = diff
                best_idx = idx

        if best_idx is not None:
            fr = canonical[best_idx]
            used_emoney.add(best_idx)
            r["nominal"] = fr["nominal"]
            stats["enriched_nominal"] += 1
            skipped += 1
            matched.append((rd, fr["nominal"]))
            if not _clean_location(r.get("location_name")) and fr.get("location"):
                r["location_name"] = fr["location"]
                stats["enriched_location_copilot"] += 1

    # 3) Fallback EXIF GPS hanya jika lokasi masih kosong setelah cek Struk & SS Copilot.
    for r in receipts:
        if (r.get("type") or "").strip().lower() == "parkir":
            if not _clean_location(r.get("location_name")):
                exif_loc = _clean_location(r.get("_exif_location"))
                if exif_loc:
                    r["location_name"] = exif_loc
                    stats["enriched_location_exif"] += 1
        r.pop("_exif_location", None)

    # 4) Baris e-money tersisa -> jadi baris parkir dengan lokasi terbaik (Copilot atau "-").
    flazz_kept = [fr for idx, fr in enumerate(canonical) if idx not in used_emoney]
    flazz_as_receipts = []
    for fr in flazz_kept:
        loc = fr.get("location") or "-"
        flazz_as_receipts.append(
            {
                "date": fr["date"],
                "time": fr.get("time"),
                "type": "parkir",
                "nominal": fr["nominal"],
                "location_name": loc,
            }
        )

    final_items = receipts + flazz_as_receipts
    return final_items, flazz_kept, skipped, matched, stats
