# ============================================================
# RADAR SAHAM IDX — MA20 ALERT (15 menit) → TELEGRAM
# Dijalankan GitHub Actions tiap 15 menit di jam bursa.
# ============================================================
import os
import sys
import time
from datetime import datetime, timedelta

import pandas as pd
import pytz
import requests
import yfinance as yf

TOKEN   = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
DRY_RUN   = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
FORCE_RUN = os.environ.get("FORCE_RUN", "").lower() in ("1", "true", "yes")

WIB = pytz.timezone("Asia/Jakarta")

# ─────────────────────────────────────────────
# SETTINGS
# ─────────────────────────────────────────────
MA_WINDOW         = 20
MIN_PRICE         = 50
MIN_AVG_VALUE_IDR = 5_000_000_000   # rata-rata nilai transaksi harian minimal
MAX_CANDIDATES    = 10
MIN_SCORE         = 3.0             # skor minimal supaya dikirim ke Telegram
INTERVAL          = "15m"
PERIOD            = "5d"
BAR_MINUTES       = 15
SKIP_HOURS_WIB    = {13}
MARKET_OPEN       = (9, 0)
MARKET_CLOSE      = (16, 15)
BATCH_SIZE        = 80

PRE_MAX_BELOW     = 0.98
PRE_MIN_BELOW     = 0.92
PRE_VOL_MIN       = 1.5
PRE_RSI_MIN       = 45
PRE_RSI_MAX       = 65

BRK_ABOVE         = 1.003
BRK_PREV          = 1.00
BRK_VOL_MIN       = 2.0
BRK_RSI_MIN       = 52
BRK_RSI_MAX       = 75

# ── Filter suspend / tidak aktif diperdagangkan ──
# Saham yang disuspend tidak punya bar baru, atau barnya volume 0 & harga datar.
# Saham papan pemantauan khusus (FCA) hanya sesekali bertransaksi.
MAX_DATA_DELAY_MIN   = 60    # bar terakhir maksimal selambat ini (Yahoo delay ±15m)
MIN_TODAY_BARS       = 3     # minimal jumlah bar hari ini
MIN_ACTIVE_BAR_RATIO = 0.7   # minimal 70% bar hari ini ada transaksi
MAX_ZERO_VOL_DAYS    = 1     # maks hari tanpa transaksi dalam 20 hari terakhir

PRIORITY_STOCKS = {
    "WIIM", "MDKA", "GTSI", "MSIN",
    "EXCL", "ANTM", "MAPA", "BREN",
}

FALLBACK_STOCKS = [
    "BBCA.JK","BBRI.JK","BMRI.JK","BBNI.JK","TLKM.JK",
    "ASII.JK","ICBP.JK","INDF.JK","UNVR.JK","PGAS.JK",
    "ADRO.JK","PTBA.JK","ANTM.JK","MDKA.JK","TINS.JK",
    "EXCL.JK","ISAT.JK","KLBF.JK","CPIN.JK","JPFA.JK",
    "SMGR.JK","INTP.JK","BSDE.JK","CTRA.JK","PWON.JK",
    "AKRA.JK","TPIA.JK","BRPT.JK","MIKA.JK","HEAL.JK",
    "AMRT.JK","ACES.JK","MYOR.JK","AALI.JK","LSIP.JK",
    "INKP.JK","TKIM.JK","TBIG.JK","TOWR.JK","ESSA.JK",
    "BRIS.JK","BTPS.JK","SIDO.JK","EMTK.JK","FILM.JK",
    "BBKP.JK","NISP.JK","BNGA.JK","BJTM.JK","BJBR.JK",
    "PNBN.JK","AGRO.JK","PTPP.JK","ADHI.JK","NRCA.JK",
    "TOTL.JK","JKON.JK","WTON.JK","JSMR.JK","BIRD.JK",
    "GIAA.JK","RALS.JK","LPPF.JK","MAPI.JK","MIDI.JK",
    "DMAS.JK","SSIA.JK","KIJA.JK","BEST.JK","DILD.JK",
    "APLN.JK","SMRA.JK","LPKR.JK","MTEL.JK","PGEO.JK",
    "KPIG.JK","FAST.JK","MSIN.JK","MPPA.JK","BBTN.JK",
    "WIFI.JK","PACK.JK","BBYB.JK","ARTO.JK","BREN.JK",
    "CUAN.JK","AMMN.JK","MBMA.JK","NCKL.JK","MPMX.JK",
    "MAPA.JK","HRUM.JK","ITMG.JK","BYAN.JK","DEWA.JK",
    "MBSS.JK","GGRM.JK","HMSP.JK","WIIM.JK","PYFA.JK",
    "TSPC.JK","SCMA.JK","MNCN.JK","BMTR.JK","SRTG.JK",
    "MLPL.JK","MEDC.JK","INCO.JK","TOBA.JK","ABMM.JK",
    "GTSI.JK","MARK.JK","KBLV.JK","KAEF.JK","DLTA.JK",
    "MLBI.JK","SKBM.JK","ULTJ.JK","CLEO.JK",
]

HERE = os.path.dirname(os.path.abspath(__file__))


# ─────────────────────────────────────────────
# DAFTAR SAHAM
# ─────────────────────────────────────────────
def _norm(code):
    code = str(code).strip().upper()
    if not code or code.startswith("#"):
        return None
    return code if code.endswith(".JK") else code + ".JK"


def load_exclude():
    """Daftar saham yang dikecualikan manual (exclude.txt + env EXCLUDE_STOCKS)."""
    codes = set()
    path = os.path.join(HERE, "exclude.txt")
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                c = _norm(line.split("#")[0])
                if c:
                    codes.add(c)
    for c in os.environ.get("EXCLUDE_STOCKS", "").replace(";", ",").split(","):
        c = _norm(c)
        if c:
            codes.add(c)
    return codes


def get_all_idx_stocks():
    try:
        url  = "https://www.idx.co.id/primary/StockData/GetSecuritiesStock"
        resp = requests.get(url,
            params={"start": 0, "length": 9999, "s": "Kode", "d": "asc"},
            headers={"X-Requested-With": "XMLHttpRequest", "User-Agent": "Mozilla/5.0"},
            timeout=20)
        resp.raise_for_status()
        stocks = []
        for item in resp.json().get("data", []):
            if not item.get("Kode"):
                continue
            # Lewati papan pemantauan khusus (FCA): likuiditas semu
            if any("pemantauan" in str(v).lower() for v in item.values()):
                continue
            stocks.append(item["Kode"].strip() + ".JK")
        if len(stocks) > 100:
            print(f"[IDX API] {len(stocks)} saham.")
            return stocks
    except Exception as e:
        print(f"[IDX API] Gagal: {e}")

    try:
        stocks = [s for s in (_norm(x) for x in
                  pd.read_csv(os.path.join(HERE, "stocks.csv"), header=None)[0]) if s]
        if len(stocks) > 10:
            print(f"[stocks.csv] {len(stocks)} saham.")
            return stocks
    except Exception as e:
        print(f"[stocks.csv] Gagal: {e}")

    print(f"[Fallback] {len(FALLBACK_STOCKS)} saham hardcoded.")
    return FALLBACK_STOCKS


# ─────────────────────────────────────────────
# INDIKATOR
# ─────────────────────────────────────────────
def calc_rsi(series, window=14):
    # RSI Wilder (sama dengan TradingView / aplikasi sekuritas)
    delta = series.diff()
    gain  = delta.clip(lower=0).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    loss  = (-delta.clip(upper=0)).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    rs    = gain / loss.replace(0, float("nan"))
    rsi   = 100 - (100 / (1 + rs))
    return rsi.where(loss != 0, 100.0)


def calc_macd(series, fast=12, slow=26, signal=9):
    ema_fast    = series.ewm(span=fast, adjust=False).mean()
    ema_slow    = series.ewm(span=slow, adjust=False).mean()
    macd_line   = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    return macd_line, signal_line, macd_line - signal_line


# ─────────────────────────────────────────────
# UNDUH DATA (batch, jauh lebih cepat & jarang diblokir)
# ─────────────────────────────────────────────
def _split_batch(raw, tickers):
    out = {}
    if raw is None or raw.empty:
        return out
    if isinstance(raw.columns, pd.MultiIndex):
        level0 = set(raw.columns.get_level_values(0))
        for t in tickers:
            if t in level0:
                df = raw[t].dropna(how="all")
                if not df.empty:
                    out[t] = df
    elif len(tickers) == 1:
        out[tickers[0]] = raw.dropna(how="all")
    return out


def download(tickers, interval, period):
    result = {}
    for i in range(0, len(tickers), BATCH_SIZE):
        chunk = tickers[i:i + BATCH_SIZE]
        for attempt in range(3):
            try:
                raw = yf.download(chunk, interval=interval, period=period,
                                  group_by="ticker", auto_adjust=True,
                                  threads=True, progress=False)
                result.update(_split_batch(raw, chunk))
                break
            except Exception as e:
                print(f"[download] batch {i // BATCH_SIZE + 1} gagal ({e}), coba lagi")
                time.sleep(3 * (attempt + 1))
        time.sleep(1)
    return result


def to_wib(df):
    df = df.copy()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert(WIB)
    return df


# ─────────────────────────────────────────────
# FILTER: SAHAM AKTIF (bukan suspend / FCA / data basi)
# ─────────────────────────────────────────────
def check_intraday_active(df, now):
    """
    df  : data 15m (index WIB). now: waktu sekarang (WIB).
    Return (ok, alasan, df_tanpa_bar_berjalan).
    """
    if df is None or df.empty:
        return False, "tanpa data", df
    df = df.dropna(subset=["Close"])
    # Buang bar yang belum selesai: volumenya masih parsial
    if len(df) and df.index[-1] + timedelta(minutes=BAR_MINUTES) > now:
        df = df.iloc[:-1]
    if df.empty:
        return False, "tanpa data", df

    today = df[df.index.date == now.date()]
    if today.empty:
        return False, "tidak ada transaksi hari ini (suspend?)", df

    last_end = df.index[-1] + timedelta(minutes=BAR_MINUTES)
    if (now - last_end) > timedelta(minutes=MAX_DATA_DELAY_MIN):
        return False, "data basi (suspend?)", df

    if len(today) < MIN_TODAY_BARS:
        return False, "bar hari ini terlalu sedikit", df

    # Abaikan jeda istirahat siang (11:30–13:30) saat menghitung keaktifan
    mins = today.index.hour * 60 + today.index.minute
    session = today[(mins < 11 * 60 + 30) | (mins >= 13 * 60 + 30)]
    active = (session["Volume"] > 0).mean() if len(session) else 0.0
    if active < MIN_ACTIVE_BAR_RATIO:
        return False, f"jarang transaksi ({active:.0%} bar aktif)", df

    if today["High"].max() <= today["Low"].min():
        return False, "harga datar sepanjang hari", df

    # Bar sinyal (terakhir) harus benar-benar ada transaksi
    if df["Volume"].iloc[-1] <= 0:
        return False, "bar terakhir tanpa volume", df

    return True, "", df


def check_daily(daily, now):
    """
    Cek data harian: masih diperdagangkan, tidak baru lepas suspend,
    cukup likuid, dan tren tidak bearish.
    Return dict (ok, reason, trend_label, trend_score, avg_value).
    """
    res = {"ok": False, "reason": "", "trend": "Unknown", "score": 0, "avg_value": 0.0}
    if daily is None or daily.empty:
        res["reason"] = "tanpa data harian"
        return res
    daily = daily.dropna(subset=["Close"])
    if len(daily) < 50:
        res["reason"] = "data harian < 50 hari"
        return res

    last20 = daily.iloc[-21:-1]   # 20 hari sebelum hari ini
    zero_days = int((last20["Volume"] <= 0).sum())
    flat_days = int((last20["High"] <= last20["Low"]).sum())
    if zero_days > MAX_ZERO_VOL_DAYS or flat_days > MAX_ZERO_VOL_DAYS + 2:
        res["reason"] = f"{zero_days} hari tanpa transaksi dlm 20 hari (suspend/FCA)"
        return res

    avg_value = float((last20["Close"] * last20["Volume"]).mean())
    res["avg_value"] = avg_value
    if avg_value < MIN_AVG_VALUE_IDR:
        res["reason"] = f"tidak likuid (Rp{avg_value/1e9:.1f} M/hari)"
        return res

    close = daily["Close"]
    ma20  = close.rolling(20).mean()
    ma50  = close.rolling(50).mean()
    _, _, hist = calc_macd(close)

    price = float(close.iloc[-1])
    score = 0
    score += 1 if price > ma20.iloc[-1] else -1
    score += 1 if price > ma50.iloc[-1] else -1
    score += 1 if ma20.iloc[-1] > ma50.iloc[-1] else -1
    score += 1 if hist.iloc[-1] > hist.iloc[-2] else -1
    res["score"] = score

    if score >= 2:
        res["trend"] = "Bullish"
    elif score >= 0:
        res["trend"] = "Sideways"
    else:
        res["trend"] = "Bearish"
        res["reason"] = f"tren harian bearish (skor {score:+d})"
        return res

    res["ok"] = True
    return res


# ─────────────────────────────────────────────
# SINYAL 15 MENIT
# ─────────────────────────────────────────────
def detect_signal(df):
    """df: data 15m yang sudah lolos check_intraday_active. Return dict / None."""
    if len(df) < MA_WINDOW + 15:
        return None
    close = df["Close"]
    vol   = df["Volume"]
    ma20  = close.rolling(MA_WINDOW).mean()
    # rata-rata volume dari bar SEBELUMNYA, supaya lonjakan tidak menaikkan pembaginya
    vol_ma = vol.rolling(MA_WINDOW).mean().shift(1)
    rsi   = calc_rsi(close)

    price_now, price_prev = float(close.iloc[-1]), float(close.iloc[-2])
    open_now   = float(df["Open"].iloc[-1])
    ma_now, ma_prev = float(ma20.iloc[-1]), float(ma20.iloc[-2])
    ma_5ago    = float(ma20.iloc[-6])
    vol_now    = float(vol.iloc[-1])
    vol_ma_now = float(vol_ma.iloc[-1])
    rsi_now, rsi_prev = float(rsi.iloc[-1]), float(rsi.iloc[-2])

    if any(pd.isna(x) for x in (ma_now, ma_prev, ma_5ago, rsi_now, rsi_prev, vol_ma_now)):
        return None
    if vol_ma_now <= 0 or price_now < MIN_PRICE:
        return None

    vol_ratio = vol_now / vol_ma_now
    ratio_now = price_now / ma_now
    ma_slope  = (ma_now / ma_5ago - 1) * 100
    signal    = None

    if (PRE_MIN_BELOW <= ratio_now <= PRE_MAX_BELOW and
            vol_ratio >= PRE_VOL_MIN and
            PRE_RSI_MIN <= rsi_now <= PRE_RSI_MAX and
            rsi_now > rsi_prev and
            price_now > open_now):               # candle hijau
        signal = "Pre-Breakout"
    elif (price_prev < ma_prev * BRK_PREV and
            price_now > ma_now * BRK_ABOVE and
            vol_ratio >= BRK_VOL_MIN and
            BRK_RSI_MIN <= rsi_now <= BRK_RSI_MAX and
            price_now > open_now and
            ma_slope > -0.5):                    # MA20 tidak sedang turun tajam
        signal = "Breakout"

    if not signal:
        return None
    return {
        "signal":    signal,
        "price":     round(price_now),
        "ma20":      round(ma_now),
        "gap":       round((ratio_now - 1) * 100, 2),
        "rsi":       round(rsi_now, 1),
        "vol_ratio": round(vol_ratio, 2),
        "ma_slope":  round(ma_slope, 2),
    }


def score_candidate(c):
    """Skor sederhana untuk mengurutkan: volume, tren harian, jenis sinyal."""
    s  = min(c["vol_ratio"], 5.0)                 # volume (maks 5 poin)
    s += c["trend_score"] * 0.75                  # tren harian -0..+3
    s += 1.0 if c["signal"] == "Breakout" else 0.0
    s += 0.5 if c["ma_slope"] > 0 else 0.0
    if c["avg_value"] >= 20_000_000_000:          # likuid besar
        s += 0.5
    return round(s, 2)


# ─────────────────────────────────────────────
# PESAN TELEGRAM
# ─────────────────────────────────────────────
SIGNAL_ICON = {"Pre-Breakout": "⚡", "Breakout": "✅"}
TREND_ICON  = {"Bullish": "🟢", "Sideways": "🟡", "Unknown": "⚪"}


def _fmt(c):
    t_icon = TREND_ICON.get(c["trend"], "⚪")
    return (
        f"{SIGNAL_ICON.get(c['signal'], '•')} {c['stock']} — {c['signal']}  "
        f"{t_icon}{c['trend']}  ⭐{c['score']}\n"
        f"   Rp{c['price']:,}  |  MA20: Rp{c['ma20']:,}  |  {c['gap']:+.2f}%\n"
        f"   RSI: {c['rsi']}  |  Vol: x{c['vol_ratio']}  |  "
        f"Nilai: Rp{c['avg_value']/1e9:.0f} M/hari\n\n"
    ).replace(",", ".")


def build_message(priority, regular, now, stats):
    now_str = now.strftime("%d/%m %H:%M WIB")
    shown_regular = regular[:MAX_CANDIDATES]
    total = len(priority) + len(shown_regular)

    msg  = f"📡 MA20 Alert ({now_str})\n"
    msg += f"Sinyal: {total} saham"
    msg += "  🔥 Jam terbaik\n" if now.hour == 14 else "\n"
    msg += (f"Discreen {stats['screened']} | aktif {stats['active']} | "
            f"dibuang suspend/basi {stats['inactive']}\n\n")

    if priority:
        msg += "⭐ PRIORITY\n" + "─" * 24 + "\n"
        msg += "".join(_fmt(c) for c in priority)
    if shown_regular:
        if priority:
            msg += "─" * 24 + "\n"
        msg += "".join(_fmt(c) for c in shown_regular)
    if len(regular) > MAX_CANDIDATES:
        rest = [c["stock"] for c in regular[MAX_CANDIDATES:]]
        msg += f"Lainnya ({len(rest)}): {', '.join(rest)}\n"
    return msg


def send_telegram(message):
    if DRY_RUN or not TOKEN or not CHAT_ID:
        print("[Telegram] DRY_RUN / token kosong — pesan tidak dikirim.")
        return True
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          data={"chat_id": CHAT_ID, "text": message}, timeout=15)
        if r.status_code != 200:
            print(f"[Telegram] Gagal {r.status_code}: {r.text[:300]}")
            return False
        return True
    except Exception as e:
        print(f"[Telegram] Gagal: {e}")
        return False


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def market_open(now):
    if now.weekday() >= 5:
        return False
    hm = (now.hour, now.minute)
    return MARKET_OPEN <= hm <= MARKET_CLOSE


def main():
    now = datetime.now(WIB)
    if not FORCE_RUN:
        if not market_open(now):
            print(f"[{now:%a %H:%M WIB}] Di luar jam bursa, skip.")
            return 0
        if now.hour in SKIP_HOURS_WIB:
            print(f"[{now:%H:%M WIB}] Skip jam {now.hour}:00.")
            return 0

    exclude = load_exclude()
    stocks  = [s for s in dict.fromkeys(get_all_idx_stocks()) if s not in exclude]
    print(f"Total akan discreen: {len(stocks)} saham (dikecualikan manual: {len(exclude)})")

    intraday = download(stocks, INTERVAL, PERIOD)
    print(f"Data 15m didapat: {len(intraday)} saham")

    inactive, signals, near = {}, {}, []
    for stock, df in intraday.items():
        try:
            ok, reason, df = check_intraday_active(to_wib(df), now)
            if not ok:
                inactive[stock] = reason
                continue
            sig = detect_signal(df)
            if sig:
                signals[stock] = sig
            elif len(df) > MA_WINDOW + 1:
                vm = df["Volume"].iloc[-MA_WINDOW - 1:-1].mean()
                ma = df["Close"].iloc[-MA_WINDOW:].mean()
                if vm > 0:
                    near.append((float(df["Volume"].iloc[-1] / vm), stock,
                                 float(df["Close"].iloc[-1] / ma - 1) * 100,
                                 float(calc_rsi(df["Close"]).iloc[-1])))
        except Exception as e:
            print(f"Error {stock}: {e}")
    active_n = len(intraday) - len(inactive)
    print(f"Aktif: {active_n} | dibuang (suspend/basi/jarang transaksi): {len(inactive)}")
    for s, r in sorted(inactive.items()):
        print(f"  [TIDAK AKTIF] {s}: {r}")
    print("Volume tertinggi tanpa sinyal (rasio vol, jarak MA20, RSI):")
    for vr, s, gap, r in sorted(near, reverse=True)[:8]:
        print(f"  {s:8s} vol x{vr:.1f}  MA20 {gap:+.1f}%  RSI {r:.0f}")
    print(f"Sinyal 15m awal: {len(signals)} saham")

    # Cek harian hanya untuk saham bersinyal
    daily = download(list(signals), "1d", "6mo") if signals else {}
    priority, regular, dropped = [], [], {}
    for stock, sig in signals.items():
        d = check_daily(daily.get(stock), now)
        if not d["ok"]:
            dropped[stock] = d["reason"]
            continue
        c = dict(sig, stock=stock.replace(".JK", ""), trend=d["trend"],
                 trend_score=d["score"], avg_value=d["avg_value"])
        c["score"] = score_candidate(c)
        if c["stock"] in PRIORITY_STOCKS:
            priority.append(c)
        elif c["score"] >= MIN_SCORE:
            regular.append(c)
        else:
            dropped[stock] = f"skor rendah ({c['score']})"

    for s, r in sorted(dropped.items()):
        print(f"  [SKIP] {s}: {r}")

    priority.sort(key=lambda x: x["score"], reverse=True)
    regular.sort(key=lambda x: x["score"], reverse=True)

    if not priority and not regular:
        print(f"[{now:%d/%m %H:%M WIB}] Tidak ada sinyal.")
        return 0

    stats = {"screened": len(stocks), "active": active_n, "inactive": len(inactive)}
    message = build_message(priority, regular, now, stats)
    print(message)
    return 0 if send_telegram(message) else 1


if __name__ == "__main__":
    sys.exit(main())
