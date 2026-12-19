"""
fetch_eps.py  (v5 - LIGHT CAPITAL / FCF 5 TAHUN)
Dijalankan oleh GitHub Actions (bukan Apps Script) - IP GitHub Actions gak
kena block "Undeclared Automated Tool" kayak IP Apps Script.

Alur:
1. Baca tickers.txt (list ticker BB Screener) + auto-sync dari Google Sheet.
2. Ambil CIK tiap ticker dari mirror jadchaar/sec-cik-mapper.
3. Buat tiap ticker, fetch dari SEC EDGAR companyconcept API:
   - EPS 5 tahun (avgEPS5Y)
   - Revenue 5 tahun (multi-tag, digabung) -> revenueCAGR5Y
   - Operating Cash Flow, Capex, capitalized software 5 tahun -> metrik FCF
4. Skip ticker yang udah di-cache, masih fresh (<30 hari) DAN schema-nya
   sama dengan SCHEMA_VERSION sekarang.
5. Simpan semua hasil ke eps_cache.json di root repo.

PENTING: ganti CONTACT_EMAIL di bawah ke email asli kamu sebelum commit.
SEC EDGAR mewajibkan User-Agent berisi identitas asli.

============================================================
v5 - LIGHT CAPITAL / FCF (BARU)
============================================================
Tujuan: BB Screener bisa nampilin data free cash flow per ticker, biar
gak perlu cek FCF satu-satu secara manual dari 10 kandidat.

Yang ditambah di tiap entry eps_cache.json:
  "schema": 5
  "fcf": {
      "latestFY", "years", "fcfLatestM" ($ juta), "fcfSeriesM" (oldest->newest),
      "capexPctAvg5Y"   : rata-rata (capex + capitalized software) / revenue, 5 tahun
      "fcfMarginLatest" : FCF / revenue tahun fiskal terakhir (%)
      "fcfMarginAvg5Y"  : rata-rata FCF margin 5 tahun (%)
      "fcfCAGR5Y"       : CAGR FCF (None kalau titik awal/akhir <= 0)
      "fcfUpYears"      : berapa kali FCF naik YoY (dari fcfYoYCount perbandingan)
      "fcfYoYCount"     : jumlah perbandingan YoY (4 untuk 5 tahun data)
      "fcfAllPositive"  : FCF positif di semua tahun
      "fcfMaxDropPct"   : penurunan YoY terbesar (%), 0 kalau gak pernah turun
      "fcfLatestGtOldest": FCF terakhir > FCF 5 tahun lalu
  }
  atau "fcf": null + "fcfReason" kalau data gak cukup (jujur N/A, gak ditebak).

Definisi:  FCF = Operating Cash Flow - Capex (PP&E) - capitalized software.
Data dari 10-K TAHUNAN -> yang dipakai tahun fiskal terakhir, BUKAN TTM.
Threshold light-capital (Capex<=5%, FCF margin>=15%, dst) sengaja TIDAK
ditaruh di sini - ada di Apps Script (LIGHT_CAP_CONFIG), biar bisa di-tune
tanpa fetch ulang.

Revenue sekarang di-fetch multi-tag lalu digabung per tanggal akhir periode
(Revenues, RevenueFromContractWithCustomer..., SalesRevenueNet, dst). Ini
sekalian memperbaiki masalah gap tag-switching di revenueCAGR5Y: angka CAGR
beberapa ticker bisa berubah dibanding versi sebelumnya (lebih benar).

SCHEMA_VERSION: kalau entry di cache belum punya schema yang sama, dia
dianggap basi dan di-fetch ulang walau umurnya <30 hari. Run pertama setelah
upgrade ini akan lebih lama (3-4x panggilan SEC per ticker) - normal.
============================================================

============================================================
FIX v2 - Revenue CAGR 5Y ngaco (years dihitung dari selisih fy beneran,
bukan jumlah titik data) + sanity cap >150% / <-90% -> None.
FIX v3 - AUTO TICKER SYNC dari Google Sheet (Publish to web, CSV).
FIX v4 - dedup berdasarkan END DATE periode aktual (bukan field "fy"
filing) + filter periode 340-380 hari (full-year saja).
(Detail lengkap ada di riwayat repo sebelumnya.)
============================================================
"""

import csv
import io
import json
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

CONTACT_EMAIL = "effendilay85@gmail.com"  # ganti kalau perlu
USER_AGENT = f"BOS-Indonesia-Research {CONTACT_EMAIL}"

CIK_MAP_URL = "https://raw.githubusercontent.com/jadchaar/sec-cik-mapper/main/mappings/stocks/ticker_to_cik.json"
COMPANYCONCEPT_BASE = "https://data.sec.gov/api/xbrl/companyconcept"
LOOKBACK_YEARS = 5
HISTORY_FETCH_LIMIT = 8      # ambil lebih dari 5 titik per tag, buffer kalau ada tahun bolong
REFRESH_DAYS = 30
CALL_DELAY_SEC = 0.35
MAX_RETRIES = 3

SCHEMA_VERSION = 5           # naikin angka ini kalau struktur entry berubah -> paksa fetch ulang
STALE_DAYS = 460             # data tahun fiskal terakhir lebih tua dari ini = basi
END_MATCH_TOL_DAYS = 10      # toleransi pencocokan tanggal akhir periode antar tag

SHEET_CSV_URL = ""  # contoh: "https://docs.google.com/spreadsheets/d/e/2PACX-.../pub?gid=0&single=true&output=csv"

MAX_PLAUSIBLE_CAGR_PCT = 150
MIN_PLAUSIBLE_CAGR_PCT = -90
MIN_YEAR_SPAN = 2

OUTPUT_FILE = "eps_cache.json"
TICKERS_FILE = "tickers.txt"

# Urutan tag = prioritas. Tahun yang sama diambil dari tag pertama yang punya data,
# tag berikutnya cuma ngisi tahun yang bolong (perusahaan pindah tag pelaporan).
REVENUE_TAGS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
]
OCF_TAGS = [
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
]
CAPEX_TAGS = [
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
    "PaymentsForCapitalImprovements",
]
SOFTWARE_CAPEX_TAGS = [
    "PaymentsToDevelopSoftware",
    "PaymentsForSoftware",
]


def http_get_json(url, retries=MAX_RETRIES):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8")), 200
        except urllib.error.HTTPError as e:
            if e.code in (403, 429) and attempt < retries - 1:
                wait = 2 * (attempt + 1)
                print(f"  HTTP {e.code}, retry in {wait}s...")
                time.sleep(wait)
                continue
            return None, e.code
        except Exception as e:
            print(f"  exception: {e}")
            return None, 0
    return None, 0


def load_tickers_from_txt():
    tickers = []
    try:
        with open(TICKERS_FILE, "r") as f:
            for line in f:
                line = line.strip().upper()
                if line and not line.startswith("#"):
                    tickers.append(line)
    except FileNotFoundError:
        pass
    return tickers


def load_tickers_from_sheet():
    """Narik daftar Symbol dari link Publish-to-web (CSV) tab BB_SCREENER_ANALYSIS.
    Return [] kalau SHEET_CSV_URL kosong atau gagal fetch."""
    if not SHEET_CSV_URL:
        return []
    req = urllib.request.Request(SHEET_CSV_URL, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8")
    except Exception as e:
        print(f"  GAGAL fetch ticker dari Google Sheet: {e}")
        return []

    reader = csv.DictReader(io.StringIO(text))
    tickers = []
    for row in reader:
        sym = (row.get("Symbol") or "").strip().upper()
        if sym:
            tickers.append(sym)
    return tickers


def load_tickers():
    manual = load_tickers_from_txt()
    from_sheet = load_tickers_from_sheet()
    print(f"Ticker dari tickers.txt (manual watchlist tambahan): {len(manual)}")
    print(f"Ticker dari Google Sheet (auto, BB_SCREENER_ANALYSIS)  : {len(from_sheet)}")
    combined = sorted(set(manual) | set(from_sheet))
    return combined


def load_cik_map():
    print("Fetching CIK map from GitHub mirror...")
    data, code = http_get_json(CIK_MAP_URL)
    if data is None:
        print(f"  GAGAL fetch CIK map (HTTP {code})")
        return {}
    print(f"  OK, {len(data)} ticker termuat di CIK map")
    return {k.upper(): str(v) for k, v in data.items()}


def load_existing_cache():
    try:
        with open(OUTPUT_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def is_fresh(entry):
    """Fresh = umur <30 hari DAN schema sama dengan SCHEMA_VERSION sekarang."""
    if not entry or "lastFetched" not in entry:
        return False
    if entry.get("schema") != SCHEMA_VERSION:
        return False
    try:
        last = datetime.fromisoformat(entry["lastFetched"].replace("Z", "+00:00"))
    except ValueError:
        return False
    age_days = (datetime.now(timezone.utc) - last).days
    return age_days < REFRESH_DAYS


def fetch_concept_history(cik, tag, limit=LOOKBACK_YEARS):
    """
    Ambil data TAHUNAN (10-K, periode 340-380 hari) satu tag us-gaap.
    Dedup berdasarkan END DATE periode aktual (bukan field "fy" filing) -
    lihat FIX v4. Return (list[{fy,val,end}] terbaru dulu, reason_if_none).
    """
    cik_padded = str(cik).zfill(10)
    url = f"{COMPANYCONCEPT_BASE}/CIK{cik_padded}/us-gaap/{tag}.json"
    data, code = http_get_json(url)
    if data is None:
        return None, f"http_{code}"

    units_obj = data.get("units", {})
    unit_key = next(iter(units_obj), None)
    if not unit_key:
        return None, "no_units"
    points = units_obj[unit_key]

    def period_days(p):
        try:
            s = datetime.fromisoformat(p["start"])
            e = datetime.fromisoformat(p["end"])
            return (e - s).days
        except Exception:
            return 0

    annual = [
        p for p in points
        if p.get("form") in ("10-K", "10-K/A")
        and p.get("start") and p.get("end")
        and 340 <= period_days(p) <= 380
    ]
    if not annual:
        return None, "no_annual_data"

    by_end = {}
    for p in annual:
        key = p["end"]
        if key not in by_end or p["filed"] > by_end[key]["filed"]:
            by_end[key] = p

    sorted_points = sorted(by_end.values(), key=lambda p: p["end"], reverse=True)[:limit]
    return [{"fy": int(p["end"][:4]), "val": p["val"], "end": p["end"]} for p in sorted_points], None


# ----------------------------------------------------------------------------
# v5: helper gabung multi-tag + pencocokan antar series
# ----------------------------------------------------------------------------
def find_near_key(d, end, tol_days=END_MATCH_TOL_DAYS):
    """Cari key di dict d (key = 'YYYY-MM-DD') yang tanggalnya dekat 'end'."""
    if end in d:
        return end
    d0 = datetime.fromisoformat(end)
    for k in d:
        if abs((datetime.fromisoformat(k) - d0).days) <= tol_days:
            return k
    return None


def is_recent(merged):
    if not merged:
        return False
    latest = max(datetime.fromisoformat(k) for k in merged)
    return (datetime.now() - latest).days <= STALE_DAYS


def fetch_merged_history(cik, tags, limit=HISTORY_FETCH_LIMIT, stop_on_first=False):
    """
    Coba tag satu per satu, gabung per tanggal akhir periode. Tahun yang sama
    diambil dari tag berprioritas lebih tinggi. Berhenti kalau udah >=5 titik
    DAN yang terbaru masih recent (kalau cuma dapat data lama dari tag lama,
    lanjut coba tag berikutnya - ini kasus tag-switching).
    Return list[{fy,val,end}] terbaru dulu, atau None kalau gak ada data sama sekali.
    """
    merged = {}
    for tag in tags:
        pts, _reason = fetch_concept_history(cik, tag, limit=limit)
        time.sleep(CALL_DELAY_SEC)
        if not pts:
            continue
        for p in pts:
            if find_near_key(merged, p["end"]) is None:
                merged[p["end"]] = p
        if stop_on_first:
            break
        if len(merged) >= LOOKBACK_YEARS and is_recent(merged):
            break
    if not merged:
        return None
    return sorted(merged.values(), key=lambda p: p["end"], reverse=True)[:limit]


def to_end_map(points):
    return {p["end"]: p["val"] for p in (points or [])}


def lookup_by_end(end_map, end, tol_days=END_MATCH_TOL_DAYS):
    k = find_near_key(end_map, end, tol_days)
    return end_map[k] if k is not None else None


def compute_fcf_metrics(ocf_pts, capex_pts, sw_pts, rev_pts):
    """
    FCF = OCF - Capex(PP&E) - capitalized software, per tahun fiskal.
    Butuh 5 tahun fiskal BERURUTAN yang lengkap (OCF + capex + revenue).
    Return (dict_metrik, None) atau (None, reason).
    """
    if not ocf_pts:
        return None, "no_ocf"
    if not capex_pts:
        return None, "no_capex"
    if not rev_pts:
        return None, "no_revenue"

    capex_map = to_end_map(capex_pts)
    sw_map = to_end_map(sw_pts)
    rev_map = to_end_map(rev_pts)

    records = []
    for p in sorted(ocf_pts, key=lambda x: x["end"], reverse=True):
        capex = lookup_by_end(capex_map, p["end"])
        rev = lookup_by_end(rev_map, p["end"])
        if capex is None or rev is None or rev <= 0:
            continue
        sw = lookup_by_end(sw_map, p["end"]) or 0.0
        capex_total = abs(capex) + abs(sw)
        records.append({
            "end": p["end"],
            "rev": float(rev),
            "capex_total": float(capex_total),
            "fcf": float(p["val"]) - float(capex_total),
        })

    if not records:
        return None, "no_aligned_years"

    # ambil run tahun fiskal berurutan mulai dari yang terbaru
    run = [records[0]]
    for r in records[1:]:
        gap = (datetime.fromisoformat(run[-1]["end"]) - datetime.fromisoformat(r["end"])).days
        if 330 <= gap <= 400:
            run.append(r)
        else:
            break
    run = run[:LOOKBACK_YEARS]
    if len(run) < LOOKBACK_YEARS:
        return None, f"fcf_years_insufficient({len(run)})"

    latest_end = datetime.fromisoformat(run[0]["end"])
    if (datetime.now() - latest_end).days > STALE_DAYS:
        return None, "stale_latest_fy"

    series = list(reversed(run))  # oldest -> newest
    fcfs = [r["fcf"] for r in series]
    margins = [r["fcf"] / r["rev"] * 100 for r in series]
    capex_pcts = [r["capex_total"] / r["rev"] * 100 for r in series]

    yoy_count = len(fcfs) - 1
    up_years = sum(1 for i in range(1, len(fcfs)) if fcfs[i] > fcfs[i - 1])

    max_drop = 0.0
    for i in range(1, len(fcfs)):
        prev, cur = fcfs[i - 1], fcfs[i]
        if cur < prev:
            drop = 100.0 if prev <= 0 else (prev - cur) / prev * 100
            max_drop = max(max_drop, drop)

    span_years = round((datetime.fromisoformat(series[-1]["end"]) -
                        datetime.fromisoformat(series[0]["end"])).days / 365.25)
    cagr = None
    if fcfs[0] > 0 and fcfs[-1] > 0 and span_years >= 1:
        cagr = round(((fcfs[-1] / fcfs[0]) ** (1 / span_years) - 1) * 100, 2)

    return {
        "latestFY": series[-1]["end"],
        "years": len(series),
        "fcfLatestM": round(fcfs[-1] / 1e6, 1),
        "fcfSeriesM": [round(v / 1e6, 1) for v in fcfs],
        "capexPctAvg5Y": round(sum(capex_pcts) / len(capex_pcts), 2),
        "fcfMarginLatest": round(margins[-1], 2),
        "fcfMarginAvg5Y": round(sum(margins) / len(margins), 2),
        "fcfCAGR5Y": cagr,
        "fcfUpYears": up_years,
        "fcfYoYCount": yoy_count,
        "fcfAllPositive": all(v > 0 for v in fcfs),
        "fcfMaxDropPct": round(max_drop, 2),
        "fcfLatestGtOldest": fcfs[-1] > fcfs[0],
    }, None


def calc_revenue_cagr_5y(rev_points):
    """
    years dihitung dari SELISIH fy beneran antara titik tertua & terbaru -
    bukan dari jumlah titik data (FIX v2). Return (cagr_or_None, reason_if_none).
    """
    if not rev_points or len(rev_points) < 2:
        return None, "insufficient_revenue_points"

    sorted_asc = sorted(rev_points, key=lambda p: p["fy"])
    oldest, newest = sorted_asc[0], sorted_asc[-1]
    years = newest["fy"] - oldest["fy"]

    if years < MIN_YEAR_SPAN:
        return None, f"year_span_too_small({years})"
    if oldest["val"] <= 0 or newest["val"] <= 0:
        return None, "non_positive_base_or_end"

    cagr = ((newest["val"] / oldest["val"]) ** (1 / years) - 1) * 100

    if cagr > MAX_PLAUSIBLE_CAGR_PCT or cagr < MIN_PLAUSIBLE_CAGR_PCT:
        return None, f"implausible_cagr({round(cagr, 1)}%,years={years})"

    return round(cagr, 4), None


def fetch_ticker_financials(symbol, cik):
    # --- EPS (logika lama, tapi gagal EPS gak otomatis bikin ticker gagal total) ---
    eps_points, eps_reason = fetch_concept_history(cik, "EarningsPerShareDiluted")
    time.sleep(CALL_DELAY_SEC)
    if eps_points is None:
        eps_points, eps_reason = fetch_concept_history(cik, "EarningsPerShareBasic")
        time.sleep(CALL_DELAY_SEC)
    eps_ok = eps_points is not None and len(eps_points) >= 2
    avg_eps_5y = round(sum(p["val"] for p in eps_points) / len(eps_points), 4) if eps_ok else None

    # --- Revenue (multi-tag gabungan) ---
    rev_points = fetch_merged_history(cik, REVENUE_TAGS)
    revenue_cagr_5y, cagr_reason = calc_revenue_cagr_5y(rev_points[:LOOKBACK_YEARS] if rev_points else None)
    if revenue_cagr_5y is None and cagr_reason:
        print(f"  (info) revenueCAGR5Y skipped: {cagr_reason}")

    # --- FCF ---
    fcf, fcf_reason = None, None
    ocf_pts = fetch_merged_history(cik, OCF_TAGS)
    if not ocf_pts:
        fcf_reason = "no_ocf"
    else:
        capex_pts = fetch_merged_history(cik, CAPEX_TAGS)
        if not capex_pts:
            fcf_reason = "no_capex"
        else:
            sw_pts = fetch_merged_history(cik, SOFTWARE_CAPEX_TAGS, stop_on_first=True)
            fcf, fcf_reason = compute_fcf_metrics(ocf_pts, capex_pts, sw_pts, rev_points)

    if not eps_ok and fcf is None:
        return None, eps_reason or fcf_reason or "no_usable_data"

    result = {
        "schema": SCHEMA_VERSION,
        "avgEPS5Y": avg_eps_5y,
        "revenueCAGR5Y": revenue_cagr_5y,
        "fcf": fcf,
        "lastFetched": datetime.now(timezone.utc).isoformat(),
    }
    if fcf is None:
        result["fcfReason"] = fcf_reason
    return result, None


def main():
    tickers = load_tickers()
    print(f"Total ticker di watchlist: {len(tickers)}")

    cik_map = load_cik_map()
    cache = load_existing_cache()

    fetched, skipped_fresh, failed = 0, 0, 0
    fcf_ok, fcf_na = 0, 0
    fail_reasons = []

    for symbol in tickers:
        existing = cache.get(symbol)
        if is_fresh(existing):
            skipped_fresh += 1
            continue

        cik = cik_map.get(symbol)
        if not cik:
            failed += 1
            fail_reasons.append(f"{symbol}:cik_not_found")
            print(f"{symbol}: CIK gak ketemu, skip")
            continue

        print(f"{symbol}: fetching...")
        result, reason = fetch_ticker_financials(symbol, cik)
        if result is None:
            failed += 1
            fail_reasons.append(f"{symbol}:{reason}")
            print(f"  GAGAL: {reason}")
            continue

        cache[symbol] = result
        fetched += 1
        f = result.get("fcf")
        if f:
            fcf_ok += 1
            print(f"  OK avgEPS5Y={result['avgEPS5Y']} revCAGR5Y={result['revenueCAGR5Y']} "
                  f"capex%={f['capexPctAvg5Y']} fcfMargin={f['fcfMarginLatest']}% "
                  f"up={f['fcfUpYears']}/{f['fcfYoYCount']}")
        else:
            fcf_na += 1
            print(f"  OK avgEPS5Y={result['avgEPS5Y']} revCAGR5Y={result['revenueCAGR5Y']} "
                  f"FCF=N/A ({result.get('fcfReason')})")

    with open(OUTPUT_FILE, "w") as f:
        json.dump(cache, f, indent=2, sort_keys=True)

    print("\n=== SUMMARY ===")
    print(f"Fetched baru : {fetched}  (FCF ok: {fcf_ok} | FCF N/A: {fcf_na})")
    print(f"Skip (fresh) : {skipped_fresh}")
    print(f"Gagal        : {failed}")
    if fail_reasons:
        print("Sample gagal:", ", ".join(fail_reasons[:10]))
    print(f"Total ticker di cache: {len(cache)}")


if __name__ == "__main__":
    main()
