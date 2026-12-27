#!/usr/bin/env python3
"""
Автономный Telegram-бот сигналов для GitHub Actions (24/7, без телефона).
- Безлимитные сигналы в день (0 = без лимита, плавная подача по 2 сигнала за проверку, сброс счётчика в 00:00 Ташкент UTC+5)
- Анализ 19+ стратегий (тренд, импульс, уровни, Volume Profile POC, стакан крипто)
- Автоматические ответы о достижении TP1 / TP2 / TP3 / SL
- Состояние сохраняется в bot_state.json
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

STATE_FILE = Path("bot_state.json")
UA = "Mozilla/5.0 (compatible; TradingAnalystBot/1.0)"

TIMEFRAME_MAP = {
    "M5": {"yahoo": "5m", "range": "5d", "bybit": "5", "okx": "5m", "htf": "M15"},
    "M15": {"yahoo": "15m", "range": "10d", "bybit": "15", "okx": "15m", "htf": "H1"},
    "H1": {"yahoo": "60m", "range": "30d", "bybit": "60", "okx": "1H", "htf": "H4"},
    "H4": {"yahoo": "60m", "range": "60d", "bybit": "240", "okx": "4H", "htf": "D1"},
    "D1": {"yahoo": "1d", "range": "1y", "bybit": "D", "okx": "1D", "htf": "D1"},
}

COOLDOWN_MIN = {"M5": 35, "M15": 60, "H1": 90, "H4": 180, "D1": 360}


@dataclass
class Candle:
    ts: int
    o: float
    h: float
    l: float
    c: float
    v: float


def digits_for(symbol: str) -> int:
    s = symbol.upper()
    if "JPY" in s:
        return 3
    if s in ("DOGEUSD", "XRPUSD", "ADAUSD") or s.startswith(("DOGE", "XRP", "ADA")):
        return 4
    if s in ("XAUUSD", "GOLD", "BTCUSD", "ETHUSD", "SOLUSD", "BNBUSD", "LTCUSD") or s.endswith("USDT"):
        return 2
    if "XAG" in s:
        return 3
    return 5


def is_crypto(symbol: str) -> bool:
    s = symbol.upper()
    return s in ("BTCUSD", "ETHUSD", "SOLUSD", "BNBUSD", "XRPUSD", "DOGEUSD", "LTCUSD", "ADAUSD") or s.endswith("USDT")


def is_forex_market_closed_utc(now_utc: Optional[datetime] = None) -> bool:
    """Forex / металлы закрыты с пятницы 22:00 UTC до воскресенья 22:00 UTC (сб 03:00 – пн 03:00 Ташкент)."""
    dt = now_utc or datetime.now(timezone.utc)
    wd = dt.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    hr = dt.hour
    return (wd == 4 and hr >= 22) or wd == 5 or (wd == 6 and hr < 22)


def to_usdt(symbol: str) -> str:
    s = symbol.upper()
    if s.endswith("USDT"):
        return s
    if s.endswith("USD"):
        return s[:-3] + "USDT"
    return s + "USDT"


def yahoo_ticker(symbol: str) -> str:
    s = symbol.upper()
    if s in ("XAUUSD", "GOLD"):
        return "GC=F"
    if s in ("XAGUSD", "SILVER"):
        return "SI=F"
    if is_crypto(s):
        return s.replace("USDT", "-USD").replace("USD", "-USD") if "-USD" not in s else s
    return f"{s}=X"


# ---------- Market Data Fetchers ----------

def fetch_gold_spot() -> Optional[float]:
    try:
        r = requests.get("https://api.gold-api.com/price/XAU", headers={"User-Agent": UA}, timeout=8)
        if r.ok:
            p = float(r.json().get("price", 0))
            if 1000 < p < 10000:
                return p
    except Exception:
        pass
    try:
        r = requests.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/XAUUSD=X?interval=1m&range=1d",
            headers={"User-Agent": UA},
            timeout=8,
        )
        if r.ok:
            meta = r.json()["chart"]["result"][0]["meta"]
            p = float(meta.get("regularMarketPrice", 0))
            if 1000 < p < 10000:
                return p
    except Exception:
        pass
    return None


def fetch_bybit_candles(symbol: str, tf: str, limit: int = 120) -> List[Candle]:
    pair = to_usdt(symbol)
    iv = TIMEFRAME_MAP[tf]["bybit"]
    r = requests.get(
        "https://api.bybit.com/v5/market/kline",
        params={"category": "linear", "symbol": pair, "interval": iv, "limit": limit},
        headers={"User-Agent": UA},
        timeout=9,
    )
    r.raise_for_status()
    rows = r.json().get("result", {}).get("list", [])
    rows.reverse()
    out: List[Candle] = []
    for row in rows:
        out.append(Candle(int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])))
    return out


def fetch_okx_candles(symbol: str, tf: str, limit: int = 120) -> List[Candle]:
    base = to_usdt(symbol)[:-4]
    inst = f"{base}-USDT"
    bar = TIMEFRAME_MAP[tf]["okx"]
    r = requests.get(
        "https://www.okx.com/api/v5/market/candles",
        params={"instId": inst, "bar": bar, "limit": limit},
        headers={"User-Agent": UA},
        timeout=9,
    )
    r.raise_for_status()
    rows = r.json().get("data", [])
    rows.reverse()
    out: List[Candle] = []
    for row in rows:
        out.append(Candle(int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])))
    return out


def fetch_yahoo_candles(symbol: str, tf: str) -> Tuple[List[Candle], float]:
    tk = yahoo_ticker(symbol)
    cfg = TIMEFRAME_MAP[tf]
    r = requests.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{tk}",
        params={"interval": cfg["yahoo"], "range": cfg["range"]},
        headers={"User-Agent": UA},
        timeout=10,
    )
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    ts_list = res.get("timestamp", []) or []
    quote = res["indicators"]["quote"][0]
    opens = quote.get("open", [])
    highs = quote.get("high", [])
    lows = quote.get("low", [])
    closes = quote.get("close", [])
    vols = quote.get("volume", []) or []

    candles: List[Candle] = []
    for i, ts in enumerate(ts_list):
        if i >= len(closes) or closes[i] is None or opens[i] is None or highs[i] is None or lows[i] is None:
            continue
        v = float(vols[i]) if i < len(vols) and vols[i] is not None else 0.0
        candles.append(Candle(int(ts) * 1000, float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i]), v))

    # Агрегируем H1 -> H4 при необходимости
    if tf == "H4" and len(candles) >= 20:
        agg: List[Candle] = []
        chunk: List[Candle] = []
        for c in candles:
            chunk.append(c)
            if len(chunk) == 4:
                agg.append(Candle(
                    chunk[0].ts,
                    chunk[0].o,
                    max(x.h for x in chunk),
                    min(x.l for x in chunk),
                    chunk[-1].c,
                    sum(x.v for x in chunk),
                ))
                chunk = []
        candles = agg

    live_price = candles[-1].c if candles else 0.0
    if symbol.upper() in ("XAUUSD", "GOLD") and candles:
        spot = fetch_gold_spot()
        if spot is not None:
            shift = spot - candles[-1].c
            candles = [Candle(c.ts, c.o + shift, c.h + shift, c.l + shift, c.c + shift, c.v) for c in candles]
            live_price = spot
    return candles, live_price


def fetch_orderbook_imbalance(symbol: str) -> float:
    """Возвращает -1..+1: положительное = перевес покупателей в стакане."""
    if not is_crypto(symbol):
        return 0.0
    pair = to_usdt(symbol)
    try:
        r = requests.get(
            "https://api.bybit.com/v5/market/orderbook",
            params={"category": "linear", "symbol": pair, "limit": 25},
            headers={"User-Agent": UA},
            timeout=6,
        )
        if r.ok:
            res = r.json().get("result", {})
            bids = sum(float(x[1]) for x in res.get("b", []))
            asks = sum(float(x[1]) for x in res.get("a", []))
            if bids + asks > 0:
                return (bids - asks) / (bids + asks)
    except Exception:
        pass
    return 0.0


def fetch_bundle(symbol: str, tf: str) -> Tuple[List[Candle], float, str]:
    if is_crypto(symbol):
        for name, fn in (("Bybit", fetch_bybit_candles), ("OKX", fetch_okx_candles)):
            try:
                cs = fn(symbol, tf, 120)
                if len(cs) >= 55:
                    return cs, cs[-1].c, name
            except Exception:
                continue
    cs, price = fetch_yahoo_candles(symbol, tf)
    src = "MT5 Spot Sync" if symbol.upper() in ("XAUUSD", "GOLD") else "Yahoo Live"
    return cs, price, src


# ---------- Indicators ----------

def ema(vals: List[float], period: int) -> List[float]:
    if not vals:
        return []
    k = 2.0 / (period + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def wma(vals: List[float], period: int) -> float:
    if len(vals) < period:
        return vals[-1]
    sub = vals[-period:]
    w_sum = period * (period + 1) / 2.0
    return sum(sub[i] * (i + 1) for i in range(period)) / w_sum


def hull_ma(vals: List[float], period: int = 16) -> float:
    if len(vals) < period + 5:
        return vals[-1]
    half = max(2, period // 2)
    sqrt_p = max(2, int(math.sqrt(period)))
    series = []
    for i in range(len(vals) - sqrt_p, len(vals)):
        sub = vals[: i + 1]
        series.append(2 * wma(sub, half) - wma(sub, period))
    return wma(series, sqrt_p)


def rsi(vals: List[float], period: int = 14) -> float:
    if len(vals) <= period:
        return 50.0
    gains, losses = 0.0, 0.0
    for i in range(len(vals) - period, len(vals)):
        d = vals[i] - vals[i - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - (100.0 / (1.0 + rs))


def atr(cs: List[Candle], period: int = 14) -> float:
    if len(cs) < period + 1:
        return max(abs(cs[-1].h - cs[-1].l), 1e-6)
    trs = []
    for i in range(1, len(cs)):
        tr = max(cs[i].h - cs[i].l, abs(cs[i].h - cs[i - 1].c), abs(cs[i].l - cs[i - 1].c))
        trs.append(tr)
    return sum(trs[-period:]) / period


def macd_hist(vals: List[float]) -> Tuple[float, float]:
    e12 = ema(vals, 12)
    e26 = ema(vals, 26)
    line = [a - b for a, b in zip(e12, e26)]
    sig = ema(line, 9)
    return line[-1] - sig[-1], line[-2] - sig[-2] if len(line) >= 2 else 0.0


def adx_di(cs: List[Candle], period: int = 14) -> Tuple[float, float, float]:
    if len(cs) < period + 2:
        return 20.0, 20.0, 20.0
    plus_dm, minus_dm, trs = [], [], []
    for i in range(len(cs) - period, len(cs)):
        up = cs[i].h - cs[i - 1].h
        dn = cs[i - 1].l - cs[i].l
        plus_dm.append(up if up > dn and up > 0 else 0.0)
        minus_dm.append(dn if dn > up and dn > 0 else 0.0)
        trs.append(max(cs[i].h - cs[i].l, abs(cs[i].h - cs[i - 1].c), abs(cs[i].l - cs[i - 1].c)))
    tr_sum = sum(trs) or 1e-9
    pdi = 100.0 * sum(plus_dm) / tr_sum
    mdi = 100.0 * sum(minus_dm) / tr_sum
    dx = 100.0 * abs(pdi - mdi) / max(pdi + mdi, 1e-9)
    return dx, pdi, mdi


def cci(cs: List[Candle], period: int = 20) -> float:
    sub = cs[-period:]
    tps = [(x.h + x.l + x.c) / 3.0 for x in sub]
    sma = sum(tps) / len(tps)
    mad = sum(abs(x - sma) for x in tps) / len(tps) or 1e-9
    return (tps[-1] - sma) / (0.015 * mad)


def williams_r(cs: List[Candle], period: int = 14) -> float:
    sub = cs[-period:]
    hh = max(x.h for x in sub)
    ll = min(x.l for x in sub)
    return -100.0 * (hh - sub[-1].c) / max(hh - ll, 1e-9)


def choppiness(cs: List[Candle], period: int = 14) -> float:
    if len(cs) < period + 1:
        return 50.0
    sub = cs[-period:]
    tr_sum = sum(
        max(cs[i].h - cs[i].l, abs(cs[i].h - cs[i - 1].c), abs(cs[i].l - cs[i - 1].c))
        for i in range(len(cs) - period, len(cs))
    )
    rng = max(max(x.h for x in sub) - min(x.l for x in sub), 1e-9)
    return 100.0 * math.log10(max(tr_sum / rng, 1e-9)) / math.log10(period)


def volume_profile_poc(cs: List[Candle], bins: int = 24) -> float:
    sub = cs[-60:]
    lo = min(x.l for x in sub)
    hi = max(x.h for x in sub)
    step = (hi - lo) / bins
    if step <= 0:
        return sub[-1].c
    weights = [0.0] * bins
    for c in sub:
        tp = (c.h + c.l + c.c) / 3.0
        idx = min(bins - 1, max(0, int((tp - lo) / step)))
        weights[idx] += c.v if c.v > 0 else max(c.h - c.l, step)
    best_idx = max(range(bins), key=lambda i: weights[i])
    return lo + (best_idx + 0.5) * step


# ---------- Multi-Strategy Signal Engine ----------

def analyze(symbol: str, tf: str, htf_cs: List[Candle], ltf_cs: List[Candle], price: float, source: str, d1_cs: Optional[List[Candle]] = None, h4_cs: Optional[List[Candle]] = None) -> Optional[dict]:
    closes = [x.c for x in ltf_cs]
    htf_closes = [x.c for x in htf_cs]
    a = atr(ltf_cs, 14)
    if a <= 0:
        return None

    e20 = ema(closes, 20)[-1]
    e50 = ema(closes, 50)[-1]
    e200 = ema(closes, min(200, len(closes)))[-1]
    htf_e20 = ema(htf_closes, 20)[-1]
    htf_e50 = ema(htf_closes, 50)[-1]
    hma16 = hull_ma(closes, 16)
    r14 = rsi(closes, 14)
    mh, mh_prev = macd_hist(closes)
    adx_v, pdi, mdi = adx_di(ltf_cs, 14)
    cci_v = cci(ltf_cs, 20)
    wr_v = williams_r(ltf_cs, 14)
    roc12 = ((closes[-1] - closes[-13]) / max(closes[-13], 1e-9)) * 100.0 if len(closes) >= 13 else 0.0
    chop = choppiness(ltf_cs, 14)
    poc = volume_profile_poc(ltf_cs)
    ob = fetch_orderbook_imbalance(symbol)

    # Bollinger Bands (20, 2)
    bb_sub = closes[-20:]
    bb_mid = sum(bb_sub) / 20.0
    bb_std = math.sqrt(sum((x - bb_mid) ** 2 for x in bb_sub) / 20.0)
    bb_up, bb_dn = bb_mid + 2 * bb_std, bb_mid - 2 * bb_std

    # Stochastic %K (14)
    st_sub = ltf_cs[-14:]
    st_hh, st_ll = max(x.h for x in st_sub), min(x.l for x in st_sub)
    stoch_k = 100.0 * (closes[-1] - st_ll) / max(st_hh - st_ll, 1e-9)

    # Swing structure (last 20 candles)
    sw_sub = ltf_cs[-21:-1]
    sw_hi = max(x.h for x in sw_sub)
    sw_lo = min(x.l for x in sw_sub)

    # Closed candle Price Action
    prev = ltf_cs[-2]
    prev2 = ltf_cs[-3]
    body = abs(prev.c - prev.o)
    full = max(prev.h - prev.l, 1e-9)
    low_wick = min(prev.o, prev.c) - prev.l
    up_wick = prev.h - max(prev.o, prev.c)

    buy_w = 0.0
    sell_w = 0.0
    buy_n = 0
    sell_n = 0
    reasons_b: List[str] = []
    reasons_s: List[str] = []

    def vote(cond_buy: bool, cond_sell: bool, weight: float, label_b: str, label_s: str):
        nonlocal buy_w, sell_w, buy_n, sell_n
        if cond_buy:
            buy_w += weight
            buy_n += 1
            reasons_b.append(label_b)
        elif cond_sell:
            sell_w += weight
            sell_n += 1
            reasons_s.append(label_s)

    # 1. HTF Trend (EMA20 vs EMA50)
    vote(htf_e20 > htf_e50, htf_e20 < htf_e50, 2.0, "HTF trend up", "HTF trend down")
    # 2. LTF EMA20 vs EMA50
    vote(e20 > e50, e20 < e50, 1.5, "EMA 20 > 50", "EMA 20 < 50")
    # 3. Price vs EMA200
    vote(price > e200, price < e200, 1.5, "Price above EMA200", "Price below EMA200")
    # 4. Hull MA 16
    vote(price > hma16, price < hma16, 1.2, "Hull MA up", "Hull MA down")
    # 5. RSI 14 regime
    vote(50 < r14 < 72 or r14 < 30, 28 < r14 < 50 or r14 > 70, 1.2, f"RSI {r14:.0f}", f"RSI {r14:.0f}")
    # 6. MACD histogram momentum
    vote(mh > 0 and mh >= mh_prev, mh < 0 and mh <= mh_prev, 1.4, "MACD momentum +", "MACD momentum -")
    # 7. ADX / DI directional strength
    vote(adx_v > 18 and pdi > mdi, adx_v > 18 and mdi > pdi, 1.5, f"ADX {adx_v:.0f} (DI+)", f"ADX {adx_v:.0f} (DI-)")
    # 8. Bollinger mean-reversion / trend push
    vote(price <= bb_dn + 0.35 * a or price > bb_mid, price >= bb_up - 0.35 * a or price < bb_mid, 1.0, "Bollinger zone", "Bollinger zone")
    # 9. Stochastic 14
    vote(stoch_k < 35 or (45 < stoch_k < 80 and prev.c > prev.o), stoch_k > 65 or (20 < stoch_k < 55 and prev.c < prev.o), 1.0, "Stoch ↑", "Stoch ↓")
    # 10. CCI 20
    vote(cci_v > 20 or cci_v < -100, cci_v < -20 or cci_v > 100, 1.0, "CCI ↑", "CCI ↓")
    # 11. Williams %R 14
    vote(wr_v < -65 or (-50 < wr_v < -15), wr_v > -35 or (-85 < wr_v < -50), 0.9, "W%R ↑", "W%R ↓")
    # 12. ROC 12
    vote(roc12 > 0, roc12 < 0, 1.0, "ROC +", "ROC -")
    # 13. Price Action (pinbar / engulfing)
    bull_pa = (low_wick > body * 1.8 and prev.c >= prev.o) or (prev.c > prev.o and prev2.c < prev2.o and prev.c > prev2.o)
    bear_pa = (up_wick > body * 1.8 and prev.c <= prev.o) or (prev.c < prev.o and prev2.c > prev2.o and prev.c < prev2.o)
    vote(bull_pa, bear_pa, 1.4, "Bullish Price Action", "Bearish Price Action")
    # 14. Market Structure / Breakout
    vote(price > (sw_hi + sw_lo) / 2.0, price < (sw_hi + sw_lo) / 2.0, 1.1, "HH/HL structure", "LH/LL structure")
    # 15. Volume Profile POC
    vote(price >= poc, price < poc, 1.3, f"Above POC", f"Below POC")
    # 16. Candle Close Strength
    close_pos = (prev.c - prev.l) / full
    vote(close_pos > 0.65, close_pos < 0.35, 0.9, "Strong close", "Weak close")
    # 17. Volatility / Choppiness trend filter
    vote(chop < 55 and e20 > e50, chop < 55 and e20 < e50, 1.1, "Clean trend", "Clean trend")
    # 18. Order Book imbalance (crypto)
    if is_crypto(symbol):
        vote(ob > 0.08, ob < -0.08, 1.2, "Orderbook BUY", "Orderbook SELL")
    # 19. EMA20 pullback zone
    vote(abs(price - e20) <= 0.8 * a and e20 > e50, abs(price - e20) <= 0.8 * a and e20 < e50, 1.1, "EMA20 pullback", "EMA20 pullback")

    # 20. Теория коробки (PDH / PDL — диапазон предыдущего дня + свеча подтверждения)
    box_middle_penalty = 0
    box_note = ""
    if d1_cs and len(d1_cs) >= 2:
        prev_day = d1_cs[-2]
        pdh, pdl = prev_day.h, prev_day.l
        box_rng = pdh - pdl
        if box_rng > 0:
            box_pos = (price - pdl) / box_rng
            bear_box_conf = (prev.c < prev.o) and (prev.c < prev2.l)
            bull_box_conf = (prev.c > prev.o) and (prev.c > prev2.h)
            if box_pos >= 0.78:
                if bear_box_conf:
                    vote(False, True, 2.2, "", "PDH Box + SELL confirm")
                    box_note = f"PDH {pdh:.{digits_for(symbol)}f} (отбой)"
                else:
                    vote(False, True, 1.3, "", "Near PDH Box top")
                    box_note = f"PDH {pdh:.{digits_for(symbol)}f}"
            elif box_pos <= 0.22:
                if bull_box_conf:
                    vote(True, False, 2.2, "PDL Box + BUY confirm", "")
                    box_note = f"PDL {pdl:.{digits_for(symbol)}f} (отбой)"
                else:
                    vote(True, False, 1.3, "Near PDL Box bottom", "")
                    box_note = f"PDL {pdl:.{digits_for(symbol)}f}"
            elif 0.35 <= box_pos <= 0.65:
                box_middle_penalty = 5
                box_note = "середина коробки (осторожно)" 

    # 21. 4H Open + Снятие ликвидности + BOS + Имбаланс (FVG)
    if h4_cs and len(h4_cs) >= 2 and len(ltf_cs) >= 20:
        cur_h4 = h4_cs[-1]
        h4_open = cur_h4.o
        recent = ltf_cs[-16:]
        recent_low = min(x.l for x in recent)
        recent_high = max(x.h for x in recent)
        prior_sw_hi = max(x.h for x in ltf_cs[-18:-4])
        prior_sw_lo = min(x.l for x in ltf_cs[-18:-4])
        swept_below = recent_low < h4_open
        swept_above = recent_high > h4_open
        bos_bull = prev.c > prior_sw_hi or price > prior_sw_hi
        bos_bear = prev.c < prior_sw_lo or price < prior_sw_lo
        bull_fvg = any(ltf_cs[i].l > ltf_cs[i - 2].h for i in range(len(ltf_cs) - 8, len(ltf_cs) - 1))
        bear_fvg = any(ltf_cs[i].h < ltf_cs[i - 2].l for i in range(len(ltf_cs) - 8, len(ltf_cs) - 1))
        if swept_below and bos_bull and bull_fvg:
            vote(True, False, 2.4, "4H Sweep + BOS + FVG", "")
        elif swept_above and bos_bear and bear_fvg:
            vote(False, True, 2.4, "", "4H Sweep + BOS + FVG")
        elif swept_below and (bos_bull or bull_fvg) and cur_h4.c >= h4_open:
            vote(True, False, 1.4, "4H Open Sweep + FVG/BOS", "")
        elif swept_above and (bos_bear or bear_fvg) and cur_h4.c <= h4_open:
            vote(False, True, 1.4, "", "4H Open Sweep + FVG/BOS")

    total_w = buy_w + sell_w
    if total_w <= 0:
        return None

    direction = "BUY" if buy_w >= sell_w else "SELL"
    win_w = buy_w if direction == "BUY" else sell_w
    strats = buy_n if direction == "BUY" else sell_n
    score = int(round((win_w / total_w) * 100.0))
    if chop > 62:
        score = max(40, score - 6)
    if box_middle_penalty > 0:
        score = max(40, score - box_middle_penalty)
    score = min(92, max(0, score))

    # Smart 3-type order selector (NOW / LIMIT / STOP)
    dist_e20 = abs(price - e20)
    if direction == "BUY":
        if dist_e20 > 0.65 * a and price > e20:
            order_type = "LIMIT"
            entry = price - 0.32 * a
        elif price < sw_hi and (sw_hi - price) < 0.7 * a and adx_v > 24:
            order_type = "STOP"
            entry = price + 0.35 * a
        else:
            order_type = "NOW"
            entry = price
        sl = min(sw_lo - 0.30 * a, entry - 1.15 * a)
        sl = min(sl, entry - 0.85 * a)
        risk = max(entry - sl, 0.5 * a)
        tp1, tp2, tp3 = entry + 0.75 * risk, entry + 1.60 * risk, entry + 2.80 * risk
    else:
        if dist_e20 > 0.65 * a and price < e20:
            order_type = "LIMIT"
            entry = price + 0.32 * a
        elif price > sw_lo and (price - sw_lo) < 0.7 * a and adx_v > 24:
            order_type = "STOP"
            entry = price - 0.35 * a
        else:
            order_type = "NOW"
            entry = price
        sl = max(sw_hi + 0.30 * a, entry + 1.15 * a)
        sl = max(sl, entry + 0.85 * a)
        risk = max(sl - entry, 0.5 * a)
        tp1, tp2, tp3 = entry - 0.75 * risk, entry - 1.60 * risk, entry - 2.80 * risk

    reasons = (reasons_b if direction == "BUY" else reasons_s)[:5]
    return {
        "symbol": symbol,
        "tf": tf,
        "direction": direction,
        "order_type": order_type,
        "score": score,
        "strats": strats,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "poc": poc,
        "rsi": r14,
        "source": source,
        "digits": digits_for(symbol),
        "reasons": reasons,
        "ts": int(time.time()),
    }


# ---------- Telegram & State ----------

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"date": "", "sent_today": 0, "sent_crypto_today": 0, "sent_forex_today": 0, "active": {}, "cooldowns": {}}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def send_telegram(token: str, chat_id: str, text: str, reply_to: Optional[int] = None) -> Optional[int]:
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if isinstance(reply_to, int) and reply_to > 0:
        payload["reply_parameters"] = {
            "message_id": reply_to,
            "allow_sending_without_reply": True,
        }
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json=payload,
        timeout=12,
    )
    if r.ok:
        return r.json().get("result", {}).get("message_id")
    print(f"Telegram error {r.status_code}: {r.text}", file=sys.stderr)
    return None


def fmt_signal(sig: dict, cat_label: str, cat_count: int, cat_max: int, total_count: int, total_max: int) -> str:
    d = sig["digits"]
    icon = "🟢" if sig["direction"] == "BUY" else "🔴"
    act = "BUY" if sig["direction"] == "BUY" else "SELL"
    if sig["order_type"] in ("LIMIT", "STOP"):
        act = f"{act} {sig['order_type']}"
    reasons = " • ".join(sig["reasons"])
    return (
        f"{icon} <b>{sig['symbol']} ({sig['tf']}) — {act}</b>\n"
        f"Confidence: <b>{sig['score']}%</b> ({sig['strats']} strats.) | {sig['source']}\n\n"
        f"🎯 Entry: <code>{sig['entry']:.{d}f}</code>\n"
        f"🛑 SL: <code>{sig['sl']:.{d}f}</code>\n"
        f"✅ TP1 (0.75R): <code>{sig['tp1']:.{d}f}</code>\n"
        f"✅ TP2 (1.6R): <code>{sig['tp2']:.{d}f}</code>\n"
        f"✅ TP3 (2.8R): <code>{sig['tp3']:.{d}f}</code>\n\n"
        f"📊 POC: <code>{sig['poc']:.{d}f}</code> | RSI: {sig['rsi']:.1f}\n"
        f"🧠 {reasons}\n"
        f"<i>{cat_label} {cat_count}{f'/{cat_max}' if cat_max > 0 else ''} • Total {total_count}{f'/{total_max}' if total_max > 0 else ''} today • Not financial advice</i>"
    )


def check_active_outcomes(state: dict, prices: Dict[str, float], token: str, chat_id: str, dry_run: bool) -> None:
    to_remove = []
    for key, idea in state.get("active", {}).items():
        sym = idea["symbol"]
        price = prices.get(sym)
        if price is None:
            continue
        is_buy = idea["direction"] == "BUY"
        status = idea.get("status", "OPEN")
        # Защита от ответа на чужой пост после смены канала: сверяем chat_id
        idea_chat = str(idea.get("chat_id", "")).strip()
        if not idea_chat or idea_chat != str(chat_id).strip():
            print(f"Skip/drop stale idea {key}: chat_id mismatch ({idea_chat!r} != {str(chat_id)!r})")
            to_remove.append(key)
            continue
        raw_mid = idea.get("message_id")
        msg_id = int(raw_mid) if isinstance(raw_mid, int) and raw_mid > 0 else None
        d = idea.get("digits", digits_for(sym))

        hit_sl = (price <= idea["sl"]) if is_buy else (price >= idea["sl"])
        hit_tp3 = (price >= idea["tp3"]) if is_buy else (price <= idea["tp3"])
        hit_tp2 = (price >= idea["tp2"]) if is_buy else (price <= idea["tp2"])
        hit_tp1 = (price >= idea["tp1"]) if is_buy else (price <= idea["tp1"])

        text = None
        if hit_sl and status == "OPEN":
            text = f"🛑 <b>{sym} ({idea['tf']})</b>: SL hit <code>{idea['sl']:.{d}f}</code>. Setup closed."
            to_remove.append(key)
        elif hit_tp3:
            text = f"🏆 <b>{sym} ({idea['tf']})</b>: <b>TP3</b> hit <code>{idea['tp3']:.{d}f}</code>! Full target reached."
            to_remove.append(key)
        elif hit_tp2 and status in ("OPEN", "TP1_HIT"):
            idea["status"] = "TP2_HIT"
            text = f"🔥 <b>{sym} ({idea['tf']})</b>: <b>TP2</b> hit <code>{idea['tp2']:.{d}f}</code>!"
        elif hit_tp1 and status == "OPEN":
            idea["status"] = "TP1_HIT"
            text = f"✅ <b>{sym} ({idea['tf']})</b>: <b>TP1</b> hit <code>{idea['tp1']:.{d}f}</code>! Consider moving SL to breakeven."

        if text:
            if dry_run:
                print(f"[DRY-RUN UPDATE] {text}")
            else:
                if msg_id:
                    send_telegram(token, chat_id, text, reply_to=msg_id)
                else:
                    send_telegram(token, chat_id, text)

    for k in to_remove:
        state["active"].pop(k, None)



# ---------- Auto Promo Posts (12 Rotating Angles) ----------

def build_promo_posts(p30: str, p90: str, p365: str, handle: str) -> List[str]:
    footer = f"\n\n💬 Get the APK: {handle}\n<i>Analytical tool only. Not financial advice. Trading involves risk.</i>"
    return [
        (
            "🎯 <b>Free Signals Are Good. On-Demand Precision Is Better.</b>\n\n"
            "This channel gives you <b>unlimited free signals 24/7</b> across Crypto, Forex & Metals scanned automatically at <b>68%+ confidence</b>.\n\n"
            "With the <b>TradingAnalyst Android App</b>, you don't wait for the next post — you scan any of <b>19 markets</b> whenever you're ready, with manual analysis reaching <b>83–92% confluence</b> across <b>24 strategies</b>.\n\n"
            f"• 30 Days — <b>{p30}</b>\n"
            f"• 90 Days — <b>{p90}</b>\n"
            f"• 365 Days — <b>{p365}</b> (Best Value)"
            + footer
        ),
        (
            "🧠 <b>Ever Wondered How Our Bot Filters Out Noise?</b>\n\n"
            "Most traders lose money trading in the middle of a range. The <b>TradingAnalyst App</b> uses <b>PDH/PDL Box Theory</b> to measure yesterday's high and low — penalizing choppy mid-box setups and highlighting clean edge reversals with confirmation candles.\n\n"
            "Combined with 23 more strategies, it helps you trade <i>levels</i>, not emotions.\n\n"
            f"Plans from <b>{p30} / 30 days</b> • 90d: <b>{p90}</b> • Year: <b>{p365}</b>"
            + footer
        ),
        (
            "⚡️ <b>4H Open + Liquidity Sweep + BOS + FVG</b>\n\n"
            "Smart money hunts liquidity before moving price. Our Pro engine inside <b>TradingAnalyst APK</b> actively watches for:\n"
            "• Sweeps above/below the 4H Open\n"
            "• Break of Structure (BOS)\n"
            "• Fair Value Gap (FVG) imbalances\n\n"
            "Stop guessing entries on <b>XAUUSD, BTC, ETH, SOL</b> and major Forex pairs.\n\n"
            f"🔓 Unlock all 24 strategies: <b>{p30}</b> (30d) | <b>{p90}</b> (90d) | <b>{p365}</b> (365d)"
            + footer
        ),
        (
            "📊 <b>STOP Chasing Market Entries</b>\n\n"
            "One of the biggest upgrades in the <b>TradingAnalyst App</b> is the smart 3-type entry engine:\n"
            "• <b>MARKET</b> — when momentum is aligned\n"
            "• <b>LIMIT</b> — pullback entries closer to EMA20\n"
            "• <b>STOP</b> — breakout confirmation when ADX is strong\n\n"
            "Every setup includes clear <b>SL, TP1 (0.75R), TP2 (1.6R) & TP3 (2.8R)</b> levels.\n\n"
            f"Upgrade today: <b>{p30} / 30d</b> • <b>{p90} / 90d</b> • <b>{p365} / year</b>"
            + footer
        ),
        (
            "🪙 <b>Trading Gold (XAUUSD)? Price Accuracy Matters.</b>\n\n"
            "Delayed futures prices can ruin tight intraday setups. That's why <b>TradingAnalyst APK</b> includes <b>MT5 Spot Sync</b> for XAUUSD — calibrating candle levels to live spot pricing before calculating SL and TP targets.\n\n"
            "Plus live candlestick charts, <b>Volume Profile POC</b>, and instant Android push alerts.\n\n"
            f"💎 30 Days: <b>{p30}</b> | 90 Days: <b>{p90}</b> | 365 Days: <b>{p365}</b>"
            + footer
        ),
        (
            "📐 <b>The Golden Zone: Fibonacci 0.5 – 0.618</b>\n\n"
            "Healthy trends pull back before they run. Our Pro APK combines automatic <b>Fib 0.5–0.618 retracements</b> with HTF trend filters, RSI, ADX, and Choppiness — targeting <b>-0.382 and -0.618</b> extensions.\n\n"
            "If you like structured, rule-based setups instead of random signals, you'll love the app.\n\n"
            f"🚀 Choose your access: <b>{p30}</b> (30d) • <b>{p90}</b> (90d) • <b>{p365}</b> (365d)"
            + footer
        ),
        (
            "🌍 <b>19 Markets. 5 Languages. One Android App.</b>\n\n"
            "Whether you trade London gold, New York EURUSD, or weekend crypto:\n"
            "• <b>Metals:</b> XAUUSD, XAGUSD\n"
            "• <b>Forex:</b> EURUSD, GBPUSD, USDJPY, EURJPY, GBPJPY, AUDUSD, USDCAD, USDCHF, NZDUSD\n"
            "• <b>Crypto:</b> BTC, ETH, SOL, BNB, XRP, DOGE, LTC, ADA\n\n"
            "Smart weekend filter pauses Forex automatically and keeps scanning Crypto 24/7.\n\n"
            f"Access plans: <b>{p30}</b> (30d) • <b>{p90}</b> (90d) • <b>{p365}</b> (365d)"
            + footer
        ),
        (
            "🆚 <b>Free Channel vs. TradingAnalyst Pro App</b>\n\n"
            "<b>Free Telegram Channel:</b>\n"
            "• Unlimited free signals (steady 24/7 stream)\n"
            "• 68%+ confidence filter (7+ strategies)\n"
            "• Auto TP1 / TP2 / TP3 / SL replies\n\n"
            "<b>Pro Android App (APK):</b>\n"
            "• Unlimited on-demand scans (24 strategies)\n"
            "• <b>83–92%</b> high-precision manual mode\n"
            "• Live chart, Volume Profile POC, MT5 Spot Sync & push alerts\n"
            "• Dedicated single-device license key\n\n"
            f"💳 <b>{p30}</b> (30d) | <b>{p90}</b> (90d) | <b>{p365}</b> (365d)"
            + footer
        ),
        (
            "⏱ <b>Save Hours Every Week on Chart Prep</b>\n\n"
            "Checking HTF trends, EMA ribbons, MACD, RSI, ADX, POC, orderbook imbalance, and FVG zones across 19 pairs takes hours by hand.\n\n"
            "<b>TradingAnalyst APK</b> scores all 24 strategies in seconds — so you spend your time executing only the cleanest A+ setups with proper risk-to-reward.\n\n"
            f"Start today: <b>{p30} / 30 days</b> • <b>{p90} / 90 days</b> • <b>{p365} / year</b>"
            + footer
        ),
        (
            "🔒 <b>Built for Serious Traders: Personal Device License</b>\n\n"
            "Every Pro subscription activates with a unique single-device license key — no shared accounts, no clutter, no spam.\n\n"
            "Includes:\n"
            "✅ Instant APK download & setup guide\n"
            "✅ 5 interface languages\n"
            "✅ Custom balance, risk % & broker offset settings\n"
            "✅ 50-signal local history log\n\n"
            f"📌 30 Days: <b>{p30}</b> | 90 Days: <b>{p90}</b> | 365 Days: <b>{p365}</b>"
            + footer
        ),
        (
            "📈 <b>Risk Management First. Signals Second.</b>\n\n"
            "Even a great setup fails without clear invalidation. Every signal from <b>TradingAnalyst</b> gives you exact levels before you enter:\n"
            "• Defined Stop Loss (ATR + swing structure)\n"
            "• 3 staged Take Profits (<b>0.75R / 1.6R / 2.8R</b>)\n"
            "• Instant push alert when TP1 hits so you can move SL to breakeven\n\n"
            "Trade like a system, not a gambler.\n\n"
            f"🔓 Pro App: <b>{p30}</b> (30d) • <b>{p90}</b> (90d) • <b>{p365}</b> (365d)"
            + footer
        ),
        (
            "🚀 <b>Ready to Upgrade From Free Signals?</b>\n\n"
            "If you've been following our free signals here in <b>TradingAnalyst — Official</b> and want full control on your Android phone — now is the time.\n\n"
            f"• <b>30 Days — {p30}</b> (Test Pro risk-free for a month)\n"
            f"• <b>90 Days — {p90}</b> (Full quarter of market cycles)\n"
            f"• <b>365 Days — {p365}</b> (Lowest monthly cost — Best Value)\n\n"
            "Fast activation via USDT / crypto or direct message."
            + footer
        ),
    ]


def maybe_send_promo_post(
    state: dict,
    token: str,
    chat_id: str,
    tz_hours: int,
    dry_run: bool,
    promo_enabled: bool,
    promo_hours: List[int],
    p30: str,
    p90: str,
    p365: str,
    handle: str,
) -> None:
    if not promo_enabled or not promo_hours:
        return
    now_local = datetime.now(timezone(timedelta(hours=tz_hours)))
    today = now_local.strftime("%Y-%m-%d")
    hour = now_local.hour

    if state.get("promo_date") != today:
        state["promo_date"] = today
        state["promo_hours_sent"] = []

    sent_hours = list(state.get("promo_hours_sent", []))
    if hour not in promo_hours or hour in sent_hours:
        return

    posts = build_promo_posts(p30, p90, p365, handle)
    last_idx = int(state.get("last_promo_idx", -1))
    next_idx = (last_idx + 1) % len(posts)
    text = posts[next_idx]

    if dry_run:
        print(f"[DRY-RUN PROMO #{next_idx + 1}/{len(posts)} hour={hour}]\n{text}\n")
    else:
        msg_id = send_telegram(token, chat_id, text)
        if not msg_id:
            return
        print(f"[PROMO SENT] #{next_idx + 1}/{len(posts)} at {today} {hour:02d}:00 UTC+{tz_hours}")

    state["last_promo_idx"] = next_idx
    sent_hours.append(hour)
    state["promo_hours_sent"] = sent_hours


def run_single_check(
    token: str,
    chat_id: str,
    symbols: List[str],
    tfs: List[str],
    max_crypto_per_day: int,
    max_forex_per_day: int,
    min_score: int,
    min_strats: int,
    tz_hours: int,
    dry_run: bool,
    check_num: int = 1,
    total_checks: int = 1,
    promo_enabled: bool = True,
    promo_hours: Optional[List[int]] = None,
    price_30d: str = "$29",
    price_90d: str = "$123",
    price_365d: str = "$249",
    contact_handle: str = "@TradingAnalystApp",
    max_per_check: int = 2,
) -> None:

    now_local = datetime.now(timezone(timedelta(hours=tz_hours)))
    today = now_local.strftime("%Y-%m-%d")

    state = load_state()
    if state.get("date") != today:
        state["date"] = today
        state["sent_today"] = 0
        state["sent_crypto_today"] = 0
        state["sent_forex_today"] = 0
    state.setdefault("sent_crypto_today", 0)
    state.setdefault("sent_forex_today", 0)

    cache: Dict[Tuple[str, str], Tuple[List[Candle], float, str]] = {}
    prices: Dict[str, float] = {}
    candidates: List[dict] = []

    forex_closed = is_forex_market_closed_utc()
    if forex_closed:
        print("Forex market closed for weekend — scanning crypto only.")

    for sym in symbols:
        if forex_closed and not is_crypto(sym):
            print(f"Skip {sym}: Forex weekend")
            continue
        for tf in tfs:
            try:
                htf = TIMEFRAME_MAP[tf]["htf"]
                if (sym, htf) not in cache:
                    cache[(sym, htf)] = fetch_bundle(sym, htf)
                if (sym, tf) not in cache:
                    cache[(sym, tf)] = fetch_bundle(sym, tf)
                htf_cs, _, _ = cache[(sym, htf)]
                ltf_cs, live_price, src = cache[(sym, tf)]
                if (sym, "D1") not in cache:
                    try:
                        cache[(sym, "D1")] = fetch_bundle(sym, "D1")
                    except Exception:
                        cache[(sym, "D1")] = ([], 0.0, "")
                d1_cs, _, _ = cache[(sym, "D1")]
                if (sym, "H4") not in cache:
                    try:
                        cache[(sym, "H4")] = fetch_bundle(sym, "H4")
                    except Exception:
                        cache[(sym, "H4")] = ([], 0.0, "")
                h4_cs, _, _ = cache[(sym, "H4")]
                if live_price > 0:
                    prices[sym] = live_price
                if len(htf_cs) < 55 or len(ltf_cs) < 55:
                    continue
                sig = analyze(sym, tf, htf_cs, ltf_cs, live_price, src, d1_cs=d1_cs, h4_cs=h4_cs)
                if sig and sig["score"] >= min_score and sig["strats"] >= min_strats:
                    key = f"{sym}_{tf}"
                    if key in state.get("active", {}):
                        continue
                    last_ts = int(state.get("cooldowns", {}).get(key, 0))
                    if time.time() - last_ts < COOLDOWN_MIN.get(tf, 45) * 60:
                        continue
                    candidates.append(sig)
            except Exception as e:
                print(f"Skip {sym} {tf}: {e}", file=sys.stderr)

    # Проверяем TP1 / TP2 / TP3 и SL для ранее отправленных идей
    check_active_outcomes(state, prices, token, chat_id, dry_run)

    # 0 = безлимитный дневной лимит (ограничиваем только количество за одну проверку для ровной подачи)
    crypto_unlimited = max_crypto_per_day <= 0
    forex_unlimited = max_forex_per_day <= 0
    rem_crypto = 10**6 if crypto_unlimited else max(0, max_crypto_per_day - int(state.get("sent_crypto_today", 0)))
    rem_forex = 10**6 if forex_unlimited else max(0, max_forex_per_day - int(state.get("sent_forex_today", 0)))
    total_max = 0 if (crypto_unlimited or forex_unlimited) else (max_crypto_per_day + max_forex_per_day)
    candidates.sort(key=lambda x: (x["score"], x["strats"]), reverse=True)

    # Максимум 1 сигнал на пару и не более max_per_check за одну проверку (чтобы не спамило пачкой)
    picked: List[dict] = []
    seen_syms = set()
    picked_crypto = 0
    picked_forex = 0
    for c in candidates:
        if max_per_check > 0 and len(picked) >= max_per_check:
            break
        if c["symbol"] in seen_syms:
            continue
        crypto_sig = is_crypto(c["symbol"])
        if crypto_sig:
            if picked_crypto >= rem_crypto:
                continue
            picked_crypto += 1
        else:
            if picked_forex >= rem_forex:
                continue
            picked_forex += 1
        seen_syms.add(c["symbol"])
        picked.append(c)
        if not (crypto_unlimited or forex_unlimited) and picked_crypto >= rem_crypto and picked_forex >= rem_forex:
            break

    for sig in picked:
        crypto_sig = is_crypto(sig["symbol"])
        if crypto_sig:
            cat_label = "Crypto"
            cat_next = int(state.get("sent_crypto_today", 0)) + 1
            cat_max = max_crypto_per_day
        else:
            cat_label = "Forex"
            cat_next = int(state.get("sent_forex_today", 0)) + 1
            cat_max = max_forex_per_day
        next_total = int(state.get("sent_crypto_today", 0)) + int(state.get("sent_forex_today", 0)) + 1
        text = fmt_signal(sig, cat_label, cat_next, cat_max, next_total, total_max)
        if dry_run:
            print(f"[DRY-RUN SIGNAL]\n{text}\n")
            msg_id = None
        else:
            msg_id = send_telegram(token, chat_id, text)
            if not msg_id:
                continue
        key = f"{sig['symbol']}_{sig['tf']}"
        if crypto_sig:
            state["sent_crypto_today"] = cat_next
        else:
            state["sent_forex_today"] = cat_next
        state["sent_today"] = int(state.get("sent_crypto_today", 0)) + int(state.get("sent_forex_today", 0))
        state.setdefault("cooldowns", {})[key] = int(time.time())
        state.setdefault("active", {})[key] = {
            "chat_id": str(chat_id).strip(),
            "symbol": sig["symbol"],
            "tf": sig["tf"],
            "direction": sig["direction"],
            "entry": sig["entry"],
            "sl": sig["sl"],
            "tp1": sig["tp1"],
            "tp2": sig["tp2"],
            "tp3": sig["tp3"],
            "digits": sig["digits"],
            "status": "OPEN",
            "message_id": msg_id,
        }

    # Автоматическая ротация промо-постов про приложение и тарифы (раз в указанные часы Ташкента)
    maybe_send_promo_post(
        state, token, chat_id, tz_hours, dry_run,
        promo_enabled=promo_enabled,
        promo_hours=promo_hours or [],
        p30=price_30d, p90=price_90d, p365=price_365d, handle=contact_handle,
    )

    c_cap = "∞" if max_crypto_per_day <= 0 else str(max_crypto_per_day)
    f_cap = "∞" if max_forex_per_day <= 0 else str(max_forex_per_day)
    t_cap = "∞" if total_max <= 0 else str(total_max)
    print(f"[Check {check_num}/{total_checks}] Date={today} | Crypto={state.get('sent_crypto_today', 0)}/{c_cap} | Forex={state.get('sent_forex_today', 0)}/{f_cap} | Total={state.get('sent_today', 0)}/{t_cap} | New={len(picked)} | Active={len(state.get('active', {}))}")
    if not dry_run:
        save_state(state)


def main() -> None:
    dry_run = "--dry-run" in sys.argv
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
    symbols = [x.strip().upper() for x in os.getenv("SYMBOLS", "XAUUSD,XAGUSD,EURUSD,GBPUSD,USDJPY,EURJPY,GBPJPY,AUDUSD,USDCAD,USDCHF,NZDUSD,BTCUSD,ETHUSD,SOLUSD,BNBUSD,XRPUSD,DOGEUSD,LTCUSD,ADAUSD").split(",") if x.strip()]
    tfs = [x.strip().upper() for x in os.getenv("TIMEFRAMES", "M15,H1,M5").split(",") if x.strip() in TIMEFRAME_MAP]
    max_crypto_per_day = int(os.getenv("MAX_CRYPTO_PER_DAY", "0"))
    max_forex_per_day = int(os.getenv("MAX_FOREX_PER_DAY", "0"))
    min_score = int(os.getenv("MIN_SCORE", "68"))
    min_strats = int(os.getenv("MIN_STRATS", "7"))
    tz_hours = int(os.getenv("TZ_OFFSET_HOURS", "5"))
    checks_per_batch = 1 if dry_run else max(1, int(os.getenv("CHECKS_PER_BATCH", "5")))
    interval_sec = max(30, int(os.getenv("CHECK_INTERVAL_SEC", "120")))
    pause_after_sec = max(0, int(os.getenv("PAUSE_AFTER_BATCH_SEC", "300")))
    promo_enabled = os.getenv("PROMO_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
    promo_hours = [int(h.strip()) for h in os.getenv("PROMO_HOURS", "12,19").split(",") if h.strip().isdigit() and 0 <= int(h.strip()) <= 23]
    price_30d = os.getenv("PRICE_30D", "$29").strip()
    price_90d = os.getenv("PRICE_90D", "$123").strip()
    price_365d = os.getenv("PRICE_365D", "$249").strip()
    contact_handle = os.getenv("CONTACT_HANDLE", "@TradingAnalystApp").strip()
    max_per_check = max(0, int(os.getenv("MAX_SIGNALS_PER_CHECK", "2")))

    if not dry_run and (not token or not chat_id):
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID secrets!", file=sys.stderr)
        sys.exit(1)

    for idx in range(1, checks_per_batch + 1):
        run_single_check(
            token, chat_id, symbols, tfs,
            max_crypto_per_day, max_forex_per_day, min_score, min_strats, tz_hours,
            dry_run, check_num=idx, total_checks=checks_per_batch,
            promo_enabled=promo_enabled, promo_hours=promo_hours,
            price_30d=price_30d, price_90d=price_90d, price_365d=price_365d,
            contact_handle=contact_handle,
            max_per_check=max_per_check,
        )
        if idx < checks_per_batch:
            print(f"Sleeping {interval_sec}s before next check...")
            time.sleep(interval_sec)

    if not dry_run and pause_after_sec > 0:
        print(f"Batch of {checks_per_batch} checks done — pausing {pause_after_sec}s (5 min) before next batch.")


if __name__ == "__main__":
    main()