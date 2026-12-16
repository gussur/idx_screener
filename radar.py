# ============================================================
# RADAR SAHAM IDX — harian, setelah bursa tutup → TELEGRAM
# Pengganti radar lama (Google Apps Script + Sheets).
#
# Alur:
#  1. Daftar & pra-saring seluruh saham BEI dari TradingView
#     (cadangan: stocks.csv + daftar bawaan bila TradingView menolak).
#  2. Data harian kandidat dari Yahoo: buang saham suspend / tidak aktif /
#     gocapan / tidak likuid, lalu hitung skor 0–100.
#  3. 20 teratas disimpan ke data/picks/, 10 teratas dikirim ke Telegram.
#  4. Pilihan hari-hari sebelumnya dinilai otomatis (open/high/low/close
#     hari bursa berikutnya) → data/accuracy.csv, ringkasannya ikut dikirim.
# ============================================================
import math
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd
import requests

from screener import (FALLBACK_STOCKS, FORCE_RUN, HERE, WIB, calc_rsi,
                      download, load_exclude, send_telegram, _norm)

# ─────────────────────────────────────────────
# SETTINGS
# ─────────────────────────────────────────────
MIN_PRICE          = 100            # buang saham gocapan / harga sangat rendah
MIN_AVG_VALUE_IDR  = 3_000_000_000  # rata-rata nilai transaksi 20 hari
MIN_TODAY_VALUE    = 1_000_000_000  # nilai transaksi hari ini
MAX_ZERO_VOL_DAYS  = 1              # maks hari tanpa transaksi dlm 20 hari
MAX_CANDIDATES_TV  = 300            # kandidat dari TradingView yang dicek Yahoo
TOP_SAVE           = 20
TOP_SEND           = 10
HIT_TARGET_PCT     = 2.0
READY_AFTER        = (16, 30)       # data harian dianggap final setelah jam ini (WIB)            # "kena" bila high besok >= close sinyal +2%

DATA_DIR     = os.path.join(HERE, "data")
PICKS_DIR    = os.path.join(DATA_DIR, "picks")
ACCURACY_CSV = os.path.join(DATA_DIR, "accuracy.csv")

TV_URL = "https://scanner.tradingview.com/indonesia/scan"
TV_COLUMNS = ["name", "close", "change", "volume", "Value.Traded"]


# ─────────────────────────────────────────────
# 1. UNIVERSE
# ─────────────────────────────────────────────
def tradingview_universe():
    """Return (semua_kode, kandidat) dari TradingView, atau (None, None)."""
    body = {
        "filter": [{"left": "type", "operation": "equal", "right": "stock"}],
        "markets": ["indonesia"],
        "columns": TV_COLUMNS,
        "sort": {"sortBy": "Value.Traded", "sortOrder": "desc"},
        "range": [0, 2000],
    }
    try:
        r = requests.post(TV_URL, json=body, timeout=30, headers={
            "User-Agent": "Mozilla/5.0", "Origin": "https://www.tradingview.com",
            "Referer": "https://www.tradingview.com/"})
        r.raise_for_status()
        rows = r.json().get("data", [])
    except Exception as e:
        print(f"[TradingView] Gagal: {e}")
        return None, None
    if len(rows) < 100:
        print(f"[TradingView] Data terlalu sedikit ({len(rows)}).")
        return None, None

    allc, cand = [], []
    for row in rows:
        sym = row.get("s", "")
        if not sym.startswith("IDX:"):
            continue
        name, close, change, vol, value = (row["d"] + [None] * 5)[:5]
        code = _norm(name or sym[4:])
        if not code:
            continue
        allc.append(code)
        if (close or 0) >= MIN_PRICE and (change or 0) > 0 and \
                (vol or 0) > 0 and (value or 0) >= MIN_TODAY_VALUE:
            cand.append(code)
    print(f"[TradingView] {len(allc)} saham, {len(cand)} kandidat awal.")
    return allc, cand[:MAX_CANDIDATES_TV]


def fallback_universe():
    codes = []
    try:
        codes = [c for c in (_norm(x) for x in pd.read_csv(
            os.path.join(HERE, "stocks.csv"), header=None)[0]) if c]
    except Exception as e:
        print(f"[stocks.csv] Gagal: {e}")
    codes = list(dict.fromkeys(codes + FALLBACK_STOCKS))
    print(f"[Cadangan] {len(codes)} saham dari stocks.csv + daftar bawaan.")
    return codes, codes


# ─────────────────────────────────────────────
# 2. ANALISIS HARIAN
# ─────────────────────────────────────────────
def daily_dates(df):
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert(WIB)
    return idx.date


def session_date(data):
    """Tanggal bursa terakhir = tanggal terakhir yang paling banyak dimiliki."""
    last = [daily_dates(df)[-1] for df in data.values() if len(df)]
    return pd.Series(last).mode().max() if last else None


def analyze(df, sess):
    """Return (metrik, None) atau (None, alasan dibuang)."""
    df = df.dropna(subset=["Close"])
    if len(df) < 60:
        return None, "data < 60 hari"
    dates = daily_dates(df)
    if dates[-1] != sess:
        return None, "tidak ada transaksi di sesi terakhir (suspend?)"

    o, h, l, c, v = (df[k].astype(float) for k in ("Open", "High", "Low", "Close", "Volume"))
    if v.iloc[-1] <= 0:
        return None, "volume hari ini 0 (suspend?)"
    prev20 = slice(-21, -1)
    zero = int((v.iloc[prev20] <= 0).sum())
    if zero > MAX_ZERO_VOL_DAYS:
        return None, f"{zero} hari tanpa transaksi dlm 20 hari (suspend/FCA)"

    price = c.iloc[-1]
    if price < MIN_PRICE:
        return None, f"harga < Rp{MIN_PRICE}"
    avg_value = float((c.iloc[prev20] * v.iloc[prev20]).mean())
    today_value = float(price * v.iloc[-1])
    if avg_value < MIN_AVG_VALUE_IDR or today_value < MIN_TODAY_VALUE:
        return None, "tidak likuid"

    ret = (price / c.iloc[-2] - 1) * 100
    if ret <= 0:
        return None, "tidak naik"

    ma20 = c.rolling(20).mean().iloc[-1]
    ma50 = c.rolling(50).mean().iloc[-1]
    rsi = float(calc_rsi(c).iloc[-1])
    vol_ma = float(v.iloc[prev20].mean())
    vol_ratio = v.iloc[-1] / vol_ma if vol_ma > 0 else 0.0
    rng = h.iloc[-1] - l.iloc[-1]
    close_pos = (price - l.iloc[-1]) / rng if rng > 0 else 1.0

    m = {
        "price": float(price), "ret": float(ret), "ma20": float(ma20),
        "ma50": float(ma50), "rsi": rsi, "vol_ratio": float(vol_ratio),
        "close_pos": float(close_pos), "avg_value": avg_value,
        "today_value": today_value,
    }
    m["score"] = score(m)
    return m, None


def _clip(x):
    return max(0.0, min(1.0, x))


def score(m):
    """
    Skor 0–100. Tiap komponen bertingkat (tidak langsung mentok di 1 seperti
    radar lama), supaya saham teratas bisa dibedakan.
      Momentum     25%  kenaikan hari ini, penuh di +8%
      Akumulasi    25%  volume / rata-rata 20 hari, penuh di 4x
      Tren         20%  harga > MA20, harga > MA50, MA20 > MA50
      Close kuat   20%  posisi close dalam range hari ini (dekat high = bagus)
      Likuiditas   10%  nilai transaksi rata-rata, penuh di ±Rp95 M
    Dipotong 15% bila RSI > 80 (sudah jenuh beli).
    """
    mom   = _clip(m["ret"] / 8)
    acc   = _clip(math.log2(max(m["vol_ratio"], 1e-9)) / 2)
    trend = ((m["price"] > m["ma20"]) + (m["price"] > m["ma50"]) +
             (m["ma20"] > m["ma50"])) / 3
    cpos  = _clip(m["close_pos"])
    liq   = _clip(math.log10(max(m["avg_value"], 1) / MIN_AVG_VALUE_IDR) / 1.5)
    s = 100 * (0.25 * mom + 0.25 * acc + 0.20 * trend + 0.20 * cpos + 0.10 * liq)
    if m["rsi"] > 80:
        s *= 0.85
    return round(s, 1)


# ─────────────────────────────────────────────
# 3/4. SIMPAN PILIHAN & NILAI AKURASI
# ─────────────────────────────────────────────
ACC_COLS = ["date", "rank", "ticker", "score", "close", "next_date",
            "next_open", "next_high", "next_low", "next_close",
            "high_pct", "close_pct", "hit"]


def save_picks(picks, sess):
    os.makedirs(PICKS_DIR, exist_ok=True)
    path = os.path.join(PICKS_DIR, f"{sess}.csv")
    pd.DataFrame(picks)[["rank", "ticker", "score", "price", "ret", "vol_ratio",
                         "rsi", "avg_value"]].to_csv(path, index=False)
    return path


def evaluate_past(sess):
    """
    Nilai file pilihan yang belum dinilai dan sudah punya hari bursa berikutnya.
    Return DataFrame baris baru (bisa kosong).
    """
    if not os.path.isdir(PICKS_DIR):
        return pd.DataFrame(columns=ACC_COLS)
    done = set()
    if os.path.exists(ACCURACY_CSV):
        done = set(pd.read_csv(ACCURACY_CSV)["date"].astype(str))
    pending = sorted(f[:-4] for f in os.listdir(PICKS_DIR)
                     if f.endswith(".csv") and f[:-4] not in done and f[:-4] < str(sess))
    if not pending:
        return pd.DataFrame(columns=ACC_COLS)

    files = {d: pd.read_csv(os.path.join(PICKS_DIR, f"{d}.csv")) for d in pending}
    tickers = sorted({t + ".JK" for f in files.values() for t in f["ticker"]})
    data = download(tickers, "1d", "3mo")

    rows = []
    for d, picks in files.items():
        day = datetime.strptime(d, "%Y-%m-%d").date()
        for _, p in picks.iterrows():
            df = data.get(p["ticker"] + ".JK")
            if df is None or df.empty:
                continue
            df = df.dropna(subset=["Close"])
            dates = daily_dates(df)
            after = np.where(dates > day)[0]
            if not len(after):
                continue
            n = df.iloc[after[0]]
            hp = (n["High"] / p["price"] - 1) * 100
            cp = (n["Close"] / p["price"] - 1) * 100
            rows.append([d, int(p["rank"]), p["ticker"], p["score"], p["price"],
                         str(dates[after[0]]), n["Open"], n["High"], n["Low"],
                         n["Close"], round(hp, 2), round(cp, 2),
                         int(hp >= HIT_TARGET_PCT)])
    new = pd.DataFrame(rows, columns=ACC_COLS)
    if not new.empty:
        os.makedirs(DATA_DIR, exist_ok=True)
        header = not os.path.exists(ACCURACY_CSV)
        new.to_csv(ACCURACY_CSV, mode="a", header=header, index=False)
    return new


def accuracy_summary(new):
    """Ringkasan hasil pilihan terakhir yang baru dinilai + rata-rata 20 hari."""
    lines = []
    if not new.empty:
        last = new[new["date"] == new["date"].max()]
        top = last[last["rank"] <= TOP_SEND]
        if len(top):
            lines.append(
                f"📈 Hasil radar {last['date'].iloc[0]} (top {len(top)}): "
                f"{int(top['hit'].sum())}/{len(top)} sempat naik ≥{HIT_TARGET_PCT:g}%, "
                f"{int((top['close_pct'] > 0).sum())}/{len(top)} close naik, "
                f"rata-rata close {top['close_pct'].mean():+.1f}%")
    if os.path.exists(ACCURACY_CSV):
        acc = pd.read_csv(ACCURACY_CSV)
        acc = acc[acc["rank"] <= TOP_SEND]
        days = sorted(acc["date"].astype(str).unique())[-20:]
        acc = acc[acc["date"].astype(str).isin(days)]
        if len(days) >= 3:
            lines.append(f"📊 {len(days)} hari terakhir: hit rate "
                         f"{acc['hit'].mean():.0%}, rata-rata close "
                         f"{acc['close_pct'].mean():+.1f}%")
    return "\n".join(lines)


# ─────────────────────────────────────────────
# PESAN
# ─────────────────────────────────────────────
BULAN = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep",
         "Okt", "Nov", "Des"]


def tgl(d):
    return f"{d.day} {BULAN[d.month - 1]} {d.year}"


def rp(x):
    return f"{x:,.0f}".replace(",", ".")


def build_message(picks, sess, stats, acc_text):
    msg = f"📡 Radar Saham IDX — {tgl(sess)}\n"
    msg += (f"Discreen {stats['universe']} | dicek {stats['checked']} | "
            f"lolos {stats['passed']} | suspend/tidak aktif {stats['inactive']}\n")
    if stats.get("source") != "TradingView":
        msg += f"⚠️ Sumber daftar: {stats['source']} (cakupan terbatas)\n"
    msg += "\n"
    for p in picks[:TOP_SEND]:
        trend = "✓" if p["price"] > p["ma20"] else "✗"
        msg += (f"{p['rank']}. {p['ticker']}  Rp{rp(p['price'])} ({p['ret']:+.1f}%)  "
                f"⭐{p['score']:.0f}\n"
                f"   Vol x{p['vol_ratio']:.1f} | MA20 {trend} | RSI {p['rsi']:.0f} | "
                f"close {p['close_pos']:.0%} range | Rp{p['avg_value'] / 1e9:.0f} M/hari\n")
    rest = [p["ticker"] for p in picks[TOP_SEND:TOP_SAVE]]
    if rest:
        msg += f"\nCadangan 11–{TOP_SEND + len(rest)}: {', '.join(rest)}\n"
    if acc_text:
        msg += f"\n{acc_text}\n"
    return msg


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def main():
    now = datetime.now(WIB)
    exclude = load_exclude()

    universe, cand = tradingview_universe()
    source = "TradingView"
    if universe is None:
        universe, cand = fallback_universe()
        source = "stocks.csv (TradingView menolak)"
    cand = [c for c in cand if c not in exclude]

    # BBCA selalu ikut sebagai patokan tanggal sesi
    data = download(list(dict.fromkeys(cand + ["BBCA.JK"])), "1d", "6mo")
    sess = session_date(data)
    if sess is None:
        print("Tidak ada data harian.")
        return 1
    print(f"Sesi bursa terakhir: {sess} | data harian {len(data)} saham")
    if not FORCE_RUN:
        if sess != now.date():
            print(f"Hari ini ({now:%d/%m}) bukan hari bursa / data belum ada. Skip.")
            return 0
        if (now.hour, now.minute) < READY_AFTER:
            print(f"{now:%H:%M} WIB: bursa belum tutup, data belum final. Skip.")
            return 0
        if os.path.exists(os.path.join(PICKS_DIR, f"{sess}.csv")):
            print(f"Radar {sess} sudah dikirim sebelumnya. Skip.")
            return 0

    picks, reasons = [], {}
    for code in cand:
        df = data.get(code)
        if df is None:
            reasons[code] = "tanpa data Yahoo"
            continue
        m, why = analyze(df, sess)
        if m is None:
            reasons[code] = why
            continue
        m["ticker"] = code.replace(".JK", "")
        picks.append(m)

    picks.sort(key=lambda x: x["score"], reverse=True)
    picks = picks[:TOP_SAVE]
    for i, p in enumerate(picks, 1):
        p["rank"] = i

    inactive = sum(1 for r in reasons.values()
                   if "suspend" in r or "tanpa data" in r)
    summary = pd.Series(list(reasons.values())).value_counts()
    print("Alasan dibuang:")
    for r, n in summary.items():
        print(f"  {n:4d}  {r}")
    for code, r in sorted(reasons.items()):
        if "suspend" in r:
            print(f"  [SUSPEND?] {code}: {r}")

    stats = {"universe": len(universe), "checked": len(cand),
             "passed": len(picks), "inactive": inactive, "source": source}

    acc_new = evaluate_past(sess)
    acc_text = accuracy_summary(acc_new)

    if not picks:
        print(f"[{sess}] Tidak ada saham yang lolos.")
        return 0
    path = save_picks(picks, sess)
    print(f"Disimpan: {os.path.relpath(path, HERE)}")

    msg = build_message(picks, sess, stats, acc_text)
    print(msg)
    return 0 if send_telegram(msg) else 1


if __name__ == "__main__":
    sys.exit(main())
