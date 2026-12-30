"""
Kentlin Trade Alerts - bot v3  (BTC/USD + XAU/USD gold)  ->  Telegram

What it does (every 15 minutes on GitHub Actions):
  * looks at 5m, 15m and 1H charts
  * Simple Trend rules: higher-timeframe trend + pullback to EMA20/50 zone + strong candle
  * target = next real level (swing high/low, previous day high/low), min 1.5R, max 3R
  * grade A / B / C  ->  only A and B are sent
  * no new signals 30 min before/after high-impact USD news (ForexFactory calendar)
  * follows the trade: 1R -> "move SL to entry", trend break, TP, SL
  * stats on every signal, night report, Sunday report, /stats command
  * v3: news warning before the news, chart picture with every signal,
        "Me trade lidho / Na lidho" buttons, daily $ loss limit,
        timeframe switches itself off if it keeps losing
It only SENDS ALERTS. It never places a trade.

MODE=live (default)  -> normal run
MODE=backtest        -> tests the same rules on past data and sends the result
"""
import bisect
import datetime as dt
import json
import os
import time

import requests

try:
    from zoneinfo import ZoneInfo
    TZ_LON, TZ_NY = ZoneInfo("Europe/London"), ZoneInfo("America/New_York")
except Exception:  # very old python
    TZ_LON = TZ_NY = None

# ======================= SETTINGS =======================
CFG = {
    "lot": 0.05,                 # gold 0.05 lot = 5 oz | BTC 0.05 BTC
    "min_rr": 1.5,               # target must be at least 1.5 x risk
    "max_rr": 3.0,               # target never more than 3 x risk
    "no_level_rr": 2.5,          # target when no level is found
    "be_at_r": 1.0,              # at 1R profit -> SL to entry
    "loss_streak_stop": 3,       # 3 losses in a row (same day) -> market stops for the day
    "cooldown_min": 30,          # wait after a loss
    "htf_len": 50,               # EMA for trend
    "body_min": 50,              # % body of signal candle
    "swing_look": 10,            # candles for SL
    "news_block_min": 30,        # minutes before/after news
    # backtest (24-12-2026): 5m bey ma nuksan, GOLD 1h PF 0.54 -> bandh
    "live_tfs": {"BTC": ("1h", "15m"), "GOLD": ("15m",)},
    "test_mode": True,           # 🧪 TEST signal: 5m + Grade C (alag hisaab, saacha paisa nahi)
    "test_grades": ("A", "B", "C"),
    "fresh_min": 20,             # do not send signals older than this
    "grades": ("A", "B"),        # which grades are sent
    "daily_loss_usd": 100.0,     # all markets together: -$100 in a day -> no more signals today
    "auto_off_min_trades": 30,   # after 30 trades on one market+timeframe ...
    "auto_off_pf": 0.9,          # ... PF below 0.9 -> that timeframe switches off
    "news_warn_min": 60,         # warning message about 1 hour before news
    # ---- v4 options (Telegram ma /set thi chalu/bandh) ----
    "flags": {"orb": False, "partial": False, "dxy": False, "vol": False, "d1": True, "limits": False, "d8": True},
    "d8_lot": 0.01,              # ⚡ 8 trade: darek trade nano (8 bhega = 0.08 lot)
    "d8_slots": 8,               # London open thi dar kalake 1 entry (13:30 ... 20:30 IST)
    "d1_mkts": ("GOLD",),        # 📅 Roj 1 trade (Daily trend, London open) - Gold par test thayelo
    "d1_lot": 0.05,
    "d1_sl_atr": 1.5,
    "orb_lot": 0.02,             # ORB nano trade
    "orb_min": 30,               # pehli 30 min = opening range
    "orb_window_h": 3,           # open pachhi 3 kalak sudhi j breakout
    "orb_rr": 2.0,               # ORB target = 2R
    "orb_tstop_h": 5,            # ORB trade 5 kalak pachhi band
    "orb_trend": True,           # ORB fakt mota trend ni baju
    "orb_trend_tf": "4h",        # kaya timeframe no trend (4h / 1d)
    "partial_at_r": 1.5,         # 1.5R par 50% band
    "trail_r": 1.0,              # pachhi SL = best bhav - 1R
    "vol_lo": 0.6, "vol_hi": 2.0,  # ATR / sarerash ATR aa vachche hoy to j signal
    "dxy_both": False,           # False: dollar majboot -> Gold BUY nahi | True: bey baju
}
OPT = dict(CFG["flags"])          # live / backtest ma vapray chhe
TFS = {   # timeframe: trend timeframes, level timeframe, max SL (gold $ / BTC %)
    "1h":  {"htf": ("1d", "1w"), "lvl": "4h", "maxsl": {"GOLD": 20.0, "BTC": 1.2}},
    "15m": {"htf": ("4h", "1d"), "lvl": "1h", "maxsl": {"GOLD": 10.0, "BTC": 0.6}},
    "5m":  {"htf": ("1h", "4h"), "lvl": "1h", "maxsl": {"GOLD": 6.0, "BTC": 0.4}},
}
SECS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800, "eur": 3600}
FEE = {"BTC": 0.0004, "GOLD": 0.0001}
MKTS = ("BTC", "GOLD")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
STATE_FILE = "state.json"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
TD_KEY = os.environ.get("TWELVEDATA_KEY", "")
MODE = os.environ.get("MODE", "live")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
UA = {"User-Agent": "kentlin-trade-alert-bot"}


# ======================= small helpers =======================
def now_ts():
    return time.time()


def ist(ts, fmt="%d-%m %H:%M"):
    return dt.datetime.fromtimestamp(ts, IST).strftime(fmt)


def money(x):
    return ("+" if x >= 0 else "-") + "$" + f"{abs(x):.2f}"


def tg(method, data=None, json_=None, files=None):
    """call Telegram and PRINT the reason if it fails (token never printed)"""
    if not TOKEN:
        print("TELEGRAM ERROR: TELEGRAM_TOKEN secret khali chhe / malyo nahi")
        return None
    if not CHAT_ID:
        print("TELEGRAM ERROR: CHAT_ID secret khali chhe / malyo nahi")
        return None
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}",
                          data=data, json=json_, files=files, timeout=30)
        if r.status_code != 200:
            print(f"TELEGRAM ERROR {r.status_code}: {r.text[:300]}")
        else:
            print("telegram ok:", method)
        return r
    except Exception as e:
        print("telegram error:", type(e).__name__)
        return None


def send(text):
    print("----- MESSAGE -----\n" + text + "\n-------------------")
    if DRY_RUN:
        return
    tg("sendMessage", json_={"chat_id": CHAT_ID, "text": text[:4000]})


def send_buttons(text, buttons):
    print("----- MESSAGE (buttons) -----\n" + text + "\n" + str(buttons) + "\n-------------------")
    if DRY_RUN:
        return
    kb = buttons if buttons and isinstance(buttons[0], list) else [buttons]
    tg("sendMessage", json_={"chat_id": CHAT_ID, "text": text[:4000],
                             "reply_markup": {"inline_keyboard": kb}})


def send_photo(png):
    if not png:
        return
    if DRY_RUN:
        with open("last_chart.png", "wb") as f:
            f.write(png)
        print("----- PHOTO saved last_chart.png -----")
        return
    tg("sendPhoto", data={"chat_id": CHAT_ID}, files={"photo": ("chart.png", png, "image/png")})


def make_chart(L, i, sig, mkt):
    """small candle chart with EMA20/50 and the trade boxes -> png bytes (None if it fails)"""
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
        n0 = max(0, i - 70)
        cs = L["cs"][n0:i + 1]
        fig, ax = plt.subplots(figsize=(8, 4.5), dpi=110)
        fig.patch.set_facecolor("#131722")
        ax.set_facecolor("#131722")
        for k, c in enumerate(cs):
            col = "#26a69a" if c["c"] >= c["o"] else "#ef5350"
            ax.vlines(k, c["l"], c["h"], color=col, linewidth=0.8)
            ax.add_patch(Rectangle((k - 0.35, min(c["o"], c["c"])), 0.7, max(abs(c["c"] - c["o"]), 1e-9), color=col))
        xs = list(range(len(cs)))
        for key, col in (("e20", "#ff9800"), ("e50", "#2962ff")):
            ys = L[key][n0:i + 1]
            ax.plot([x for x, y in zip(xs, ys) if y], [y for y in ys if y], color=col, linewidth=1)
        x0, x1 = len(cs) - 1, len(cs) + 12
        e, sl, tp = sig["entry"], sig["sl"], sig["tp"]
        ax.add_patch(Rectangle((x0, min(e, tp)), x1 - x0, abs(tp - e), color="#26a69a", alpha=0.25))
        ax.add_patch(Rectangle((x0, min(e, sl)), x1 - x0, abs(sl - e), color="#ef5350", alpha=0.25))
        for y, col, txt in ((tp, "#26a69a", f"TP {tp:.2f}"), (e, "#d1d4dc", f"Entry {e:.2f}"), (sl, "#ef5350", f"SL {sl:.2f}")):
            ax.hlines(y, x0, x1, color=col, linewidth=1)
            ax.text(x1 + 0.3, y, txt, color=col, fontsize=8, va="center")
        side = "BUY" if sig["dir"] == 1 else "SELL"
        ax.set_title(f"{mkt} {sig['tf']}  {side}  Grade {sig['grade']}  ({ist(sig['ct'])} IST)", color="#d1d4dc", fontsize=10)
        ax.set_xlim(-1, x1 + 9)
        ax.tick_params(colors="#787b86", labelsize=7)
        ax.set_xticks([])
        for sp in ax.spines.values():
            sp.set_color("#2a2e39")
        buf = io.BytesIO()
        fig.tight_layout()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        return buf.getvalue()
    except Exception as ex:
        print("chart error:", ex)
        return None


def ema_list(vals, n):
    out, e, k = [], None, 2 / (n + 1)
    for i, v in enumerate(vals):
        if i < n - 1:
            out.append(None)
            continue
        e = sum(vals[i - n + 1:i + 1]) / n if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def atr_list(cs, n=14):
    trs = []
    for i, c in enumerate(cs):
        trs.append(c["h"] - c["l"] if i == 0 else max(c["h"] - c["l"], abs(c["h"] - cs[i - 1]["c"]), abs(c["l"] - cs[i - 1]["c"])))
    out, a = [], None
    for i, tr in enumerate(trs):
        if i < n - 1:
            out.append(None)
            continue
        a = sum(trs[:n]) / n if a is None else (a * (n - 1) + tr) / n
        out.append(a)
    return out


def resample(cs, secs, week=False):
    out = {}
    for c in cs:
        if week:  # weeks start Monday 00:00 UTC (epoch day 0 = Thursday)
            day = c["t"] // 86400
            k = (day - (day + 3) % 7) * 86400
        else:
            k = c["t"] // secs * secs
        if k not in out:
            out[k] = dict(c, t=k)
        else:
            b = out[k]
            b["h"], b["l"], b["c"] = max(b["h"], c["h"]), min(b["l"], c["l"]), c["c"]
            b["v"] = b.get("v", 0) + c.get("v", 0)
    return [out[k] for k in sorted(out)]


def closed(cs, name, t_now=None):
    t_now = t_now or now_ts()
    return [c for c in cs if c["t"] + SECS[name] <= t_now]


# ======================= data =======================
CB = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
CB_GRAN = {"5m": 300, "15m": 900, "1h": 3600, "1d": 86400}


def cb_rows(rows):
    return [{"t": int(d[0]), "l": float(d[1]), "h": float(d[2]), "o": float(d[3]), "c": float(d[4]), "v": float(d[5])} for d in rows]


def coinbase(name, bars=300):
    gran = CB_GRAN[name]
    out, end = {}, int(now_ts())
    while len(out) < bars:
        start = end - gran * 299
        r = requests.get(CB, params={"granularity": gran,
                                     "start": dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(),
                                     "end": dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat()},
                         headers=UA, timeout=20)
        r.raise_for_status()
        rows = cb_rows(r.json())
        if not rows:
            break
        for c in rows:
            out[c["t"]] = c
        end = start
        time.sleep(0.25)
    return [out[k] for k in sorted(out)][-bars:]


TD_INT = {"5m": "5min", "15m": "15min", "1h": "1h", "4h": "4h", "1d": "1day"}


def twelve(name, size=300, _retry=True, symbol="XAU/USD"):
    if not TD_KEY:
        raise RuntimeError("TWELVEDATA_KEY missing")
    r = requests.get("https://api.twelvedata.com/time_series",
                     params={"symbol": symbol, "interval": TD_INT[name], "outputsize": size,
                             "apikey": TD_KEY, "timezone": "UTC", "order": "ASC"},
                     headers=UA, timeout=30)
    j = r.json()
    if j.get("status") != "ok" and "credits" in str(j.get("message", "")) and _retry:
        print("twelvedata: minute limit, 62 sec rah joie chhie...")
        time.sleep(62)
        return twelve(name, size, _retry=False, symbol=symbol)
    if j.get("status") != "ok":
        raise RuntimeError("twelvedata: " + str(j.get("message", j))[:200])
    cs = []
    for v in j["values"]:
        d = v["datetime"][:19]
        fmt = "%Y-%m-%d %H:%M:%S" if len(d) > 10 else "%Y-%m-%d"
        t = dt.datetime.strptime(d, fmt).replace(tzinfo=dt.timezone.utc)
        cs.append({"t": int(t.timestamp()), "o": float(v["open"]), "h": float(v["high"]),
                   "l": float(v["low"]), "c": float(v["close"]), "v": float(v.get("volume") or 0)})
    return cs


def load(mkt, deep=False, eur=False):
    """returns dict name -> candles (all candles, also the forming one)"""
    if mkt == "BTC":
        n = {"5m": 6000, "15m": 6000, "1h": 7200, "1d": 700} if deep else {"5m": 300, "15m": 300, "1h": 300, "1d": 400}
        raw = {k: coinbase(k, n[k]) for k in ("5m", "15m", "1h", "1d")}
        raw["4h"] = resample(raw["1h"], 14400)
    else:
        n = 5000 if deep else 300
        raw = {}
        for k in ("5m", "15m", "1h", "4h"):
            raw[k] = twelve(k, n)
            if deep:
                time.sleep(9)   # free plan: max 8 call / minute
        raw["1d"] = twelve("1d", 1000 if deep else 400)
        time.sleep(1)
        if eur or deep:   # EUR/USD ulTu = dollar (DXY jevu)
            try:
                if deep:
                    time.sleep(9)
                raw["eur"] = twelve("1h", n, symbol="EUR/USD")
            except Exception as e:
                print("EUR/USD data error:", e)
    raw["1w"] = resample(raw["1d"], 0, week=True)
    return raw


def prep(raw, t_now=None):
    D = {}
    for name, cs in raw.items():
        cs = closed(cs, name, t_now)
        closes = [c["c"] for c in cs]
        vols = [c.get("v", 0) for c in cs]
        D[name] = {"cs": cs, "ct": [c["t"] + SECS[name] for c in cs],
                   "e20": ema_list(closes, 20), "e50": ema_list(closes, CFG["htf_len"]),
                   "atr": atr_list(cs), "vavg": ema_list(vols, 20)}
    return D


# ======================= rules =======================
def idx_at(S, T):
    return bisect.bisect_right(S["ct"], T) - 1


def bias_at(D, names, T):
    dirs = []
    for nm in names:
        S = D[nm]
        k = idx_at(S, T)
        if k < 0 or S["e50"][k] is None:
            return 0
        c = S["cs"][k]["c"]
        dirs.append(1 if c > S["e50"][k] else -1 if c < S["e50"][k] else 0)
    return dirs[0] if all(d == dirs[0] for d in dirs) else 0


def levels_at(D, lvl_name, T):
    """returns list of (price, label)"""
    S = D[lvl_name]
    k = idx_at(S, T)
    out = []
    cs = S["cs"]
    for j in range(max(3, k - 60), k - 2):
        win = cs[j - 3:j + 4]
        if len(win) < 7:
            continue
        if cs[j]["h"] == max(x["h"] for x in win):
            out.append((cs[j]["h"], lvl_name.upper() + " swing high"))
        if cs[j]["l"] == min(x["l"] for x in win):
            out.append((cs[j]["l"], lvl_name.upper() + " swing low"))
    Dd = D["1d"]
    kd = idx_at(Dd, T)
    if kd >= 0:
        out.append((Dd["cs"][kd]["h"], "kale nu high (PDH)"))
        out.append((Dd["cs"][kd]["l"], "kale nu low (PDL)"))
    return out


def in_session(T):
    if TZ_LON is None:
        h = dt.datetime.fromtimestamp(T, dt.timezone.utc).hour
        return 8 <= h < 16
    lon = dt.datetime.fromtimestamp(T, TZ_LON)
    ny = dt.datetime.fromtimestamp(T, TZ_NY)
    return (8 <= lon.hour < 11) or (8 <= ny.hour < 12)


def signal_at(mkt, tf, D, i):
    L = D[tf]
    if i < 60:
        return None
    cs, T = L["cs"], L["ct"][i]
    c = cs[i]
    e20, e50, a = L["e20"][i], L["e50"][i], L["atr"][i]
    if None in (e20, e50, a) or a <= 0:
        return None
    bias = bias_at(D, TFS[tf]["htf"], T)
    if bias == 0:
        return None
    rng = c["h"] - c["l"]
    if rng <= 0:
        return None
    body = abs(c["c"] - c["o"]) / rng * 100
    if body < CFG["body_min"]:
        return None
    lo3 = min(x["l"] for x in cs[i - 2:i + 1])
    hi3 = max(x["h"] for x in cs[i - 2:i + 1])
    win = cs[i - CFG["swing_look"] + 1:i + 1]
    cap = TFS[tf]["maxsl"][mkt] if mkt == "GOLD" else c["c"] * TFS[tf]["maxsl"][mkt] / 100
    lv = levels_at(D, TFS[tf]["lvl"], T)

    if bias == 1 and e20 > e50 and e50 - 0.5 * a <= lo3 <= e20 + 0.1 * a and c["c"] > c["o"] and c["c"] > e20:
        d, sl = 1, min(x["l"] for x in win) - 0.1 * a
        r = c["c"] - sl
        ahead = sorted([x for x in lv if x[0] > c["c"]], key=lambda x: x[0])
        touch = lo3
    elif bias == -1 and e20 < e50 and e50 + 0.5 * a >= hi3 >= e20 - 0.1 * a and c["c"] < c["o"] and c["c"] < e20:
        d, sl = -1, max(x["h"] for x in win) + 0.1 * a
        r = sl - c["c"]
        ahead = sorted([x for x in lv if x[0] < c["c"]], key=lambda x: -x[0])
        touch = hi3
    else:
        return None
    if not (0.5 * a <= r <= 4 * a and r <= cap):
        return None
    if OPT.get("vol"):
        prev = [x for x in L["atr"][max(0, i - 100):i] if x]
        if len(prev) >= 50:
            ratio = a / (sum(prev) / len(prev))
            if ratio < CFG["vol_lo"] or ratio > CFG["vol_hi"]:
                return None
    if OPT.get("dxy") and mkt == "GOLD" and "eur" in D and D["eur"]["cs"]:
        E = D["eur"]
        ke = idx_at(E, T)
        if ke >= 0 and E["e50"][ke] is not None:
            usd_strong = E["cs"][ke]["c"] < E["e50"][ke]
            if usd_strong and d == 1:
                return None
            if CFG["dxy_both"] and not usd_strong and d == -1:
                return None
    if ahead:
        room = abs(ahead[0][0] - c["c"]) - 0.1 * a
        if room < CFG["min_rr"] * r:
            return None  # next level too close -> no room for a good target
        dist, tlabel = min(room, CFG["max_rr"] * r), ahead[0][1]
        if room > CFG["max_rr"] * r:
            tlabel = f"{CFG['max_rr']}R (level door chhe)"
    else:
        dist, tlabel = CFG["no_level_rr"] * r, f"{CFG['no_level_rr']}R (koi level nathi)"
    tp = c["c"] + d * dist

    # ---- grade ----
    pts, why = 0, []
    if in_session(T):
        pts += 1
        why.append("session")
    if any(abs(touch - p) <= 0.5 * a for p, _ in lv):
        pts += 1
        why.append("key level")
    if body >= 65:
        pts += 1
        why.append("majboot candle")
    if abs(c["c"] - e20) <= 1.0 * a:
        pts += 1
        why.append("EMA thi najik")
    va = L["vavg"][i - 1] if i > 0 else None
    if c.get("v", 0) > 0 and va and c["v"] > va:
        pts += 1
        why.append("volume")
    grade = "A" if pts >= 3 else "B" if pts == 2 else "C"
    return {"mkt": mkt, "tf": tf, "dir": d, "entry": c["c"], "sl": sl, "tp": tp, "r": r,
            "rr": dist / r, "tlabel": tlabel, "grade": grade, "why": why, "t": c["t"], "ct": T}


def qty(mkt):
    return CFG["lot"] * 100 if mkt == "GOLD" else CFG["lot"]


def size_txt(mkt):
    return f"{CFG['lot']} lot = {qty(mkt):g} oz" if mkt == "GOLD" else f"{qty(mkt):g} BTC"


def pnl_of(tr, exit_px):
    q = tr.get("q", qty(tr["mkt"])) * tr.get("qf", 1.0)
    return ((exit_px - tr["entry"]) * q * tr["dir"] - (tr["entry"] + exit_px) * q * FEE[tr["mkt"]]
            + tr.get("locked", 0.0))


def new_trade(sig):
    tr = dict(sig)
    q = sig.get("q", qty(sig["mkt"]))
    tr.update({"be": False, "sl0": sig["sl"], "last_ct": sig["ct"], "q": q, "risk_usd": sig["r"] * q,
               "partial": bool(OPT.get("partial")) and not sig.get("orb")})
    return tr


def step(tr, c, e50):
    """one closed candle of the trade timeframe -> None | ('be',) | ('exit', price, reason)"""
    d = tr["dir"]
    if (d == 1 and c["l"] <= tr["sl"]) or (d == -1 and c["h"] >= tr["sl"]):
        if tr.get("part"):
            return ("exit", tr["sl"], "Trailing SL vaagyo (ardho nafo pehla lidho) ✓")
        return ("exit", tr["sl"], "Entry par band (BE) - nuksan nahi" if tr["be"] else "Stop vaagyo ✗")
    if (d == 1 and c["h"] >= tr["tp"]) or (d == -1 and c["l"] <= tr["tp"]):
        return ("exit", tr["tp"], "Target malyu ✓")
    ev = None
    if not tr["be"] and not tr.get("nobe") and ((d == 1 and c["h"] >= tr["entry"] + tr["r"] * CFG["be_at_r"]) or
                         (d == -1 and c["l"] <= tr["entry"] - tr["r"] * CFG["be_at_r"])):
        tr["be"] = True
        tr["sl"] = tr["entry"] * (1 + d * 2 * FEE[tr["mkt"]])
        ev = ("be",)
    if tr.get("partial") and not tr.get("part"):
        lvl = tr["entry"] + d * tr["r"] * CFG["partial_at_r"]
        if (d == 1 and c["h"] >= lvl) or (d == -1 and c["l"] <= lvl):
            qh = tr.get("q", qty(tr["mkt"])) * 0.5
            tr["locked"] = (lvl - tr["entry"]) * qh * d - (tr["entry"] + lvl) * qh * FEE[tr["mkt"]]
            tr["qf"], tr["part"], tr["best"] = 0.5, True, lvl
            if not tr["be"]:
                tr["be"] = True
                tr["sl"] = tr["entry"] * (1 + d * 2 * FEE[tr["mkt"]])
            ev = ("part", lvl)
    if tr.get("part"):
        tr["best"] = max(tr["best"], c["h"]) if d == 1 else min(tr["best"], c["l"])
        nsl = tr["best"] - d * tr["r"] * CFG["trail_r"]
        if (d == 1 and nsl > tr["sl"]) or (d == -1 and nsl < tr["sl"]):
            tr["sl"] = nsl
    if tr.get("tstop") and c["t"] + tr.get("tf_sec", 900) >= tr["tstop"]:
        return ("exit", c["c"], "Samay puro ⏰ (ORB 5 kalak)")
    if e50 is not None and ((d == 1 and c["c"] < e50) or (d == -1 and c["c"] > e50)):
        return ("exit", c["c"], "Trend tuti gayo (candle EMA50 ni bahar band) ⚠️")
    return ev


def result_of(r_mult):
    return "WIN" if r_mult > 0.1 else "LOSS" if r_mult < -0.1 else "BE"


# ======================= stats =======================
def stats(hist, last_n=None, mkt=None, tf=None, taken=None):
    h = [x for x in hist if (mkt is None or x["mkt"] == mkt) and (tf is None or x["tf"] == tf)
         and (taken is None or x.get("taken") == taken)]
    if last_n:
        h = h[-last_n:]
    w = sum(1 for x in h if x["res"] == "WIN")
    l = sum(1 for x in h if x["res"] == "LOSS")
    gw = sum(x["pnl"] for x in h if x["pnl"] > 0)
    gl = -sum(x["pnl"] for x in h if x["pnl"] < 0)
    streak = mx = 0
    for x in h:
        streak = streak + 1 if x["res"] == "LOSS" else 0 if x["res"] == "WIN" else streak
        mx = max(mx, streak)
    return {"n": len(h), "w": w, "l": l, "be": len(h) - w - l, "net": gw - gl,
            "pf": gw / gl if gl > 0 else (99.0 if gw > 0 else 0.0),
            "wr": w * 100 / (w + l) if w + l else 0.0, "maxls": mx,
            "last5": "".join("✓" if x["res"] == "WIN" else "✗" if x["res"] == "LOSS" else "=" for x in reversed(h[-5:]))}


def stats_block(hist):
    if not hist:
        return "📊 Haju koi trade puro nathi thayo."
    a, s = stats(hist, 20), stats(hist)
    t = stats(hist, taken=True)
    mine = f"\n🙋 Tame lidhela: {t['n']} trade | ✓{t['w']} ✗{t['l']} | {money(t['net'])}" if t["n"] else ""
    return (f"📊 Chhella {a['n']} trade: ✓ {a['w']} saacha | ✗ {a['l']} khota ({a['wr']:.0f}%)\n"
            f"Kul: {s['n']} trade | Net {money(s['net'])} | PF {s['pf']:.2f}\n"
            f"Chhella 5 (navu→junu): {s['last5']}" + mine)


def full_report(hist, title):
    if not hist:
        return title + "\nHaju koi trade puro nathi thayo."
    s = stats(hist)
    lines = [title,
             f"Kul: {s['n']} trade | ✓{s['w']} ✗{s['l']} ={s['be']} | win {s['wr']:.0f}%",
             f"Net {money(s['net'])} | PF {s['pf']:.2f} | lambi loss line {s['maxls']}",
             f"Chhella 5: {s['last5']}"]
    t = stats(hist, taken=True)
    if t["n"]:
        lines.append(f"🙋 Tame lidhela: {t['n']} trade | ✓{t['w']} ✗{t['l']} | win {t['wr']:.0f}% | {money(t['net'])}")
    lines.append("")
    for m in MKTS:
        for tf in TFS:
            x = stats(hist, mkt=m, tf=tf)
            if x["n"]:
                lines.append(f"{m} {tf}: {x['n']} trade, {x['wr']:.0f}% win, {money(x['net'])}")
    return "\n".join(lines)


# ======================= news =======================
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def refresh_news(state):
    nw = state.setdefault("news", {"fetched": 0, "events": []})
    if now_ts() - nw["fetched"] < 6 * 3600:
        return
    try:
        r = requests.get(FF_URL, headers=UA, timeout=20)
        ev = []
        for x in r.json():
            if x.get("country") == "USD" and x.get("impact") == "High":
                ev.append([int(dt.datetime.fromisoformat(x["date"]).timestamp()), x.get("title", "")])
        nw["events"], nw["fetched"] = ev, now_ts()
    except Exception as e:
        print("news error:", e)


def news_block(state, T):
    """returns news title if T is inside a news window, else ''"""
    win = CFG["news_block_min"] * 60
    evs = state.get("news", {}).get("events", [])
    for t, title in evs:
        if abs(T - t) <= win:
            return title or "US news"
    if not evs and TZ_NY is not None:  # no calendar -> block the usual 8:30 ET data time
        ny = dt.datetime.fromtimestamp(T, TZ_NY)
        if ny.weekday() < 5 and (ny.hour == 8 or (ny.hour == 9 and ny.minute == 0)):
            return "US data time (8:30 ET)"
    return ""


# ======================= telegram commands =======================
def read_commands(state):
    """returns list of ('cmd', text) and ('cb', data)"""
    if DRY_RUN or not TOKEN:
        return []
    try:
        r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                         params={"offset": state.get("tg_offset", 0), "timeout": 0}, timeout=20)
        if r.status_code != 200:
            print(f"TELEGRAM ERROR getUpdates {r.status_code}: {r.text[:300]}")
        out = []
        for u in r.json().get("result", []):
            state["tg_offset"] = u["update_id"] + 1
            msg = u.get("message") or {}
            if msg and str(msg.get("chat", {}).get("id")) == str(CHAT_ID):
                out.append(("cmd", (msg.get("text") or "").strip().lower()))
            elif msg:
                print("NOTE: message aavyo pan CHAT_ID secret sathe match nathi thato - CHAT_ID check karo")
            cq = u.get("callback_query") or {}
            if cq and str(cq.get("from", {}).get("id")) == str(CHAT_ID):
                out.append(("cb", cq.get("data") or ""))
                try:
                    requests.post(f"https://api.telegram.org/bot{TOKEN}/answerCallbackQuery",
                                  json={"callback_query_id": cq["id"], "text": "Nodhi lidhu ✅"}, timeout=10)
                except Exception:
                    pass
        return out
    except Exception as e:
        print("getUpdates error:", e)
        return []


# ======================= live =======================
def close_trade(state, st, tr, px, why, T):
    p = pnl_of(tr, px)
    rm = p / tr["risk_usd"] if tr["risk_usd"] else 0.0
    res = result_of(rm)
    hist = state.setdefault("hist", [])
    tid = tr.get("id", "")
    hist.append({"id": tid, "mkt": tr["mkt"], "tf": tr["tf"], "dir": tr["dir"], "res": res, "pnl": round(p, 2),
                 "R": round(rm, 2), "t": tr["t"], "end": T, "grade": tr["grade"],
                 "taken": state.get("taken", {}).get(tid)})
    del hist[:-500]
    day = ist(T, "%Y-%m-%d")
    if st.get("lday") != day:
        st["lday"], st["lstreak"] = day, 0
    if res == "LOSS":
        st["lstreak"] += 1
        st["cool_until"] = T + CFG["cooldown_min"] * 60
    elif res == "WIN":
        st["lstreak"] = 0
    st["open"] = None
    icon = "✅ WIN" if res == "WIN" else "❌ LOSS" if res == "LOSS" else "➖ BREAKEVEN"
    side = "BUY" if tr["dir"] == 1 else "SELL"
    extra = ""
    if st["lstreak"] >= CFG["loss_streak_stop"]:
        extra = f"\n🛑 Aaje {tr['mkt']} par {CFG['loss_streak_stop']} loss lagatar - aaje have {tr['mkt']} na signal nahi."
    key = f"{tr['mkt']}_{tr['tf']}"
    x = stats(hist, mkt=tr["mkt"], tf=tr["tf"])
    dis = state.setdefault("disabled", {})
    if x["n"] >= CFG["auto_off_min_trades"] and x["pf"] < CFG["auto_off_pf"] and not dis.get(key):
        dis[key] = True
        extra += (f"\n⛔ {tr['mkt']} {tr['tf']}: {x['n']} trade pachhi PF {x['pf']:.2f} - aa timeframe have bandh."
                  f"\nFari chalu karva: /enable")
    send(f"{icon}  {tr['mkt']} {side} ({tr['tf']})\n{why}\n"
         f"Entry {tr['entry']:.2f} → Exit {px:.2f}\nResult: {money(p)} ({rm:+.2f}R)\n"
         f"(TradingView ma pan trade band karo jo haju chalu hoy){extra}\n\n" + stats_block(hist))
    if res == "LOSS" and state.get("taken", {}).get(tid) is not False:
        ks = list(WHY.items())
        send_buttons("🧠 Aa loss kem thayo? (sacho javab - shikhva mate)",
                     [[{"text": v, "callback_data": f"why:{tid}:{k}"} for k, v in ks[:3]],
                      [{"text": v, "callback_data": f"why:{tid}:{k}"} for k, v in ks[3:]]])


# ======================= sessions / ORB =======================
SESS = {"London": ("Europe/London", 8, 0), "NY": ("America/New_York", 9, 30)}


def sess_open(name, T):
    """open time (utc ts) of session `name` on the local date of T"""
    tzname, hh, mm = SESS[name]
    tz = TZ_LON if name == "London" else TZ_NY
    if tz is None:
        d = dt.datetime.fromtimestamp(T, dt.timezone.utc).date()
        return int(dt.datetime(d.year, d.month, d.day, 8 if name == "London" else 14, 30 if name == "NY" else 0,
                               tzinfo=dt.timezone.utc).timestamp())
    d = dt.datetime.fromtimestamp(T, tz).date()
    return int(dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz).timestamp())


def range_of(S, t0, t1):
    cs = [c for c, ct in zip(S["cs"], S["ct"]) if c["t"] >= t0 and ct <= t1]
    if not cs:
        return None
    return max(c["h"] for c in cs), min(c["l"] for c in cs)


def asia_range(D, T):
    S = D["15m"]
    lo = sess_open("London", T)
    day0 = lo // 86400 * 86400
    return range_of(S, day0, lo)


def orb_signal(mkt, D, so, upto):
    """first 15m close outside the opening range, between so+orb_min and so+window (<= upto)"""
    S = D["15m"]
    rg = range_of(S, so, so + CFG["orb_min"] * 60)
    if not rg:
        return None
    hi, lo = rg
    for k in range(len(S["cs"])):
        ct = S["ct"][k]
        if ct <= so + CFG["orb_min"] * 60 or ct > so + CFG["orb_window_h"] * 3600 or ct > upto:
            continue
        c, a = S["cs"][k], S["atr"][k]
        if not a:
            continue
        d = 1 if c["c"] > hi else -1 if c["c"] < lo else 0
        if d == 0:
            continue
        if hi - lo > 3 * a or hi - lo < 0.3 * a:
            return None        # range bahu moti / nani -> chhodo
        if CFG["orb_trend"] and bias_at(D, (CFG["orb_trend_tf"],), ct) != d:
            return None
        sl = (lo - 0.1 * a) if d == 1 else (hi + 0.1 * a)
        r = abs(c["c"] - sl)
        if r <= 0:
            return None
        q = CFG["orb_lot"] * (100 if mkt == "GOLD" else 1)
        return {"mkt": mkt, "tf": "15m", "dir": d, "entry": c["c"], "sl": sl, "tp": c["c"] + d * CFG["orb_rr"] * r,
                "r": r, "rr": CFG["orb_rr"], "tlabel": f"{CFG['orb_rr']}R", "grade": "ORB", "why": ["opening range tutyo"],
                "t": c["t"], "ct": ct, "q": q, "orb": True, "rhi": hi, "rlo": lo, "k": k}
    return None


def d1_preview(m, D, t_now):
    """trade PEHLA janavo: aaje Roj trade kai disha ma aavshe"""
    if m not in CFG["d1_mkts"] or not D["1d"]["cs"]:
        return ""
    d = _dir(D["1d"], idx_at(D["1d"], t_now))
    H = D["1h"]
    a = H["atr"][-1] if H["atr"] else None
    if d == 0 or not a:
        return "📅 Aaje Roj trade nahi (trend sapaat)."
    q = CFG["d1_lot"] * (100 if m == "GOLD" else 1)
    side = "SELL 🔴" if d == -1 else "BUY 🟢"
    return (f"📅 AAJ NO ROJ TRADE: {side}  (Daily trend {'niche' if d == -1 else 'upar'})\n"
            f"   ⏰ 13:30 IST (London) ane 18:30 IST (NY) e entry\n"
            f"   SL entry thi aashare {CFG['d1_sl_atr'] * a:.1f} door (~${CFG['d1_sl_atr'] * a * q:.0f}) | exit divas na ante\n"
            f"   ⚡ 8-trade: 13:30 thi 20:30 sudhi dar kalake {'SELL' if d == -1 else 'BUY'} ({CFG['d8_lot']} lot)")


def session_plan(name, Ds, state, t_now):
    so = sess_open(name, t_now)
    parts = [f"🕐 {name} session {ist(so, '%H:%M')} IST e khulshe - PLAN",
             "(aa bhavishyavani nathi, fakt 'shu jovu' te)"]
    for m, D in Ds.items():
        S = D["15m"]
        if not S["cs"] or t_now - S["ct"][-1] > 3 * 3600:
            parts.append(f"\n━━ {m}: 💤 market band")
            continue
        px = S["cs"][-1]["c"]
        T = S["ct"][-1]
        if name == "London":
            rg, rname = asia_range(D, T), "Asia range (raat)"
        else:
            rg, rname = range_of(S, sess_open("London", T), T), "London range"
        dd = D["1d"]
        pdh = pdl = None
        kd = idx_at(dd, T)
        if kd >= 0:
            pdh, pdl = dd["cs"][kd]["h"], dd["cs"][kd]["l"]
        b = bias_at(D, ("4h", "1d"), T)
        tr = " | ".join(f"{nm.upper()} {ARW[_dir(D[nm], idx_at(D[nm], T))]}" for nm in ("1d", "4h", "1h"))
        lines = [f"\n━━ {m}  {px:.2f}", f"Trend: {tr}"]
        if rg:
            lines.append(f"{rname}: High {rg[0]:.2f} | Low {rg[1]:.2f}")
        if pdh:
            lines.append(f"Kale: High {pdh:.2f} | Low {pdl:.2f}")
        if rg:
            if b == 1:
                lines.append(f"👀 Trend upar: {rg[0]:.2f} upar 15m candle BAND thay -> BUY idea. "
                             f"{rg[1]:.2f} niche tute to BUY nahi, rah juo.")
            elif b == -1:
                lines.append(f"👀 Trend niche: {rg[1]:.2f} niche 15m candle BAND thay -> SELL idea. "
                             f"{rg[0]:.2f} upar jaay to SELL nahi, rah juo.")
            else:
                lines.append("👀 Trend mixed: bey baju jokham. Range tute pachhi pan saavdhan, trade na levo saru.")
        pv = d1_preview(m, D, t_now)
        if pv:
            lines.append(pv)
        lines.append(f"ORB: {ist(so, '%H:%M')}-{ist(so + CFG['orb_min'] * 60, '%H:%M')} ni range nodhjo, "
                     f"pehli 15-30 min ni jhatpat chaal ghani vaar khoti hoy chhe.")
        parts += lines
    nx = [f"• {ist(t, '%H:%M')} - {tt}" for t, tt in state.get("news", {}).get("events", []) if t_now <= t <= t_now + 5 * 3600]
    parts.append("\n📰 Aavta 5 kalak ma news:\n" + "\n".join(nx) if nx else "\n📰 Aavta 5 kalak ma moTa news nathi.")
    return "\n".join(parts)


# ======================= journal / chart =======================
WHY = {"late": "⏰ Modi entry", "sl": "📏 SL nano", "news": "📰 News", "rule": "🚫 Niyam todyo", "mkt": "🤷 Market ulto"}


def bucket(ts):
    h = dt.datetime.fromtimestamp(ts, IST).hour
    return "London (13-18)" if 13 <= h < 18 else "NY (18-24)" if h >= 18 else "Asia/savar (0-13)"


def journal_text(state, t_now):
    hist = state.get("hist", [])
    wk = [x for x in hist if x["end"] >= t_now - 7 * 86400]
    lines = ["📓 ATHVADIYA JOURNAL"]
    if not wk:
        lines.append("Aa athvadiye koi saacho trade puro nathi thayo.")
    else:
        s = stats(wk)
        lines.append(f"Saacha signal: {s['n']} | ✓{s['w']} ✗{s['l']} ={s['be']} | win {s['wr']:.0f}% | {money(s['net'])}")
        tk = [x for x in wk if x.get("taken")]
        lines.append(f"🙋 Tame lidhela: {len(tk)} | {money(sum(x['pnl'] for x in tk))}" if tk else "🙋 Tame koi trade 'lidho' nodhyo nathi.")
        for title, key in (("Samay", lambda x: bucket(x["t"])), ("Grade", lambda x: x.get("grade", "-")),
                           ("Timeframe", lambda x: f"{x['mkt']} {x['tf']}")):
            g = {}
            for x in wk:
                g.setdefault(key(x), []).append(x)
            lines.append(f"\n{title}:")
            for k2, xs in sorted(g.items()):
                ss = stats(xs)
                lines.append(f"  {k2}: {ss['n']} trade, {ss['wr']:.0f}% win, {money(ss['net'])}")
    mo = [x for x in hist if x["end"] >= t_now - 30 * 86400 and x["res"] == "LOSS"]
    if mo:
        cnt = {}
        for x in mo:
            cnt[x.get("why", "?")] = cnt.get(x.get("why", "?"), 0) + 1
        lines.append("\n🧠 Chhella 30 divas na loss nu karan:")
        for k2, v in sorted(cnt.items(), key=lambda z: -z[1]):
            lines.append(f"  {WHY.get(k2, 'Javab nathi aapyo')}: {v}")
    for key, title in (("dhist", "📅 ROJ 1 TRADE"), ("d8hist", "⚡ 8-TRADE"), ("thist", "🧪 TEST"), ("ohist", "🕐 ORB")):
        xs = [x for x in state.get(key, []) if x["end"] >= t_now - 7 * 86400]
        if xs:
            ss = stats(xs)
            lines.append(f"\n{title} aa athvadiye: {ss['n']} trade | win {ss['wr']:.0f}% | PF {ss['pf']:.2f} | {money(ss['net'])}")
    return "\n".join(lines)


def week_chart(state):
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(8, 4.2), dpi=110)
        fig.patch.set_facecolor("#131722")
        ax.set_facecolor("#131722")
        drawn = False
        for key, col, lab in (("hist", "#26a69a", "Saacha signal"), ("dhist", "#e91e63", "Roj 1 trade"), ("d8hist", "#9c27b0", "8-trade"), ("thist", "#ff9800", "TEST"), ("ohist", "#2962ff", "ORB")):
            xs = sorted(state.get(key, []), key=lambda x: x["end"])
            if not xs:
                continue
            eq, tot = [0.0], 0.0
            for x in xs:
                tot += x["pnl"]
                eq.append(tot)
            ax.plot(range(len(eq)), eq, color=col, linewidth=1.6, label=f"{lab} ({money(tot)})")
            drawn = True
        if not drawn:
            plt.close(fig)
            return None
        ax.axhline(0, color="#787b86", linewidth=0.8)
        ax.set_title("Kul nafo/nuksan ($) - darek trade pachhi", color="#d1d4dc", fontsize=10)
        ax.set_xlabel("trade number", color="#787b86", fontsize=8)
        ax.tick_params(colors="#787b86", labelsize=7)
        for sp in ax.spines.values():
            sp.set_color("#2a2e39")
        leg = ax.legend(facecolor="#131722", edgecolor="#2a2e39", fontsize=8)
        for t in leg.get_texts():
            t.set_color("#d1d4dc")
        buf = io.BytesIO()
        fig.tight_layout()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        return buf.getvalue()
    except Exception as ex:
        print("week chart error:", ex)
        return None


# ======================= market view (/check + morning plan) =======================
ARW = {1: "⬆️ upar", -1: "⬇️ niche", 0: "➖ sapaat"}


def _dir(S, k):
    if k < 0 or S["e50"][k] is None:
        return 0
    c = S["cs"][k]["c"]
    return 1 if c > S["e50"][k] else -1 if c < S["e50"][k] else 0


def market_view(m, D, state, t_now):
    """short honest picture of one market by OUR rules -> (text, verdict 'yes'|'near'|'no')"""
    L = D["15m"]
    if not L["cs"]:
        return f"{m}: data nathi", "no"
    k = len(L["cs"]) - 1
    T = L["ct"][k]
    px = L["cs"][k]["c"]
    lines = [f"━━ {m}  {px:.2f} ━━"]
    if t_now - T > 3 * 3600:
        lines.append("💤 Market band chhe (rajaa / weekend). Aaje signal nahi.")
        return "\n".join(lines), "no"
    tr = [f"{nm.upper()} {ARW[_dir(D[nm], idx_at(D[nm], T))]}" for nm in ("1d", "4h", "1h")]
    lines.append("Trend: " + " | ".join(tr))
    verdict = "no"
    tfs = CFG["live_tfs"].get(m, ())
    for tf in tfs:
        S = D[tf]
        j = len(S["cs"]) - 1
        Tj = S["ct"][j]
        e20, e50, a = S["e20"][j], S["e50"][j], S["atr"][j]
        if None in (e20, e50, a):
            continue
        b = bias_at(D, TFS[tf]["htf"], Tj)
        sig = signal_at(m, tf, D, j)
        if sig and sig["grade"] in CFG["grades"]:
            side = "BUY" if sig["dir"] == 1 else "SELL"
            lines.append(f"✅ {tf}: chhelli candle par {side} setup (Grade {sig['grade']}) - signal message juo.")
            verdict = "yes"
            continue
        if b == 0:
            lines.append(f"⛔ {tf}: mota trend ek baju nathi ({'/'.join(TFS[tf]['htf'])}) -> trade nahi.")
            continue
        if (b == 1 and e20 <= e50) or (b == -1 and e20 >= e50):
            lines.append(f"⛔ {tf}: EMA20/50 haju trend ni baju goThvaya nathi.")
            continue
        side = "BUY" if b == 1 else "SELL"
        zlo, zhi = (e50 - 0.5 * a, e20 + 0.1 * a) if b == 1 else (e20 - 0.1 * a, e50 + 0.5 * a)
        if zlo <= px <= zhi:
            col = "lili" if b == 1 else "laal"
            lines.append(f"🟡 {tf}: bhav {side} zone ma chhe ({zlo:.2f}-{zhi:.2f}). "
                         f"Majboot {col} candle band thay to signal aavi shake.")
            verdict = "near" if verdict == "no" else verdict
        else:
            far = (px - zhi) if b == 1 else (zlo - px)
            if far > 0:
                lines.append(f"⏳ {tf}: {side} baju trend, pan bhav zone thi {far:.2f} door. "
                             f"Pullback ni rah ({zlo:.2f}-{zhi:.2f}).")
            else:
                lines.append(f"⚠️ {tf}: bhav zone ni bija baju gayo - trend nabdo, rah juo.")
    lv = levels_at(D, "1h", T)
    up = sorted([p for p, _ in lv if p > px])
    dn = sorted([p for p, _ in lv if p < px], reverse=True)
    lines.append(f"Level: upar {up[0]:.2f}" if up else "Level: upar -")
    lines[-1] += f" | niche {dn[0]:.2f}" if dn else " | niche -"
    o = state.get(m, {}).get("open")
    if o:
        lines.append(f"📌 Chalu trade: {'BUY' if o['dir'] == 1 else 'SELL'} ({o['tf']}) @ {o['entry']:.2f}, "
                     f"SL {o['sl']:.2f}, TP {o['tp']:.2f}")
    return "\n".join(lines), verdict


def news_today_txt(state, t_now):
    day = ist(t_now, "%Y-%m-%d")
    todays = [f"• {ist(t, '%H:%M')} IST - {title}" for t, title in state.get("news", {}).get("events", [])
              if ist(t, "%Y-%m-%d") == day]
    return ("📰 Aaj na US news (aagal-pachhal 30 min trade nahi):\n" + "\n".join(todays)) if todays \
        else "📰 Aaje koi moTa US news nathi."


def close_test(state, st, tr, px, why, T):
    p = pnl_of(tr, px)
    rm = p / tr["risk_usd"] if tr["risk_usd"] else 0.0
    res = result_of(rm)
    th = state.setdefault("thist", [])
    tid = tr.get("id", "")
    th.append({"id": tid, "mkt": tr["mkt"], "tf": tr["tf"], "dir": tr["dir"], "res": res, "pnl": round(p, 2),
               "R": round(rm, 2), "t": tr["t"], "end": T, "grade": tr["grade"],
               "taken": state.get("taken", {}).get(tid)})
    del th[:-500]
    st["t_open"] = None
    icon = "✅ WIN" if res == "WIN" else "❌ LOSS" if res == "LOSS" else "➖ BE"
    s = stats(th)
    send(f"🧪 TEST {icon}  {tr['mkt']} {'BUY' if tr['dir'] == 1 else 'SELL'} ({tr['tf']}, Grade {tr['grade']})\n{why}\n"
         f"Entry {tr['entry']:.2f} → Exit {px:.2f} | {money(p)} ({rm:+.2f}R)\n"
         f"🧪 TEST hisaab: {s['n']} trade | ✓{s['w']} ✗{s['l']} | PF {s['pf']:.2f} | {money(s['net'])}")


def info_signal(m, tf, sig, why):
    """trade chalu hoy tyare pan navo signal mokalo - bot eno hisaab nathi rakhto"""
    q = sig.get("q", qty(m))
    send(f"📣 NAVO SIGNAL (info)  {'🟢 BUY' if sig['dir'] == 1 else '🔴 SELL'}  {m}  •  {tf}  •  {sig.get('grade', '')}\n"
         f"Entry ~ {sig['entry']:.2f} | SL {sig['sl']:.2f} (-${sig['r'] * q:.2f})"
         + (f" | TP {sig['tp']:.2f}" if abs(sig['tp'] - sig['entry']) < 1e6 else "") + "\n"
         f"ℹ️ {why} - etle bot aa trade no hisaab nathi rakhto. Tame jaate nakki karo.")


def run_live():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except Exception:
        state = {}
    first = state.get("ver") != "v4.3"
    state["ver"] = "v4.3"
    t_now = now_ts()
    refresh_news(state)
    flags = state.setdefault("flags", dict(CFG["flags"]))
    for k2, v2 in CFG["flags"].items():
        flags.setdefault(k2, v2)
    OPT.clear()
    OPT.update(flags)

    want_check = False
    for kind, cmd in read_commands(state):
        if kind == "cb" and cmd.startswith("why:"):
            _, tid, code = (cmd.split(":") + ["", ""])[:3]
            for x in state.get("hist", []):
                if x.get("id") == tid:
                    x["why"] = code
            send(f"🧠 Nodhyu: {WHY.get(code, code)}. Ravivare journal ma saar aavshe.")
            continue
        if kind == "cb":
            act, _, tid = cmd.partition(":")
            took = act == "take"
            state.setdefault("taken", {})[tid] = took
            for x in state.get("hist", []) + state.get("thist", []) + state.get("ohist", []) + state.get("dhist", []) + state.get("d8hist", []):
                if x.get("id") == tid:
                    x["taken"] = took
            send("✅ Nodhi lidhu: tame aa trade " + ("LIDHO." if took else "NA lidho."))
            continue
        if cmd.startswith("/enable"):
            state["disabled"] = {}
            send("✅ Badha timeframe fari chalu karya.")
        elif cmd.startswith("/stats"):
            send(full_report(state.get("hist", []), "📊 Puro hisaab (saacha signal)"))
            if state.get("dhist"):
                send(full_report(state["dhist"], "📅 ROJ 1 TRADE hisaab"))
            if state.get("d8hist"):
                send(full_report(state["d8hist"], "⚡ 8-TRADE hisaab"))
            if state.get("thist"):
                send(full_report(state["thist"], "🧪 TEST hisaab (5m + Grade C)"))
        elif cmd.startswith("/set"):
            p = cmd.split()
            names = {"orb": "ORB (session breakout)", "partial": "Ardho nafo + trailing SL",
                     "dxy": "DXY filter (Gold)", "vol": "Volatility filter", "d1": "📅 Roj trade (London + NY open)", "limits": "🛑 Loss/divas ni maryada (3 loss, -$100)", "d8": "⚡ 8-trade (dar kalake 1)"}
            if len(p) == 3 and p[1] in names and p[2] in ("on", "off"):
                flags[p[1]] = p[2] == "on"
                send(f"⚙️ {names[p[1]]}: {'CHALU ✅' if flags[p[1]] else 'BANDH ⛔'}")
            else:
                send("⚙️ Settings:\n" + "\n".join(f"{'✅' if flags.get(k2) else '⛔'} {v2}  ->  /set {k2} {'off' if flags.get(k2) else 'on'}"
                                                 for k2, v2 in names.items()))
        elif cmd.startswith("/alerts"):
            al = state.get("alerts", [])
            send("🔔 Alert list:\n" + "\n".join(f"• {a['m']} {a['p']}" for a in al) if al else "🔔 Koi alert nathi. Banavva: /alert gold 3650")
        elif cmd.startswith("/alert"):
            p = cmd.split()
            if len(p) >= 2 and p[1] == "clear":
                state["alerts"] = []
                send("🔔 Badha alert kadhi nakhya.")
            elif len(p) == 3 and p[1] in ("gold", "xau", "xauusd", "btc", "btcusd"):
                try:
                    price = float(p[2].replace(",", ""))
                    mm = "GOLD" if p[1] in ("gold", "xau", "xauusd") else "BTC"
                    state.setdefault("alerts", []).append({"m": mm, "p": price, "t": t_now, "dir": 0})
                    send(f"🔔 Alert set: {mm} {price}. Bhav tya pahonchshe tyare message (15-30 min modu).")
                except ValueError:
                    send("Aavu lakho: /alert gold 3650")
            else:
                send("Aavu lakho: /alert gold 3650  |  /alert btc 95000  |  /alerts  |  /alert clear")
        elif cmd.startswith("/check") or "trade" in cmd or "tread" in cmd or cmd.startswith("check"):
            want_check = True
        elif cmd.startswith("/status"):
            lines = ["📡 Bot chalu chhe."]
            for m in MKTS:
                o = state.get(m, {}).get("open")
                lines.append(f"{m}: " + (f"{'BUY' if o['dir'] == 1 else 'SELL'} ({o['tf']}) chalu @ {o['entry']:.2f}, SL {o['sl']:.2f}, TP {o['tp']:.2f}" if o else "koi trade nathi"))
                dd0 = state.get(m, {}).get("d_open")
                if dd0:
                    lines.append(f"   📅 Roj 1 trade {'BUY' if dd0['dir'] == 1 else 'SELL'} @ {dd0['entry']:.2f}, SL {dd0['sl']:.2f}, divas na ante band")
                oo = state.get(m, {}).get("o_open")
                if oo:
                    lines.append(f"   🕐 ORB {'BUY' if oo['dir'] == 1 else 'SELL'} @ {oo['entry']:.2f}, SL {oo['sl']:.2f}, TP {oo['tp']:.2f}")
            lines.append("⚙️ " + " | ".join(f"{k2} {'on' if v2 else 'off'}" for k2, v2 in flags.items()))
            send("\n".join(lines))
        elif cmd.startswith("/start") or cmd.startswith("/help"):
            send("Commands:\n/check (athva 'any trade') - atyare market kevu chhe\n/stats - puro hisaab\n/status - chalu trade\n"
                 "/alert gold 3650 - bhav alert | /alerts | /alert clear\n/set - ORB, partial, DXY, vol chalu/bandh\n"
                 "/enable - bandh thayela timeframe chalu\n(javab 15-30 min sudhi moDo aavi shake)")

    # ---- news warning ----
    warned = state.setdefault("news_warned", [])
    for t, title in state.get("news", {}).get("events", []):
        key = f"{t}"
        if key not in warned and t - CFG["news_warn_min"] * 60 - 900 <= t_now <= t - 20 * 60:
            warned.append(key)
            w = CFG["news_block_min"] * 60
            send(f"⚠️ NEWS aavvana chhe: {title}\n🕐 {ist(t, '%H:%M')} IST\n"
                 f"{ist(t - w, '%H:%M')} thi {ist(t + w, '%H:%M')} sudhi navo trade NAHI.\n"
                 f"Chalu trade hoy to SL lagelo rakho.")
    del warned[:-50]

    # ---- daily $ loss limit (all markets) ----
    day_now = ist(t_now, "%Y-%m-%d")
    day_pnl = sum(x["pnl"] for x in state.get("hist", []) if ist(x["end"], "%Y-%m-%d") == day_now)
    day_stop = day_pnl <= -CFG["daily_loss_usd"]
    if day_stop and state.get("daystop") != day_now:
        state["daystop"] = day_now
        send(f"🛑 Aaje kul nuksan {money(day_pnl)} - divas ni maryada ({money(-CFG['daily_loss_usd'])}) puri.\n"
             f"Aaje have koi navo signal nahi. Kale fari.")

    views, Ds = {}, {}
    for m in MKTS:
        st = state.setdefault(m, {})
        try:
            D = prep(load(m, eur=bool(OPT.get("dxy"))))
            Ds[m] = D
            st["err"] = 0
        except Exception as e:
            print(m, "data error:", e)
            st["err"] = st.get("err", 0) + 1
            if st["err"] == 4:
                send(f"⚠️ {m}: data nathi malto (4 vaar lagatar). Karan: {str(e)[:150]}")
            continue

        # ---- follow open trade ----
        tr = st.get("open")
        if tr:
            L = D[tr["tf"]]
            for k, c in enumerate(L["cs"]):
                if L["ct"][k] <= tr["last_ct"]:
                    continue
                tr["last_ct"] = L["ct"][k]
                ev = step(tr, c, L["e50"][k])
                if ev and ev[0] == "part":
                    send(f"✂️ {m} {('BUY' if tr['dir'] == 1 else 'SELL')} ({tr['tf']}): {CFG['partial_at_r']}R pahonchyo!\n"
                         f"👉 ARDHO trade (50%) band karo @ {ev[1]:.2f}\n👉 Baki trade nu SL have {tr['sl']:.2f} "
                         f"(bhav aagal jashe tem bot SL pachhal khasedshe)")
                elif ev and ev[0] == "be":
                    send(f"🟡 {m} {('BUY' if tr['dir'] == 1 else 'SELL')} ({tr['tf']}): 1R nafo thayo!\n"
                         f"👉 SL have ENTRY par khasedo: {tr['sl']:.2f}\nHave aa trade ma nuksan nahi thay.")
                elif ev and ev[0] == "exit":
                    close_trade(state, st, tr, ev[1], ev[2], L["ct"][k])
                    break

        # ---- 📍 entry haju valid? (signal pachhi ekvaar) ----
        tr = st.get("open")
        if tr and not tr.get("chk") and t_now >= tr["ct"] + 600 and D["5m"]["cs"]:
            tr["chk"] = True
            px = D["5m"]["cs"][-1]["c"]
            dr = (px - tr["entry"]) * tr["dir"] / tr["r"] if tr["r"] else 0
            if -0.3 <= dr <= 0.3:
                msg = "✅ Bhav haju entry ni najik chhe - trade levo hoy to thik chhe."
            elif dr > 0.3:
                msg = (f"⚠️ Bhav entry thi aagal nikli gayo ({dr:+.1f}R). Have levo to SL door ane target najik - "
                       f"chhodi devu saru.")
            else:
                msg = f"⚠️ Bhav SL taraf gayo ({dr:+.1f}R). Levo hoy to dhyan, SL najik chhe."
            send(f"📍 {m} {('BUY' if tr['dir'] == 1 else 'SELL')} ({tr['tf']}) entry check: bhav have {px:.2f} "
                 f"(entry {tr['entry']:.2f})\n{msg}")

        # ---- 🔔 bhav alert ----
        if D["5m"]["cs"]:
            keep = []
            for al in state.get("alerts", []):
                if al["m"] != m:
                    keep.append(al)
                    continue
                cs5 = [c for c in D["5m"]["cs"] if c["t"] + 300 > al["t"]]
                px = D["5m"]["cs"][-1]["c"]
                if not al.get("dir"):
                    al["dir"] = 1 if px < al["p"] else -1
                hit = any((c["h"] >= al["p"]) if al["dir"] == 1 else (c["l"] <= al["p"]) for c in cs5)
                if hit:
                    send(f"🔔 ALERT: {m} {al['p']} pahonchyo! Bhav have {px:.2f}\n/check lakhi ne market juo.")
                else:
                    keep.append(al)
            state["alerts"] = keep

        # ---- 📈 Asia range tutyo? ----
        S15 = D["15m"]
        if S15["cs"] and t_now - S15["ct"][-1] < 3 * 3600:
            Tl = S15["ct"][-1]
            lo_open = sess_open("London", Tl)
            if lo_open <= Tl <= lo_open + 12 * 3600:
                ar = asia_range(D, Tl)
                dkey = ist(lo_open, "%Y-%m-%d")
                done = st.setdefault("asia", {})
                if done.get("day") != dkey:
                    done.clear()
                    done["day"] = dkey
                if ar:
                    px = S15["cs"][-1]["c"]
                    for dname, cond, lvl in (("up", px > ar[0], ar[0]), ("dn", px < ar[1], ar[1])):
                        if cond and not done.get(dname):
                            done[dname] = True
                            b = bias_at(D, ("4h", "1d"), Tl)
                            same = (b == 1 and dname == "up") or (b == -1 and dname == "dn")
                            send(f"📈 {m}: Asia range {'UPAR' if dname == 'up' else 'NICHE'} tutyo ({lvl:.2f}). Bhav {px:.2f}\n"
                                 + ("Mota trend ni baju j chhe 👍" if same else "⚠️ Mota trend ni ulti baju - khoti chaal hoi shake.")
                                 + "\nAa fakt mahiti chhe, signal nahi.")

        # ---- 📅 ROJ 1 TRADE: Daily trend ni disha ma, London open (13:30 IST) ----
        dd = st.get("d_open")
        if dd:
            L = D["15m"]
            for k, c in enumerate(L["cs"]):
                if L["ct"][k] <= dd["last_ct"]:
                    continue
                dd["last_ct"] = L["ct"][k]
                ev = step(dd, c, None)
                if ev and ev[0] == "exit":
                    p = pnl_of(dd, ev[1])
                    rm = p / dd["risk_usd"] if dd["risk_usd"] else 0
                    res = result_of(rm)
                    dh = state.setdefault("dhist", [])
                    dh.append({"id": dd["id"], "mkt": m, "tf": "1d", "dir": dd["dir"], "res": res, "pnl": round(p, 2),
                               "R": round(rm, 2), "t": dd["t"], "end": L["ct"][k], "grade": "D1",
                               "taken": state.get("taken", {}).get(dd["id"])})
                    del dh[:-500]
                    st["d_open"] = None
                    sd = stats(dh)
                    why = "Divas puro ⏰ (02:30 IST)" if "Samay" in ev[2] else ev[2]
                    send(f"📅 ROJ 1 TRADE {'✅ WIN' if res == 'WIN' else '❌ LOSS' if res == 'LOSS' else '➖ lagbhag 0'}  {m} "
                         f"{'BUY' if dd['dir'] == 1 else 'SELL'}\n{why}\n"
                         f"Entry {dd['entry']:.2f} → Exit {ev[1]:.2f} | {money(p)} ({rm:+.2f}R)\n"
                         f"(Demo ma pan trade band karo)\n"
                         f"📅 Hisaab: {sd['n']} trade | ✓{sd['w']} ✗{sd['l']} | PF {sd['pf']:.2f} | {money(sd['net'])}")
                    break
        for d1s in (("London", "NY") if not OPT.get("limits") else ("London",)):
          if OPT.get("d1") and m in CFG["d1_mkts"] and D["15m"]["cs"] and t_now - D["15m"]["ct"][-1] < 3 * 3600:
            so = day_open(d1s, t_now)
            dkey = d1s + ist(so, "%Y-%m-%d")
            if so + 15 * 60 <= t_now <= so + 75 * 60 and st.get("d_day_" + d1s) != dkey:
                st["d_day_" + d1s] = dkey
                L = D["15m"]
                ks = [k for k, c in enumerate(L["cs"]) if c["t"] == so]
                H = D["1h"]
                kh = idx_at(H, so)
                d = _dir(D["1d"], idx_at(D["1d"], so))
                a = H["atr"][kh] if kh >= 0 else None
                if not ks or not a or d == 0:
                    send(f"📅 {m} ({d1s}): aaje trade nathi ({'trend sapaat' if d == 0 else 'data nathi'}).")
                elif news_block(state, so):
                    send(f"📅 {m}: aaje {d1s} open vakhte moTa news chhe -> trade nahi.")
                else:
                    k0 = ks[0]
                    entry = L["cs"][k0]["o"]
                    sl = entry - d * CFG["d1_sl_atr"] * a
                    r = abs(entry - sl)
                    q = CFG["d1_lot"] * (100 if m == "GOLD" else 1)
                    sig = {"mkt": m, "tf": "1d", "dir": d, "entry": entry, "sl": sl, "tp": entry + d * 1e9 * r, "r": r,
                           "grade": "D1", "t": so, "ct": so, "q": q, "orb": True}
                    if st.get("d_open"):
                        info_signal(m, f"{d1s} open", sig, "📅 savar no Roj trade haju chalu chhe")
                        continue
                    dd = new_trade(sig)
                    dd.update({"id": f"D{m}{so}", "tstop": day_close_ts(so), "tf_sec": 900, "partial": False,
                               "nobe": True, "last_ct": so})
                    st["d_open"] = dd
                    px = L["cs"][-1]["c"]
                    late = (px - entry) * d / r
                    send_buttons(f"📅 ROJ TRADE (Daily trend, {d1s} open {ist(so, '%H:%M')} IST)\n"
                                 f"{'🟢 BUY' if d == 1 else '🔴 SELL'}  {m}\n"
                                 f"Karan: Daily candle EMA50 ni {'upar' if d == 1 else 'niche'} -> aaje fakt {'BUY' if d == 1 else 'SELL'}\n\n"
                                 f"Entry ~ {entry:.2f} ({ist(so, '%H:%M')} IST no bhav)\n"
                                 f"SL    {sl:.2f}  (-${r * q:.2f})\n"
                                 f"Target: koi fix nathi - DIVAS NA ANTE band (02:30 IST)\n"
                                 f"Size  {CFG['d1_lot']} lot\n\n"
                                 f"Atyare bhav {px:.2f} ({late:+.1f}R entry thi)"
                                 + ("\n⚠️ Bhav entry thi door nikli gayo - have levo to risk badlay, chhodvu saru." if abs(late) > 0.4 else "")
                                 + "\n⚠️ Fakt Demo ma. TradingView KDT jevo j niyam.",
                                 [{"text": "✅ Me trade lidho", "callback_data": "take:" + dd["id"]},
                                  {"text": "❌ Na lidho", "callback_data": "skip:" + dd["id"]}])

        # ---- ⚡ 8 TRADE: Daily trend ni disha ma dar kalake 1 entry (13:30 ... 20:30 IST) ----
        opens = st.setdefault("d8", [])
        L = D["15m"]
        still = []
        for tr8 in opens:
            closed = False
            for k, c in enumerate(L["cs"]):
                if L["ct"][k] <= tr8["last_ct"]:
                    continue
                tr8["last_ct"] = L["ct"][k]
                ev = step(tr8, c, None)
                if ev and ev[0] == "exit":
                    p = pnl_of(tr8, ev[1])
                    rm = p / tr8["risk_usd"] if tr8["risk_usd"] else 0
                    res = result_of(rm)
                    h8 = state.setdefault("d8hist", [])
                    h8.append({"id": tr8["id"], "mkt": m, "tf": "1h", "dir": tr8["dir"], "res": res, "pnl": round(p, 2),
                               "R": round(rm, 2), "t": tr8["t"], "end": L["ct"][k], "grade": "D8",
                               "taken": state.get("taken", {}).get(tr8["id"])})
                    del h8[:-800]
                    s8 = stats(h8)
                    send(f"⚡ {tr8.get('slot', '')} {'✅ WIN' if res == 'WIN' else '❌ LOSS' if res == 'LOSS' else '➖ 0'}  {m} "
                         f"{'BUY' if tr8['dir'] == 1 else 'SELL'} | {'Divas puro' if 'Samay' in ev[2] else ev[2]}\n"
                         f"{tr8['entry']:.2f} → {ev[1]:.2f} | {money(p)} ({rm:+.2f}R)\n"
                         f"⚡ 8-trade hisaab: {s8['n']} | ✓{s8['w']} ✗{s8['l']} | PF {s8['pf']:.2f} | {money(s8['net'])}")
                    closed = True
                    break
            if not closed:
                still.append(tr8)
        st["d8"] = still
        if OPT.get("d8") and m in CFG["d1_mkts"] and L["cs"] and t_now - L["ct"][-1] < 3 * 3600:
            base = day_open("London", t_now)
            done8 = st.setdefault("d8_done", [])
            d = _dir(D["1d"], idx_at(D["1d"], base))
            H = D["1h"]
            for j in range(CFG["d8_slots"]):
                so8 = base + j * 3600
                key = f"{m}{so8}"
                if key in done8 or not (so8 + 10 * 60 <= t_now <= so8 + 75 * 60):
                    continue
                done8.append(key)
                if d == 0 or news_block(state, so8):
                    continue
                ks = [k for k, c in enumerate(L["cs"]) if c["t"] == so8]
                kh = idx_at(H, so8)
                a = H["atr"][kh] if kh >= 0 else None
                if not ks or not a:
                    continue
                entry = L["cs"][ks[0]]["o"]
                sl = entry - d * CFG["d1_sl_atr"] * a
                r = abs(entry - sl)
                q = CFG["d8_lot"] * (100 if m == "GOLD" else 1)
                sig = {"mkt": m, "tf": "1h", "dir": d, "entry": entry, "sl": sl, "tp": entry + d * 1e9 * r, "r": r,
                       "grade": "D8", "t": so8, "ct": so8, "q": q, "orb": True}
                tr8 = new_trade(sig)
                slot = f"#{j + 1}/8 {ist(so8, '%H:%M')}"
                tr8.update({"id": f"E{m}{so8}", "tstop": day_close_ts(base), "tf_sec": 900, "partial": False,
                            "nobe": True, "last_ct": so8, "slot": slot})
                st["d8"].append(tr8)
                px = L["cs"][-1]["c"]
                late = (px - entry) * d / r
                send_buttons(f"⚡ 8-TRADE {slot} IST  {'🟢 BUY' if d == 1 else '🔴 SELL'}  {m}\n"
                             f"Entry ~ {entry:.2f} | SL {sl:.2f} (-${r * q:.2f}) | exit divas na ante\n"
                             f"Atyare {px:.2f} ({late:+.1f}R)" + (" ⚠️ door nikli gayo" if abs(late) > 0.4 else "")
                             + f"\n({len(st['d8'])} chalu) | ⚠️ TEST - backtest baki, fakt Demo",
                             [{"text": "✅ Lidho", "callback_data": "take:" + tr8["id"]},
                              {"text": "❌ Na lidho", "callback_data": "skip:" + tr8["id"]}])
            del done8[:-40]

        # ---- 🕐 ORB lane ----
        oo = st.get("o_open")
        if oo:
            L = D["15m"]
            for k, c in enumerate(L["cs"]):
                if L["ct"][k] <= oo["last_ct"]:
                    continue
                oo["last_ct"] = L["ct"][k]
                ev = step(oo, c, None)
                if ev and ev[0] == "exit":
                    p = pnl_of(oo, ev[1])
                    rm = p / oo["risk_usd"] if oo["risk_usd"] else 0
                    res = result_of(rm)
                    oh = state.setdefault("ohist", [])
                    oh.append({"id": oo["id"], "mkt": m, "tf": "15m", "dir": oo["dir"], "res": res, "pnl": round(p, 2),
                               "R": round(rm, 2), "t": oo["t"], "end": L["ct"][k], "grade": "ORB", "sess": oo.get("sess"),
                               "taken": state.get("taken", {}).get(oo["id"])})
                    del oh[:-500]
                    st["o_open"] = None
                    so_ = stats(oh)
                    send(f"🕐 ORB {'✅ WIN' if res == 'WIN' else '❌ LOSS' if res == 'LOSS' else '➖ BE'}  {m} "
                         f"{'BUY' if oo['dir'] == 1 else 'SELL'} ({oo.get('sess', '')})\n{ev[2]}\n"
                         f"Entry {oo['entry']:.2f} → Exit {ev[1]:.2f} | {money(p)} ({rm:+.2f}R)\n"
                         f"🕐 ORB hisaab: {so_['n']} trade | ✓{so_['w']} ✗{so_['l']} | PF {so_['pf']:.2f} | {money(so_['net'])}")
                    break
        if OPT.get("orb") and not st.get("o_open") and D["15m"]["cs"] and t_now - D["15m"]["ct"][-1] < 3 * 3600:
            odone = st.setdefault("orb_done", [])
            for sname in SESS:
                so = sess_open(sname, t_now)
                key = f"{sname}{ist(so, '%Y%m%d')}"
                if key in odone or not (so + CFG["orb_min"] * 60 < t_now <= so + CFG["orb_window_h"] * 3600 + 1800):
                    continue
                sig = orb_signal(m, D, so, t_now)
                if not sig:
                    if t_now > so + CFG["orb_window_h"] * 3600:
                        odone.append(key)
                    continue
                odone.append(key)
                if t_now - sig["ct"] > 40 * 60 or news_block(state, sig["ct"]):
                    continue
                oo = new_trade(sig)
                oo.update({"id": f"O{m}{sig['t']}", "sess": sname, "tstop": so + CFG["orb_tstop_h"] * 3600, "tf_sec": 900})
                st["o_open"] = oo
                send_buttons(f"🕐 ORB signal ({sname} open) - nano trade\n"
                             f"{'🟢 BUY' if sig['dir'] == 1 else '🔴 SELL'}  {m}  •  15m\n"
                             f"Range: {sig['rlo']:.2f} - {sig['rhi']:.2f} (pehli {CFG['orb_min']} min)\n"
                             f"Entry ~ {sig['entry']:.2f} | SL {sig['sl']:.2f} (-${sig['r'] * sig['q']:.2f}) | "
                             f"TP {sig['tp']:.2f} (+${abs(sig['tp'] - sig['entry']) * sig['q']:.2f})\n"
                             f"Size {CFG['orb_lot']} lot | {CFG['orb_tstop_h']} kalak pachhi jaate band\n"
                             "⚠️ Demo ma. Fakt nano risk.",
                             [{"text": "✅ Me lidho", "callback_data": "take:" + oo["id"]},
                              {"text": "❌ Na lidho", "callback_data": "skip:" + oo["id"]}])
                break
            del odone[:-20]

        # ---- new signals ----
        seen = st.setdefault("seen", {})
        today = ist(t_now, "%Y-%m-%d")
        if st.get("lday") != today:
            st["lday"], st["lstreak"] = today, 0
        for tf in CFG["live_tfs"].get(m, ()):
            L = D[tf]
            if not L["cs"]:
                continue
            newest = L["ct"][-1]
            if tf not in seen:
                seen[tf] = newest
                continue
            cand = [k for k in range(len(L["cs"])) if L["ct"][k] > seen[tf] and L["ct"][k] >= t_now - CFG["fresh_min"] * 60]
            seen[tf] = max(seen[tf], newest)
            if (OPT.get("limits") and (st["lstreak"] >= CFG["loss_streak_stop"] or t_now < st.get("cool_until", 0)
                                       or day_stop)) or state.get("disabled", {}).get(f"{m}_{tf}"):
                continue
            for k in reversed(cand):
                sig = signal_at(m, tf, D, k)
                if not sig or sig["grade"] not in CFG["grades"]:
                    continue
                nb = news_block(state, sig["ct"])
                if nb:
                    print(m, tf, "signal skipped (news):", nb)
                    continue
                if st.get("open"):
                    info_signal(m, tf, sig, f"{m} ma bijo trade chalu chhe")
                    break
                tr = new_trade(sig)
                tr["id"] = f"{m}{tf}{sig['t']}"
                st["open"] = tr
                q = qty(m)
                side = "🟢 BUY" if sig["dir"] == 1 else "🔴 SELL"
                send_photo(make_chart(L, k, sig, m))
                send_buttons(f"{side}  {m}  •  {tf}  •  Grade {sig['grade']}\n"
                     f"Candle: {ist(sig['ct'])} IST\n\n"
                     f"Entry ~ {sig['entry']:.2f}\n"
                     f"SL     {sig['sl']:.2f}   (-${sig['r'] * q:.2f})\n"
                     f"TP     {sig['tp']:.2f}   (+${abs(sig['tp'] - sig['entry']) * q:.2f})  = {sig['rr']:.1f}R\n"
                     f"Target: {sig['tlabel']}\n"
                     f"Size   {size_txt(m)}\n"
                     f"Karan: {', '.join(sig['why']) or '-'}\n"
                     f"1R nafo thay etle SL entry par khasedvo.\n\n"
                     + stats_block(state.get("hist", [])) +
                     "\n⚠️ Demo ma lo. Bhav entry thi door gayo hoy to chhodi do.\n👇 Trade lidho ke nahi, button dabavo:",
                     [{"text": "✅ Me trade lidho", "callback_data": "take:" + tr["id"]},
                      {"text": "❌ Na lidho", "callback_data": "skip:" + tr["id"]}])
                break

        # ---- 🧪 TEST lane: 5m + Grade C (alag hisaab) ----
        if CFG["test_mode"]:
            to = st.get("t_open")
            if to:
                L = D[to["tf"]]
                for k, c in enumerate(L["cs"]):
                    if L["ct"][k] <= to["last_ct"]:
                        continue
                    to["last_ct"] = L["ct"][k]
                    ev = step(to, c, L["e50"][k])
                    if ev and ev[0] == "exit":
                        close_test(state, st, to, ev[1], ev[2], L["ct"][k])
                        break
            tseen = st.setdefault("t_seen", {})
            for tf in TFS:
                L = D[tf]
                if not L["cs"]:
                    continue
                newest = L["ct"][-1]
                if tf not in tseen:
                    tseen[tf] = newest
                    continue
                cand = [k for k in range(len(L["cs"])) if L["ct"][k] > tseen[tf] and L["ct"][k] >= t_now - CFG["fresh_min"] * 60]
                tseen[tf] = max(tseen[tf], newest)
                for k in reversed(cand):
                    sig = signal_at(m, tf, D, k)
                    if not sig or sig["grade"] not in CFG["test_grades"]:
                        continue
                    if tf in CFG["live_tfs"].get(m, ()) and sig["grade"] in CFG["grades"]:
                        continue  # aa saacho signal chhe, upar mokli didho
                    if news_block(state, sig["ct"]):
                        continue
                    if st.get("t_open"):
                        info_signal(m, tf, sig, "🧪 TEST no bijo trade chalu chhe")
                        break
                    to = new_trade(sig)
                    to["id"] = f"T{m}{tf}{sig['t']}"
                    st["t_open"] = to
                    q = qty(m)
                    th = stats(state.get("thist", []))
                    send_buttons(f"🧪 TEST signal (saacho nahi)\n{'🟢 BUY' if sig['dir'] == 1 else '🔴 SELL'}  {m}  •  {tf}  •  Grade {sig['grade']}\n"
                                 f"Entry ~ {sig['entry']:.2f} | SL {sig['sl']:.2f} (-${sig['r'] * q:.2f}) | "
                                 f"TP {sig['tp']:.2f} (+${abs(sig['tp'] - sig['entry']) * q:.2f})\n"
                                 f"🧪 TEST hisaab: {th['n']} trade | PF {th['pf']:.2f} | {money(th['net'])}\n"
                                 "⚠️ Backtest ma aava signal nuksan ma hata. Fakt Demo/jova mate.",
                                 [{"text": "✅ Me lidho", "callback_data": "take:" + to["id"]},
                                  {"text": "❌ Na lidho", "callback_data": "skip:" + to["id"]}])
                    break

        try:
            views[m] = market_view(m, D, state, t_now)
        except Exception as e:
            print(m, "view error:", e)

    # ---- 🕐 session plan (open thi ~15 min pehla) ----
    if Ds:
        sp = state.setdefault("splan", {})
        for sname in SESS:
            so = sess_open(sname, t_now)
            dkey = ist(so, "%Y-%m-%d")
            if so - 35 * 60 <= t_now <= so + 5 * 60 and sp.get(sname) != dkey:
                sp[sname] = dkey
                send(session_plan(sname, Ds, state, t_now))

    # ---- /check reply ----
    if want_check:
        if views:
            vs = [v[1] for v in views.values()]
            head = ("✅ Ha - niyam pramane setup chhe (signal message juo)" if "yes" in vs else
                    "🟡 Haju nahi, pan setup najik chhe - najar rakho" if "near" in vs else
                    "⛔ Na - atyare apda niyam pramane trade nathi")
            send(f"🔎 Market check ({ist(t_now)} IST)\n{head}\n\n" + "\n\n".join(v[0] for v in views.values())
                 + "\n\n" + news_today_txt(state, t_now)
                 + "\nℹ️ Aa apda niyamo nu result chhe, guarantee ke salah nahi.")
        else:
            send("🔎 Market check: data nathi malyo, thodi vaar pachhi fari lakho.")

    # ---- daily / weekly messages ----
    now_i = dt.datetime.fromtimestamp(t_now, IST)
    day = now_i.strftime("%Y-%m-%d")
    hist = state.get("hist", [])
    if first:
        send("✅ Kentlin Trade Alerts v4.3 chalu thayo!\n📅 Roj trade - GOLD, London 13:30 + NY 18:30 IST (Daily trend)\n⚡ 8-trade: 13:30-20:30 dar kalake 1 (0.01 lot, TEST)\n☀️ Savare j kahe: aaje BUY ke SELL\n📣 Trade chalu hoy to pan nava signal aavshe (limit nathi)\nBTC 1H+15m | GOLD 15m | Grade A/B\n🧪 TEST: 5m + Grade C\n☀️ 9 vage Market Plan | 🕐 Session plan | 📈 Asia alert\n📍 Entry check | 🔔 /alert | 🧠 loss karan | 📓 Ravivar journal\n⚙️ /set - badhi settings jova\n"
             "Chart photo + 'Me trade lidho' button + news chetavani\nCommands: /stats  /status  /enable")
    else:
        if state.get("ping") != day and now_i.hour >= 9:
            state["ping"] = day
            todays = [f"• {ist(t, '%H:%M')} IST - {title}" for t, title in state.get("news", {}).get("events", [])
                      if ist(t, "%Y-%m-%d") == day]
            news_txt = ("📰 Aaj na US news (aagal-pachhal 30 min trade nahi):\n" + "\n".join(todays)) if todays else "📰 Aaje koi moTa US news nathi."
            plan = "\n\n".join(v[0] for v in views.values())
            pvs = "\n".join(p for p in (d1_preview(mm, DD, t_now) for mm, DD in Ds.items()) if p)
            send("☀️ Good morning - aaj no Market Plan\n(apda niyamo pramane, salah nahi)\n\n" + (pvs + "\n\n" if pvs else "") + plan + "\n\n"
                 + news_txt + "\n\n" + stats_block(hist))
        if state.get("night") != day and (now_i.hour, now_i.minute) >= (22, 30):
            state["night"] = day
            today_h = [x for x in hist if ist(x["end"], "%Y-%m-%d") == day]
            s = stats(today_h)
            send(f"🌙 Aaj no hisaab ({now_i.strftime('%d-%m')})\n"
                 f"Aaje: {s['n']} trade | ✓{s['w']} ✗{s['l']} ={s['be']} | {money(s['net'])}\n\n"
                 + full_report(hist, "📊 Atyar sudhi"))
        if now_i.weekday() == 6 and state.get("week") != day and now_i.hour >= 21:
            state["week"] = day
            wk = [x for x in hist if x["end"] >= t_now - 7 * 86400]
            send(full_report(wk, "🗓 Aa athvadiya nu result"))
            send(journal_text(state, t_now))
            send_photo(week_chart(state))

    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


# ======================= backtest =======================
def simulate(mkt, tf, D):
    L = D[tf]
    hist, tr = [], None
    lday, lstreak, cool = None, 0, 0
    for i in range(60, len(L["cs"])):
        T = L["ct"][i]
        if tr:
            ev = step(tr, L["cs"][i], L["e50"][i])
            if ev and ev[0] == "exit":
                p = pnl_of(tr, ev[1])
                rm = p / tr["risk_usd"]
                res = result_of(rm)
                hist.append({"mkt": mkt, "tf": tf, "res": res, "pnl": p, "R": rm, "end": T})
                day = ist(T, "%Y-%m-%d")
                if day != lday:
                    lday, lstreak = day, 0
                if res == "LOSS":
                    lstreak += 1
                    cool = T + CFG["cooldown_min"] * 60
                elif res == "WIN":
                    lstreak = 0
                tr = None
            continue
        day = ist(T, "%Y-%m-%d")
        if day != lday:
            lday, lstreak = day, 0
        if lstreak >= CFG["loss_streak_stop"] or T < cool:
            continue
        sig = signal_at(mkt, tf, D, i)
        if sig and sig["grade"] in CFG["grades"]:
            tr = new_trade(sig)
    return hist


def simulate_orb(mkt, D, sname):
    S = D["15m"]
    if len(S["cs"]) < 100:
        return []
    days = sorted({sess_open(sname, ct) for ct in S["ct"][60:]})
    hist = []
    for so in days:
        if so + CFG["orb_window_h"] * 3600 > S["ct"][-1]:
            continue
        sig = orb_signal(mkt, D, so, so + CFG["orb_window_h"] * 3600)
        if not sig:
            continue
        tr = new_trade(sig)
        tr.update({"tstop": so + CFG["orb_tstop_h"] * 3600, "tf_sec": 900, "partial": False})
        for k in range(sig["k"] + 1, len(S["cs"])):
            ev = step(tr, S["cs"][k], None)
            if ev and ev[0] == "exit":
                p = pnl_of(tr, ev[1])
                rm = p / tr["risk_usd"]
                hist.append({"mkt": mkt, "tf": "15m", "res": result_of(rm), "pnl": p, "R": rm, "end": S["ct"][k]})
                break
    return hist


def bt_line(name, h):
    s = stats(h)
    pf = "99+" if s["pf"] >= 99 else f"{s['pf']:.2f}"
    return f"{name + ': ' if name else ''}{s['n']} tr | win {s['wr']:.0f}% | PF {pf} | {money(s['net'])}"


def halves(h, t_mid):
    a = [x for x in h if x["end"] < t_mid]
    b = [x for x in h if x["end"] >= t_mid]
    return stats(a), stats(b)


def pfs(x):
    return "99+" if x["pf"] >= 99 else f"{x['pf']:.2f}"


def run_research(data):
    """same rules, few settings - kayu SETTING data na BEY bhaag ma saru chale chhe?"""
    keep = {k: CFG[k] for k in ("orb_min", "orb_rr", "orb_trend_tf", "be_at_r")}
    OPT.clear()
    OPT.update({k: False for k in CFG["flags"]})
    rows = []
    grid = [(m_, rr, tf, be) for m_ in (15, 30, 60) for rr in (1.5, 2.0, 3.0) for tf in ("4h",) for be in (1.0,)]
    grid += [(30, 2.0, "1d", 1.0), (30, 2.0, "4h", 99.0), (60, 2.0, "1d", 1.0)]
    for m_, rr, tf, be in grid:
        CFG.update({"orb_min": m_, "orb_rr": rr, "orb_trend_tf": tf, "be_at_r": be})
        allh = []
        for m, D in data.items():
            for sname in SESS:
                allh += simulate_orb(m, D, sname)
        if not allh:
            continue
        ts = sorted(x["end"] for x in allh)
        a, b = halves(allh, ts[len(ts) // 2])
        s = stats(allh)
        ok = a["pf"] >= 1.1 and b["pf"] >= 1.1 and s["n"] >= 30
        rows.append((ok, s["pf"], f"{'✅' if ok else '  '}{m_}m {rr}R {tf}{' noBE' if be > 50 else ''}: "
                                  f"{s['n']}tr win {s['wr']:.0f}% PF {pfs(s)} | 1st {pfs(a)} 2nd {pfs(b)}"))
    CFG.update(keep)
    rows.sort(key=lambda r: (not r[0], -r[1]))
    lines = ["🔬 RESEARCH 4/4 - ORB na setting (BTC+GOLD, London+NY)",
             "Range | Target | trend | ... | PF (data no 1lo ardho / 2jo ardho)", ""]
    lines += [r[2] for r in rows]
    lines += ["", "✅ = BEY ardha ma PF 1.1+ ane 30+ trade (nasib nahi, majboot).",
              "Sauthi upar no ✅ setting saro. Ek pan ✅ na hoy to ORB pan haju sabit nathi."]
    send("\n".join(lines))



# ======================= TREND research (Daily trend) =======================
def day_open(name, T):
    """session start on the local date of T: London 08:00, NY 08:00 (1h candles par aave)"""
    tz = TZ_LON if name == "London" else TZ_NY
    if tz is None:
        d = dt.datetime.fromtimestamp(T, dt.timezone.utc).date()
        return int(dt.datetime(d.year, d.month, d.day, 8 if name == "London" else 13, tzinfo=dt.timezone.utc).timestamp())
    d = dt.datetime.fromtimestamp(T, tz).date()
    return int(dt.datetime(d.year, d.month, d.day, 8, 0, tzinfo=tz).timestamp())


def day_close_ts(T):
    tz = TZ_NY
    if tz is None:
        d = dt.datetime.fromtimestamp(T, dt.timezone.utc).date()
        return int(dt.datetime(d.year, d.month, d.day, 21, tzinfo=dt.timezone.utc).timestamp())
    d = dt.datetime.fromtimestamp(T, tz).date()
    return int(dt.datetime(d.year, d.month, d.day, 16, 0, tzinfo=tz).timestamp())


def simulate_day1(mkt, D, sname, tp_r=2.0, need4h=False, sl_atr=1.5):
    """divas no 1 trade: daily trend ni disha ma, session khule tyare entry"""
    H = D["1h"]
    if len(H["cs"]) < 100:
        return []
    starts = {}
    for k, c in enumerate(H["cs"]):
        so = day_open(sname, c["t"])
        if c["t"] == so and k > 20:
            starts[so] = k
    hist = []
    for so, k in sorted(starts.items()):
        d = _dir(D["1d"], idx_at(D["1d"], so))
        if d == 0:
            continue
        if need4h and _dir(D["4h"], idx_at(D["4h"], so)) != d:
            continue
        a = H["atr"][k - 1]
        if not a:
            continue
        entry = H["cs"][k]["o"]
        sl = entry - d * sl_atr * a
        r = abs(entry - sl)
        tp = entry + d * (tp_r * r if tp_r else 1e9 * r)
        sig = {"mkt": mkt, "tf": "1h", "dir": d, "entry": entry, "sl": sl, "tp": tp, "r": r, "grade": "D1",
               "t": H["cs"][k]["t"], "ct": H["cs"][k]["t"], "orb": True}
        tr = new_trade(sig)
        tr.update({"tstop": day_close_ts(so), "tf_sec": 3600, "partial": False})
        for j in range(k, len(H["cs"])):
            ev = step(tr, H["cs"][j], None)
            if ev and ev[0] == "exit":
                p = pnl_of(tr, ev[1])
                rm = p / tr["risk_usd"]
                hist.append({"mkt": mkt, "tf": "1h", "res": result_of(rm), "pnl": p, "R": rm, "end": H["ct"][j]})
                break
    return hist


def simulate_donchian(mkt, D, n_in=20, n_out=10):
    """shuddh daily trend following: 20 divas breakout, 2 ATR SL, 10 divas ulTo breakout par bahar"""
    S = D["1d"]
    cs = S["cs"]
    hist, tr = [], None
    for i in range(max(n_in, 20) + 1, len(cs)):
        c = cs[i]
        if tr:
            d = tr["dir"]
            if (d == 1 and c["l"] <= tr["sl"]) or (d == -1 and c["h"] >= tr["sl"]):
                px = tr["sl"]
            else:
                lo = min(x["l"] for x in cs[i - n_out:i])
                hi = max(x["h"] for x in cs[i - n_out:i])
                px = c["c"] if ((d == 1 and c["c"] < lo) or (d == -1 and c["c"] > hi)) else None
            if px is not None:
                p = pnl_of(tr, px)
                rm = p / tr["risk_usd"]
                hist.append({"mkt": mkt, "tf": "1d", "res": result_of(rm), "pnl": p, "R": rm, "end": S["ct"][i]})
                tr = None
            continue
        hh = max(x["h"] for x in cs[i - n_in:i])
        ll = min(x["l"] for x in cs[i - n_in:i])
        a = S["atr"][i]
        if not a:
            continue
        d = 1 if c["c"] > hh else -1 if c["c"] < ll else 0
        if d == 0:
            continue
        sl = c["c"] - d * 2 * a
        sig = {"mkt": mkt, "tf": "1d", "dir": d, "entry": c["c"], "sl": sl, "tp": c["c"] + d * 1e9,
               "r": 2 * a, "grade": "TF", "t": c["t"], "ct": S["ct"][i], "orb": True}
        tr = new_trade(sig)
    return hist


def simulate_day8(mkt, D, slots=8, lot=0.01):
    H = D["1h"]
    if len(H["cs"]) < 100:
        return []
    hist = []
    starts = {}
    for k, c in enumerate(H["cs"]):
        so = day_open("London", c["t"])
        if c["t"] == so and k > 20:
            starts[so] = k
    for so, k0 in sorted(starts.items()):
        d = _dir(D["1d"], idx_at(D["1d"], so))
        if d == 0:
            continue
        for j in range(slots):
            k = k0 + j
            if k >= len(H["cs"]) or H["cs"][k]["t"] != so + j * 3600:
                continue
            a = H["atr"][k - 1]
            if not a:
                continue
            entry = H["cs"][k]["o"]
            sl = entry - d * CFG["d1_sl_atr"] * a
            r = abs(entry - sl)
            q = lot * (100 if mkt == "GOLD" else 1)
            sig = {"mkt": mkt, "tf": "1h", "dir": d, "entry": entry, "sl": sl, "tp": entry + d * 1e9 * r, "r": r,
                   "grade": "D8", "t": so, "ct": so, "q": q, "orb": True}
            tr = new_trade(sig)
            tr.update({"tstop": day_close_ts(so), "tf_sec": 3600, "partial": False, "nobe": True})
            for jj in range(k, len(H["cs"])):
                ev = step(tr, H["cs"][jj], None)
                if ev and ev[0] == "exit":
                    p = pnl_of(tr, ev[1])
                    hist.append({"mkt": mkt, "tf": "1h", "res": result_of(p / tr["risk_usd"]), "pnl": p,
                                 "R": p / tr["risk_usd"], "end": H["ct"][jj]})
                    break
    return hist


def run_trend_research(data):
    OPT.clear()
    OPT.update({k: False for k in CFG["flags"]})
    keep_be = CFG["be_at_r"]
    lines = ["🔬 TREND RESEARCH 5/5 (lambo data)", ""]

    def row(name, h):
        if not h:
            return f"   {name}: trade nathi"
        ts = sorted(x["end"] for x in h)
        a, b = halves(h, ts[len(ts) // 2])
        s = stats(h)
        days = max(1.0, (ts[-1] - ts[0]) / 86400)
        ok = a["pf"] >= 1.1 and b["pf"] >= 1.1 and s["n"] >= 30
        return (f"{'✅' if ok else '  '}{name}: {s['n']}tr ({s['n'] / days * 7:.1f}/athvadiyu) win {s['wr']:.0f}% "
                f"PF {pfs(s)} {money(s['net'])} | 1st {pfs(a)} 2nd {pfs(b)}")

    lines.append("A) Divas no 1 trade (Daily trend ni disha):")
    allA = {}
    for sname in ("London", "NY"):
        for tp_r, lab in ((2.0, "2R"), (0, "divas ante band")):
            for be in (1.0, 99.0):
                CFG["be_at_r"] = be
                key = f"{sname} {lab}{'' if be < 50 else ' noBE'}"
                h = []
                for m, D in data.items():
                    hm = simulate_day1(m, D, sname, tp_r)
                    h += hm
                    allA.setdefault(key, {})[m] = hm
                lines.append(row(key, h))
    CFG["be_at_r"] = keep_be
    lines.append("   (market pramane, London 2R:)")
    for m in data:
        lines.append("   " + row(f"{m}", allA.get("London 2R", {}).get(m, [])))
    lines.append("")
    lines.append("A2) ⚡ 8-trade (dar kalake 1, 13:30-20:30 IST, 0.01 lot):")
    for m, D in data.items():
        lines.append(row(f"{m} 8-trade", simulate_day8(m, D)))
    lines.append("")
    lines.append("B) Shuddh Daily Trend Following (20 divas breakout):")
    CFG["be_at_r"] = 99.0
    hb = []
    for m, D in data.items():
        h = simulate_donchian(m, D)
        hb += h
        lines.append(row(f"{m} 1D", h))
    lines.append(row("KUL", hb))
    CFG["be_at_r"] = keep_be
    lines += ["", "✅ = data na BEY ardha ma PF 1.1+ ane 30+ trade.",
              "PF 1.0 thi niche = nuksan. Fee gani lidhi chhe."]
    send("\n".join(lines))



def run_backtest():
    data = {}
    for m in MKTS:
        try:
            data[m] = prep(load(m, deep=True))
        except Exception as e:
            send(f"🧪 BACKTEST: {m} data error - {str(e)[:150]}")
    # ---- 1) juna niyam, darek timeframe ----
    OPT.clear()
    OPT.update({k: False for k in CFG["flags"]})
    lines = ["🧪 BACKTEST 1/3 - apda niyam (news filter vagar)", ""]
    for m, D in data.items():
        for tf in TFS:
            L = D[tf]
            if len(L["cs"]) < 100:
                continue
            h = simulate(m, tf, D)
            days = (L["ct"][-1] - L["ct"][60]) / 86400
            live = "✅" if tf in CFG["live_tfs"].get(m, ()) else "  "
            lines.append(f"{live}{m} {tf} ({days:.0f}d): " + bt_line("", h))
    send("\n".join(lines))

    # ---- 2) navi sudharana: chalu timeframe par ----
    variants = [("Juna niyam", {}), ("+ Ardho nafo/trailing", {"partial": True}), ("+ Volatility filter", {"vol": True}),
                ("+ DXY filter (Gold)", {"dxy": True}), ("+ Badha 3", {"partial": True, "vol": True, "dxy": True})]
    lines = ["🧪 BACKTEST 2/3 - sudharana (BTC 1h+15m, GOLD 15m)", ""]
    has_eur = "GOLD" in data and "eur" in data["GOLD"] and len(data["GOLD"]["eur"]["cs"]) > 60
    for vname, fl in variants:
        OPT.clear()
        OPT.update({k: False for k in CFG["flags"]})
        OPT.update(fl)
        allh, per = [], []
        for m, D in data.items():
            for tf in CFG["live_tfs"].get(m, ()):
                if len(D[tf]["cs"]) < 100:
                    continue
                h = simulate(m, tf, D)
                allh += h
                ss = stats(h)
                per.append(f"{m} {tf} PF {'99+' if ss['pf'] >= 99 else format(ss['pf'], '.2f')}")
        lines.append(bt_line(vname, allh))
        lines.append("   " + " | ".join(per))
    if not has_eur:
        lines.append("\n(DXY: EUR/USD data na malyo - DXY result juna jevu j)")
    lines.append("\nJe line nu PF 'Juna niyam' karta saru hoy e sudharo kaam no.")
    send("\n".join(lines))

    # ---- 3) ORB ----
    OPT.clear()
    OPT.update({k: False for k in CFG["flags"]})
    lines = ["🧪 BACKTEST 3/3 - ORB (pehli 30 min range tute, 0.02 lot, 2R)", ""]
    allo = {True: [], False: []}
    for trend in (True, False):
        CFG["orb_trend"] = trend
        lines.append("Trend filter SATHE:" if trend else "\nTrend filter VAGAR:")
        for m, D in data.items():
            for sname in SESS:
                h = simulate_orb(m, D, sname)
                allo[trend] += h
                lines.append("  " + bt_line(f"{m} {sname}", h))
        lines.append("  " + bt_line("KUL", allo[trend]))
    CFG["orb_trend"] = True
    lines.append("\nPF 1.2 thi upar = saru | 1.0 thi niche = nuksan. Trade 30 thi ochha hoy to bharoso ochho.")
    send("\n".join(lines))
    try:
        run_research(data)
    except Exception as e:
        send(f"🔬 research error: {str(e)[:150]}")
    try:
        run_trend_research(data)
    except Exception as e:
        send(f"🔬 trend research error: {str(e)[:150]}")


if __name__ == "__main__":
    run_backtest() if MODE == "backtest" else run_live()
