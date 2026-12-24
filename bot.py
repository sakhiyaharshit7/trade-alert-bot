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
    "fresh_min": 20,             # do not send signals older than this
    "grades": ("A", "B"),        # which grades are sent
    "daily_loss_usd": 100.0,     # all markets together: -$100 in a day -> no more signals today
    "auto_off_min_trades": 30,   # after 30 trades on one market+timeframe ...
    "auto_off_pf": 0.9,          # ... PF below 0.9 -> that timeframe switches off
    "news_warn_min": 60,         # warning message about 1 hour before news
}
TFS = {   # timeframe: trend timeframes, level timeframe, max SL (gold $ / BTC %)
    "1h":  {"htf": ("1d", "1w"), "lvl": "4h", "maxsl": {"GOLD": 20.0, "BTC": 1.2}},
    "15m": {"htf": ("4h", "1d"), "lvl": "1h", "maxsl": {"GOLD": 10.0, "BTC": 0.6}},
    "5m":  {"htf": ("1h", "4h"), "lvl": "1h", "maxsl": {"GOLD": 6.0, "BTC": 0.4}},
}
SECS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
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
    tg("sendMessage", json_={"chat_id": CHAT_ID, "text": text[:4000],
                             "reply_markup": {"inline_keyboard": [buttons]}})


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


def twelve(name, size=300, _retry=True):
    if not TD_KEY:
        raise RuntimeError("TWELVEDATA_KEY missing")
    r = requests.get("https://api.twelvedata.com/time_series",
                     params={"symbol": "XAU/USD", "interval": TD_INT[name], "outputsize": size,
                             "apikey": TD_KEY, "timezone": "UTC", "order": "ASC"},
                     headers=UA, timeout=30)
    j = r.json()
    if j.get("status") != "ok" and "credits" in str(j.get("message", "")) and _retry:
        print("twelvedata: minute limit, 62 sec rah joie chhie...")
        time.sleep(62)
        return twelve(name, size, _retry=False)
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


def load(mkt, deep=False):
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
    q = qty(tr["mkt"])
    return (exit_px - tr["entry"]) * q * tr["dir"] - (tr["entry"] + exit_px) * q * FEE[tr["mkt"]]


def new_trade(sig):
    tr = dict(sig)
    tr.update({"be": False, "sl0": sig["sl"], "last_ct": sig["ct"], "risk_usd": sig["r"] * qty(sig["mkt"])})
    return tr


def step(tr, c, e50):
    """one closed candle of the trade timeframe -> None | ('be',) | ('exit', price, reason)"""
    d = tr["dir"]
    if (d == 1 and c["l"] <= tr["sl"]) or (d == -1 and c["h"] >= tr["sl"]):
        return ("exit", tr["sl"], "Entry par band (BE) - nuksan nahi" if tr["be"] else "Stop vaagyo ✗")
    if (d == 1 and c["h"] >= tr["tp"]) or (d == -1 and c["l"] <= tr["tp"]):
        return ("exit", tr["tp"], "Target malyu ✓")
    ev = None
    if not tr["be"] and ((d == 1 and c["h"] >= tr["entry"] + tr["r"] * CFG["be_at_r"]) or
                         (d == -1 and c["l"] <= tr["entry"] - tr["r"] * CFG["be_at_r"])):
        tr["be"] = True
        tr["sl"] = tr["entry"] * (1 + d * 2 * FEE[tr["mkt"]])
        ev = ("be",)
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


def run_live():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except Exception:
        state = {}
    first = state.get("ver") != "v3.3"
    state["ver"] = "v3.3"
    t_now = now_ts()
    refresh_news(state)

    for kind, cmd in read_commands(state):
        if kind == "cb":
            act, _, tid = cmd.partition(":")
            took = act == "take"
            state.setdefault("taken", {})[tid] = took
            for x in state.get("hist", []):
                if x.get("id") == tid:
                    x["taken"] = took
            send("✅ Nodhi lidhu: tame aa trade " + ("LIDHO." if took else "NA lidho."))
            continue
        if cmd.startswith("/enable"):
            state["disabled"] = {}
            send("✅ Badha timeframe fari chalu karya.")
        elif cmd.startswith("/stats"):
            send(full_report(state.get("hist", []), "📊 Puro hisaab"))
        elif cmd.startswith("/status"):
            lines = ["📡 Bot chalu chhe."]
            for m in MKTS:
                o = state.get(m, {}).get("open")
                lines.append(f"{m}: " + (f"{'BUY' if o['dir'] == 1 else 'SELL'} ({o['tf']}) chalu @ {o['entry']:.2f}, SL {o['sl']:.2f}, TP {o['tp']:.2f}" if o else "koi trade nathi"))
            send("\n".join(lines))
        elif cmd.startswith("/start") or cmd.startswith("/help"):
            send("Commands:\n/stats - puro hisaab\n/status - chalu trade\n/enable - bandh thayela timeframe chalu\n(javab 15 min sudhi moDo aavi shake)")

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

    for m in MKTS:
        st = state.setdefault(m, {})
        try:
            D = prep(load(m))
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
                if ev and ev[0] == "be":
                    send(f"🟡 {m} {('BUY' if tr['dir'] == 1 else 'SELL')} ({tr['tf']}): 1R nafo thayo!\n"
                         f"👉 SL have ENTRY par khasedo: {tr['sl']:.2f}\nHave aa trade ma nuksan nahi thay.")
                elif ev and ev[0] == "exit":
                    close_trade(state, st, tr, ev[1], ev[2], L["ct"][k])
                    break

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
            if st.get("open") or st["lstreak"] >= CFG["loss_streak_stop"] or t_now < st.get("cool_until", 0) \
                    or day_stop or state.get("disabled", {}).get(f"{m}_{tf}"):
                continue
            for k in reversed(cand):
                sig = signal_at(m, tf, D, k)
                if not sig or sig["grade"] not in CFG["grades"]:
                    continue
                nb = news_block(state, sig["ct"])
                if nb:
                    print(m, tf, "signal skipped (news):", nb)
                    continue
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

    # ---- daily / weekly messages ----
    now_i = dt.datetime.fromtimestamp(t_now, IST)
    day = now_i.strftime("%Y-%m-%d")
    hist = state.get("hist", [])
    if first:
        send("✅ Kentlin Trade Alerts v3.3 chalu thayo!\nBTC 1H+15m | GOLD 15m (baki bandh) | Grade A/B signal\n"
             "Chart photo + 'Me trade lidho' button + news chetavani\nCommands: /stats  /status  /enable")
    else:
        if state.get("ping") != day and now_i.hour >= 9:
            state["ping"] = day
            todays = [f"• {ist(t, '%H:%M')} IST - {title}" for t, title in state.get("news", {}).get("events", [])
                      if ist(t, "%Y-%m-%d") == day]
            news_txt = ("📰 Aaj na US news (aagal-pachhal 30 min trade nahi):\n" + "\n".join(todays)) if todays else "📰 Aaje koi moTa US news nathi."
            send("☀️ Good morning - bot chalu chhe.\n" + news_txt + "\n\n" + stats_block(hist))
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


def run_backtest():
    lines = ["🧪 BACKTEST (news filter vagar)", ""]
    allh = []
    for m in MKTS:
        try:
            D = prep(load(m, deep=True))
        except Exception as e:
            lines.append(f"{m}: data error - {str(e)[:120]}")
            continue
        for tf in TFS:
            L = D[tf]
            if len(L["cs"]) < 100:
                continue
            h = simulate(m, tf, D)
            allh += h
            s = stats(h)
            days = (L["ct"][-1] - L["ct"][60]) / 86400
            lines.append(f"{m} {tf} ({days:.0f} divas): {s['n']} trade ({s['n'] / max(days, 1):.1f}/divas)\n"
                         f"   ✓{s['w']} ✗{s['l']} ={s['be']} | win {s['wr']:.0f}% | PF {s['pf']:.2f} | {money(s['net'])} | loss line {s['maxls']}")
    s = stats(allh)
    lines += ["", f"KUL: {s['n']} trade | win {s['wr']:.0f}% | PF {s['pf']:.2f} | {money(s['net'])}",
              "PF 1.2 thi upar = saru | 1.0 thi neeche = e timeframe chhodvo"]
    send("\n".join(lines))


if __name__ == "__main__":
    run_backtest() if MODE == "backtest" else run_live()
