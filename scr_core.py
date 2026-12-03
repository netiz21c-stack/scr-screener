#!/usr/bin/env python3
"""SCR 지표·봉 처리 코어 — 내부 엔진 `scr_v9_0_engine.py`(v9.0 / 대시보드 v18.1)와 **같은 수식**.

이 파일은 내부 엔진 파일을 수정·복사하지 않고, 그 안의 지표·봉 규칙만 **동일하게** 다시 구현한 것이다.
  · Stoch(5,3)  : `stoch_kd(candles, 5)` — raw %K 5봉 → 평활 3 → %D 3  (K=평활 %K, D=%D)
  · 빠른 %K      : `stoch_fast(candles, 5)` — 평활 없는 raw %K (1H·주봉 과열 판정용)
  · CCI(20)     : 전형가 (h+l+c)/3, sma20, 평균편차 0.015
  · SQZ(20)     : 원조 LazyBear Squeeze Momentum `linreg(close - avg(avg(hh20,ll20), sma(c,20)), 20, 0)`
  · RSI(14)     : Wilder 평활
  · SCR 3/3     : 스토캐 상향턴/20선돌파 + CCI 상향(<100) + SQZ 상향(<0) = bull 0~3, 대칭 bear 0~3
  · 과열 차단    : 1H 빠른 %K >= 85 · 주봉 빠른 %K(비평활) >= 80
  · SQZ Z1/Z2/Z3: 음수 파동 상승 반전 중 피크 대비 회복률 2/3·1/3 경계

시장별 봉 규칙
  · 미국 : 정규장 확정봉만(09:30~16:00 ET · :30 봉 · 16:00 애프터장 봉 제외 · 조기마감일 13:00 이후 제외)
           4H = Bar1 09:30~13:30 / Bar2 13:30~16:00, 진행 중 봉 제외
  · 국장 : KRX 정규장(09:00~15:30 KST) 확정봉. 야후 1H 봉은 09:00~14:00 6개봉이라 **마지막 봉(14:00)이
           14:00~15:30 을 덮도록** 그날 일봉 종가·고가·저가로 보정한다(일봉이 확정된 날만).
           4H = Bar1 09:00~12:00 / Bar2 12:00~15:30, 진행 중 봉 제외
"""
from __future__ import annotations

from datetime import datetime, timedelta, date as ddate
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
NY_TZ = ZoneInfo("America/New_York")

BAR_SETTLE_MIN = 20
BLOCK_H1 = 85.0
BLOCK_W1 = 80.0
D1_STOCH_MAX = 80.0
H4_STOCH_HOT = 85.0
SQZ_ZONE_EDGE_1, SQZ_ZONE_EDGE_2 = 2.0 / 3.0, 1.0 / 3.0

# VCP(변동성 축소 패턴) 임계값 — 미너비니 SEPA 트렌드 템플릿 + 피벗 돌파
VCP_PIVOT_N = 20          # 피벗 고점 = 직전 20거래일 고가(당일 제외)
VCP_W52 = 252             # 52주 = 252거래일
VCP_TIGHT_BBW = 0.80      # 최근 10일 BBW / 직전 50일 BBW <= 0.80 = 응축
VCP_TIGHT_RNG = 0.65      # 최근 10일 가격폭 / 직전 50일 가격폭 <= 0.65 = 응축
VCP_DRY = 0.90            # 직전 10일 평균 거래량 / 50일 평균 <= 0.90 = 거래량 마름
VCP_BRK_VOL = 1.4         # 돌파 당일 거래량 >= 1.4x (50일 평균)

# ------------------------------------------------------------------ 지표


def sma(vals, n):
    out = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def roll_max(vals, n):
    return [None if i < n - 1 else max(vals[i - n + 1:i + 1]) for i in range(len(vals))]


def roll_min(vals, n):
    return [None if i < n - 1 else min(vals[i - n + 1:i + 1]) for i in range(len(vals))]


def linreg_last(vals, n):
    out = [None] * len(vals)
    tmean = (n - 1) / 2.0
    denom = sum((j - tmean) ** 2 for j in range(n))
    for i in range(n - 1, len(vals)):
        w = vals[i - n + 1:i + 1]
        if any(v is None for v in w):
            continue
        wm = sum(w) / n
        slope = sum((j - tmean) * (w[j] - wm) for j in range(n)) / denom
        out[i] = wm + slope * tmean
    return out


def sqz_exact(candles, n=20):
    hh = roll_max([x["h"] for x in candles], n)
    ll = roll_min([x["l"] for x in candles], n)
    cc = [x["c"] for x in candles]
    mm = sma(cc, n)
    base = [None if (hh[i] is None or mm[i] is None) else ((hh[i] + ll[i]) / 2.0 + mm[i]) / 2.0
            for i in range(len(cc))]
    diff = [None if base[i] is None else cc[i] - base[i] for i in range(len(cc))]
    return linreg_last(diff, n)


def cci(candles, n=20):
    tp = [(x["h"] + x["l"] + x["c"]) / 3.0 for x in candles]
    m = sma(tp, n)
    out = [None] * len(candles)
    for i in range(n - 1, len(candles)):
        base = m[i]
        md = sum(abs(tp[j] - base) for j in range(i - n + 1, i + 1)) / n
        out[i] = 0.0 if md == 0 else (tp[i] - base) / (0.015 * md)
    return out


def stoch_kd(candles, k=5, smooth=3, d=3):
    raw = [None] * len(candles)
    for i in range(k - 1, len(candles)):
        w = candles[i - k + 1:i + 1]
        lo = min(x["l"] for x in w)
        hi = max(x["h"] for x in w)
        raw[i] = 50.0 if hi == lo else (candles[i]["c"] - lo) / (hi - lo) * 100.0
    K = [None] * len(candles)
    for i in range(len(candles)):
        w = [v for v in raw[max(0, i - smooth + 1): i + 1] if v is not None]
        if len(w) == smooth:
            K[i] = sum(w) / smooth
    D = [None] * len(candles)
    for i in range(len(candles)):
        w = [v for v in K[max(0, i - d + 1): i + 1] if v is not None]
        if len(w) == d:
            D[i] = sum(w) / d
    return K, D


def stoch_fast(candles, k=5):
    out = [None] * len(candles)
    for i in range(k - 1, len(candles)):
        w = candles[i - k + 1:i + 1]
        lo = min(x["l"] for x in w)
        hi = max(x["h"] for x in w)
        out[i] = 50.0 if hi == lo else (candles[i]["c"] - lo) / (hi - lo) * 100.0
    return out


def rsi(candles, period=14):
    if len(candles) <= period:
        return [None] * len(candles)
    gains, losses = [], []
    for i in range(1, len(candles)):
        d = candles[i]["c"] - candles[i - 1]["c"]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    out = [None] * period
    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period
    out.append(100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al))
    for i in range(period, len(gains)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period
        out.append(100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al))
    return out


def scr_series(candles):
    """SCR 점수 — 스토캐 상향턴/20선돌파 + CCI 상향 + 원조 SQZ 상향 = bull(0~3), 대칭 bear(0~3)."""
    K, D = stoch_kd(candles, 5)
    C = cci(candles, 20)
    Q = sqz_exact(candles, 20)
    n = len(candles)
    bull, bear = [0] * n, [0] * n
    for i in range(2, n):
        if None in (K[i], K[i - 1], D[i], D[i - 1], C[i], C[i - 1], Q[i], Q[i - 1]):
            continue
        st_bull = ((K[i - 1] <= 20 and K[i] > 20) or
                   (K[i] < 35 and K[i] > K[i - 1] and K[i] > D[i] and K[i - 1] <= D[i - 1]))
        st_bear = ((K[i - 1] >= 80 and K[i] < 80) or
                   (K[i] > 65 and K[i] < K[i - 1] and K[i] < D[i] and K[i - 1] >= D[i - 1]))
        bull[i] = int(st_bull) + int(C[i] > C[i - 1] and C[i] < 100) + int(Q[i] > Q[i - 1] and Q[i] < 0)
        bear[i] = int(st_bear) + int(C[i] < C[i - 1] and C[i] > -100) + int(Q[i] < Q[i - 1] and Q[i] > 0)
    return bull, bear, K, D, C, Q


def sqz_zone(qvals):
    """SQZ 음수 파동 3단계 구간 Z1/Z2/Z3 (상승 반전 중일 때만)."""
    vals = [v for v in (qvals or [])]
    if len(vals) < 3:
        return None
    cur, prev = vals[-1], vals[-2]
    if cur is None or prev is None or not (cur < 0.0 and prev < cur):
        return None
    peak = None
    for v in reversed(vals[:-1]):
        if v is None or v >= 0.0:
            break
        peak = v if peak is None else min(peak, v)
    if peak is None or peak >= 0.0:
        return None
    rem = cur / peak
    zone = "Z1" if rem > SQZ_ZONE_EDGE_1 else ("Z2" if rem >= SQZ_ZONE_EDGE_2 else "Z3")
    return dict(zone=zone, rem=round(rem, 4), peak=round(peak, 6), curr=round(cur, 6), prev=round(prev, 6))


def weekly_bars(rows_1d, tz=NY_TZ, now=None):
    """일봉 → ISO 주봉. 아직 끝나지 않은 이번 주 봉은 버린다(확정 주봉만)."""
    weeks, cur = [], None
    for x in rows_1d:
        d = datetime.fromtimestamp(int(x["t"]), tz)
        iso = d.isocalendar()
        wk = (iso[0], iso[1])
        if cur is None or wk != cur["wk"]:
            if cur is not None:
                weeks.append(cur)
            cur = dict(wk=wk, t=x["t"], o=x["o"], h=x["h"], l=x["l"], c=x["c"])
        else:
            cur["h"] = max(cur["h"], x["h"])
            cur["l"] = min(cur["l"], x["l"])
            cur["c"] = x["c"]
    if cur is not None:
        weeks.append(cur)
    if weeks and rows_1d:
        now = now if now is not None else datetime.now(tz)
        last = datetime.fromtimestamp(int(rows_1d[-1]["t"]), tz)
        if last.isocalendar()[:2] == now.isocalendar()[:2]:
            weeks = weeks[:-1]                      # 이번 주는 아직 진행 중
    return [dict(t=w["t"], o=w["o"], h=w["h"], l=w["l"], c=w["c"]) for w in weeks]


def monthly_bars(rows_1d, tz=NY_TZ, now=None):
    """일봉 → 월봉(달력 월). 아직 끝나지 않은 이번 달 봉은 버린다(확정 월봉만)."""
    months, cur = [], None
    for x in rows_1d:
        d = datetime.fromtimestamp(int(x["t"]), tz)
        key = (d.year, d.month)
        if cur is None or key != cur["key"]:
            if cur is not None:
                months.append(cur)
            cur = dict(key=key, t=x["t"], o=x["o"], h=x["h"], l=x["l"], c=x["c"])
        else:
            cur["h"] = max(cur["h"], x["h"])
            cur["l"] = min(cur["l"], x["l"])
            cur["c"] = x["c"]
    if cur is not None:
        months.append(cur)
    if months and rows_1d:
        now = now if now is not None else datetime.now(tz)
        last = datetime.fromtimestamp(int(rows_1d[-1]["t"]), tz)
        if (last.year, last.month) == (now.year, now.month):
            months = months[:-1]                    # 이번 달은 아직 진행 중
    return [dict(t=m["t"], o=m["o"], h=m["h"], l=m["l"], c=m["c"]) for m in months]


def weekly_stoch(rows_1d, tz=NY_TZ):
    """주봉 빠른 %K(5) — 진행 중인 이번 주 봉은 마지막 종가까지."""
    weeks, cur = [], None
    for x in rows_1d:
        iso = datetime.fromtimestamp(int(x["t"]), tz).isocalendar()
        wk = (iso[0], iso[1])
        if cur is None or wk != cur["wk"]:
            if cur is not None:
                weeks.append(cur)
            cur = dict(wk=wk, h=x["h"], l=x["l"], c=x["c"])
        else:
            cur["h"] = max(cur["h"], x["h"])
            cur["l"] = min(cur["l"], x["l"])
            cur["c"] = x["c"]
    if cur is not None:
        weeks.append(cur)
    if len(weeks) < 5:
        return None
    w = weeks[-5:]
    hh = max(x["h"] for x in w)
    ll = min(x["l"] for x in w)
    return 50.0 if hh == ll else (w[-1]["c"] - ll) / (hh - ll) * 100.0


def weekly_stoch_from_4h(c4, tz=NY_TZ):
    """4H 확정봉을 ISO 주로 묶어 각 4H 봉 시점의 주봉 빠른 %K(5) — 미래정보 0%."""
    weeks, cur, out = [], None, []
    for x in c4:
        iso = datetime.fromtimestamp(int(x["t"]), tz).isocalendar()
        wk = (iso[0], iso[1])
        if cur is None or wk != cur["wk"]:
            if cur is not None:
                weeks.append(cur)
            cur = dict(wk=wk, h=x["h"], l=x["l"], c=x["c"])
        else:
            cur["h"] = max(cur["h"], x["h"])
            cur["l"] = min(cur["l"], x["l"])
            cur["c"] = x["c"]
        win = (weeks[-4:] + [cur]) if len(weeks) >= 4 else (weeks + [cur])
        if len(win) >= 5:
            hh = max(z["h"] for z in win)
            ll = min(z["l"] for z in win)
            out.append(50.0 if hh == ll else (cur["c"] - ll) / (hh - ll) * 100.0)
        else:
            out.append(None)
    return out


# ------------------------------------------------------------------ 미국 달력
_HOL_CACHE = {}
_EC_CACHE = {}


def _nth_weekday(y, m, wd, n):
    d = datetime(y, m, 1).date()
    return d + timedelta(days=((wd - d.weekday()) % 7) + 7 * (n - 1))


def _last_weekday(y, m, wd):
    nxt = datetime(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1).date()
    d = nxt - timedelta(days=1)
    return d - timedelta(days=((d.weekday() - wd) % 7))


def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime(y, month, day).date()


def _observed(d):
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def us_market_holidays(y):
    if y in _HOL_CACHE:
        return _HOL_CACHE[y]
    out = {
        _observed(datetime(y, 1, 1).date()): "새해 첫날",
        _nth_weekday(y, 1, 0, 3): "마틴 루터 킹 데이",
        _nth_weekday(y, 2, 0, 3): "대통령의 날",
        _easter(y) - timedelta(days=2): "성금요일",
        _last_weekday(y, 5, 0): "메모리얼 데이",
        _observed(datetime(y, 6, 19).date()): "준틴스",
        _observed(datetime(y, 7, 4).date()): "독립기념일",
        _nth_weekday(y, 9, 0, 1): "노동절",
        _nth_weekday(y, 11, 3, 4): "추수감사절",
        _observed(datetime(y, 12, 25).date()): "크리스마스",
    }
    _HOL_CACHE[y] = out
    return out


def is_trading_day(day):
    return day.weekday() < 5 and day not in us_market_holidays(day.year)


def early_close_days(year):
    hol = us_market_holidays(year)
    out = [(_nth_weekday(year, 11, 3, 4) + timedelta(days=1)).isoformat()]
    xmas_eve = datetime(year, 12, 24).date()
    if xmas_eve.weekday() < 5 and xmas_eve not in hol:
        out.append(xmas_eve.isoformat())
    if datetime(year, 7, 4).weekday() in (1, 2, 3, 4):
        jul3 = datetime(year, 7, 3).date()
        if jul3 not in hol:
            out.append(jul3.isoformat())
    return sorted(dict.fromkeys(out))


def is_early_close(day):
    y = day.year
    if y not in _EC_CACHE:
        _EC_CACHE[y] = set(early_close_days(y))
    d = day.date() if isinstance(day, datetime) else day
    return d.isoformat() in _EC_CACHE[y]


# ------------------------------------------------------------------ 봉 처리
def _et(t):
    return datetime.fromtimestamp(int(t), NY_TZ)


def regular_1h_us(rows):
    """미국 정규장 1H 봉만 (09:30~16:00, :30 정렬, 16:00 애프터장 봉·조기마감 13:00 이후 제외)."""
    out = []
    for x in rows:
        d = _et(x["t"])
        tt = d.time()
        if d.weekday() >= 5 or tt < datetime.strptime("09:30", "%H:%M").time():
            continue
        if tt > datetime.strptime("16:00", "%H:%M").time():
            continue
        if d.hour == 16 and d.minute == 0:
            continue
        if d.minute != 30:
            continue
        if is_early_close(d.date()) and d.hour >= 13:
            continue
        out.append(x)
    return out


def agg_4h_us(rows_1h, now=None):
    buckets = {}
    for x in regular_1h_us(rows_1h):
        d = _et(x["t"])
        sess = 0 if d.time() < datetime.strptime("13:30", "%H:%M").time() else 1
        key = (d.date().toordinal(), sess)
        if key not in buckets:
            end = d.replace(hour=13 if sess == 0 else 16, minute=30 if sess == 0 else 0,
                            second=0, microsecond=0)
            buckets[key] = dict(end=int(end.timestamp()), rows=[x])
        else:
            buckets[key]["rows"].append(x)
    out = []
    for k in sorted(buckets):
        b = buckets[k]
        ch = b["rows"]
        out.append(dict(t=int(ch[0]["t"]), end_t=b["end"], o=ch[0]["o"],
                        h=max(i["h"] for i in ch), l=min(i["l"] for i in ch), c=ch[-1]["c"]))
    now = now if now is not None else datetime.now(NY_TZ).timestamp()
    while out and now < out[-1]["end_t"]:
        out.pop()
    return out


def regular_1h_kr(rows_1h, rows_1d, now=None):
    """국장 1H 봉 (09:00~15:30 KST) — 야후 1H 는 09:00~14:00 6개봉이라
    마지막 봉(14:00)이 14:00~15:30 구간을 덮도록 그날 **확정 일봉**의 종가·고가·저가로 보정한다.
    (일봉이 아직 확정 전인 날(장중)은 보정하지 않는다 — 그날 4H 봉은 어차피 진행 중으로 제외된다.)
    """
    in_sess = []
    for x in rows_1h:
        d = datetime.fromtimestamp(int(x["t"]), KST)
        tt = d.time()
        if d.weekday() >= 5:
            continue
        if tt < datetime.strptime("09:00", "%H:%M").time():
            continue
        if tt >= datetime.strptime("15:30", "%H:%M").time():
            continue
        in_sess.append(x)
    by_day = {}
    for x in in_sess:
        by_day.setdefault(datetime.fromtimestamp(int(x["t"]), KST).date(), []).append(x)
    now = now if now is not None else datetime.now(KST)
    daily = {}
    for x in rows_1d:
        daily[datetime.fromtimestamp(int(x["t"]), KST).date()] = x
    out = []
    for day in sorted(by_day):
        bars = sorted(by_day[day], key=lambda z: z["t"])
        dd = daily.get(day)
        # 그날 일봉이 확정(15:30 + 20분)된 뒤에만 마지막 봉을 보정한다.
        closed = datetime(day.year, day.month, day.day, 15, 50, tzinfo=KST) <= now
        if dd is not None and closed:
            last = bars[-1]
            prevs = bars[:-1]
            if prevs:
                if dd["h"] > max(b["h"] for b in prevs):
                    last["h"] = dd["h"]
                if dd["l"] < min(b["l"] for b in prevs):
                    last["l"] = dd["l"]
            last["c"] = dd["c"]
        out.extend(bars)
    return out


def agg_4h_kr(rows_1h, now=None):
    """국장 4H — Bar1 09:00~12:00 / Bar2 12:00~15:30, 진행 중 봉 제외."""
    buckets = {}
    for x in rows_1h:
        d = datetime.fromtimestamp(int(x["t"]), KST)
        sess = 0 if d.time() < datetime.strptime("12:00", "%H:%M").time() else 1
        key = (d.date().toordinal(), sess)
        if key not in buckets:
            end = d.replace(hour=12 if sess == 0 else 15, minute=0 if sess == 0 else 30,
                            second=0, microsecond=0)
            buckets[key] = dict(end=int(end.timestamp()), rows=[x])
        else:
            buckets[key]["rows"].append(x)
    out = []
    for k in sorted(buckets):
        b = buckets[k]
        ch = b["rows"]
        out.append(dict(t=int(ch[0]["t"]), end_t=b["end"], o=ch[0]["o"],
                        h=max(i["h"] for i in ch), l=min(i["l"] for i in ch), c=ch[-1]["c"]))
    now = now if now is not None else datetime.now(KST).timestamp()
    while out and now < out[-1]["end_t"]:
        out.pop()
    return out


def drop_open_daily_us(rows, now=None):
    if not rows:
        return rows
    now = now if now is not None else datetime.now(NY_TZ)
    last_day = _et(rows[-1]["t"]).date()
    if last_day > now.date():
        return rows[:-1]
    if last_day == now.date():
        close = datetime(last_day.year, last_day.month, last_day.day,
                         13 if is_early_close(last_day) else 16, 0, tzinfo=NY_TZ)
        if now < close + timedelta(minutes=BAR_SETTLE_MIN):
            return rows[:-1]
    return rows


def drop_open_daily_kr(rows, now=None):
    if not rows:
        return rows
    now = now if now is not None else datetime.now(KST)
    last_day = datetime.fromtimestamp(int(rows[-1]["t"]), KST).date()
    if last_day > now.date():
        return rows[:-1]
    if last_day == now.date():
        cutoff = datetime(last_day.year, last_day.month, last_day.day, 15, 50, tzinfo=KST)
        if now < cutoff:
            return rows[:-1]
    return rows



def confirmed_daily(rows_1d, market, now=None):
    """확정 일봉만 남긴다(장중 미완성 봉 제외). analyze() 내부와 같은 규칙."""
    return (drop_open_daily_us(rows_1d, now) if market == "US"
            else drop_open_daily_kr(rows_1d, now))


def _trim_open_bars(bars, now_ts, market):
    """진행 중인 마지막 1H 봉을 버린다(확정봉만). 미국 16:00(조기 13:00)·국장 15:30 장 마감을 안다."""
    out = list(bars)
    while out:
        t = int(out[-1]["t"])
        d = datetime.fromtimestamp(t, NY_TZ if market == "US" else KST)
        if market == "US":
            ch, cm = (13, 0) if is_early_close(d.date()) else (16, 0)
        else:
            ch, cm = 15, 30
        sess_end = d.replace(hour=ch, minute=cm, second=0, microsecond=0).timestamp()
        if market == "KR" and d.time() >= datetime.strptime("14:00", "%H:%M").time():
            end = sess_end                      # 14:00 봉은 15:30 까지
        else:
            end = min(t + 3600, sess_end)
        if end > now_ts:
            out.pop()
        else:
            break
    return out


# ------------------------------------------------------------------ 종목 판정
def analyze(rows_1h, rows_1d, market, now=None):
    """한 종목의 1D · 4H · 1H SCR 상태와 과열·SQZ 구간을 계산한다.

    반환 dict(ok, reason, b1, b4, b1h, s4, k1, k4, kh, kw, rsi, z, blk, fav, top, score, px, chg, ...)
    """
    tz = NY_TZ if market == "US" else KST
    now_utc = now if now is not None else datetime.now(tz)
    now_ts = now_utc.timestamp()
    if market == "US":
        h1_raw = regular_1h_us(rows_1h)
        h1_rows = _trim_open_bars(h1_raw, now_ts, "US")
        c4 = agg_4h_us(rows_1h, now_ts)
        l1d = drop_open_daily_us(rows_1d, now_utc)
    else:
        l1d = drop_open_daily_kr(rows_1d, now_utc)
        h1_raw = regular_1h_kr(rows_1h, l1d, now_utc)
        h1_rows = _trim_open_bars(h1_raw, now_ts, "KR")
        c4 = agg_4h_kr(h1_raw, now_ts)

    if len(l1d) < 30:
        return dict(ok=False, reason="일봉 부족(%d)" % len(l1d))
    if len(c4) < 40:
        return dict(ok=False, reason="4H 확정봉 부족(%d)" % len(c4))
    if len(h1_rows) < 40:
        return dict(ok=False, reason="1H 봉 부족(%d)" % len(h1_rows))

    b1, s1, K1, D1, C1, Q1 = scr_series(l1d)
    b4, s4, K4, D4, C4, Q4 = scr_series(c4)
    bh, sh, Kh, Dh, Ch, Qh = scr_series(h1_rows)

    h1 = stoch_fast(h1_rows, 5)[-1]
    wser = weekly_stoch_from_4h(c4, tz)
    w1 = wser[-1] if wser and wser[-1] is not None else weekly_stoch(l1d, tz)
    blocked = bool((h1 is not None and h1 >= BLOCK_H1) or (w1 is not None and w1 >= BLOCK_W1))

    zone = sqz_zone(Q4)

    # 1D 우호 = 1D Stoch < 80 이고 (1D SCR 2/3+ 또는 SQZ 음수 상승반전 또는 1D Stoch 상승)
    kd, kdp = K1[-1], K1[-2] if len(K1) > 1 else None
    qd, qdp = Q1[-1], Q1[-2] if len(Q1) > 1 else None
    sqz_rev = qd is not None and qdp is not None and qd < 0 and qd > qdp
    k_rise = kd is not None and kdp is not None and kd > kdp
    fav_1d = bool(kd is not None and kd < D1_STOCH_MAX and (b1[-1] >= 2 or sqz_rev or k_rise))

    top = bool(b4[-1] >= 3 and bh[-1] >= 2 and fav_1d and not blocked)

    # 현재가·등락률 — 일봉 확정 종가 기준(장중이면 1H 마지막 확정봉)
    px = l1d[-1]["c"]
    chg = (px / l1d[-2]["c"] - 1) * 100 if len(l1d) >= 2 and l1d[-2]["c"] else None
    if h1_raw:
        last_h = datetime.fromtimestamp(int(h1_raw[-1]["t"]), tz).date()
        last_d = datetime.fromtimestamp(int(l1d[-1]["t"]), tz).date()
        if last_h > last_d:
            px = h1_raw[-1]["c"]
            chg = (px / l1d[-1]["c"] - 1) * 100 if l1d[-1]["c"] else None

    zpts = 10 if (zone and zone["zone"] == "Z2") else 6 if (zone and zone["zone"] == "Z3") else \
        3 if (zone and zone["zone"] == "Z1") else 0
    score = int(round(b4[-1] * 10 + bh[-1] * 7 + b1[-1] * 5 + zpts + (12 if fav_1d else 0)
                      + (0 if blocked else 8) + (4 if (b4[-1] >= 2 and bh[-1] >= 2) else 0)))

    # 주봉·월봉 SCR(확정 봉) + 기간 수익률 — 섹터 로테이션·RS 계산용
    wb = mb = None
    rw = rm = None
    try:
        w = weekly_bars(l1d, tz, now_utc)
        if len(w) >= 25:
            wb = scr_series(w)[0][-1]
        if len(w) >= 2 and w[-2]["c"]:
            rw = (w[-1]["c"] / w[-2]["c"] - 1) * 100
    except Exception:  # noqa: BLE001
        pass
    try:
        m = monthly_bars(l1d, tz, now_utc)
        if len(m) >= 25:
            mb = scr_series(m)[0][-1]
        if len(m) >= 2 and m[-2]["c"]:
            rm = (m[-1]["c"] / m[-2]["c"] - 1) * 100
    except Exception:  # noqa: BLE001
        pass

    def _ret(n):
        if len(l1d) > n and l1d[-1 - n]["c"]:
            return (l1d[-1]["c"] / l1d[-1 - n]["c"] - 1) * 100
        return None

    r = rsi(l1d, 14)[-1]
    return dict(
        ok=True, reason=None,
        b1=b1[-1], b4=b4[-1], b1h=bh[-1], s4=s4[-1], s1=s1[-1], sh=sh[-1],
        k1=None if K1[-1] is None else round(K1[-1], 1),
        k4=None if K4[-1] is None else round(K4[-1], 1),
        kh=None if h1 is None else round(h1, 1),
        kw=None if w1 is None else round(w1, 1),
        rsi=None if r is None else round(r, 1),
        z=(zone or {}).get("zone"),
        blk=blocked, fav=fav_1d, top=top, score=score,
        px=round(px, 3), chg=None if chg is None else round(chg, 2),
        r1=None if len(l1d) < 2 or not l1d[-2]["c"] else round((l1d[-1]["c"] / l1d[-2]["c"] - 1) * 100, 2),
        r20=_ret(20), r60=_ret(60), r120=_ret(120),
        wb=wb, mb=mb,
        rw=None if rw is None else round(rw, 2), rm=None if rm is None else round(rm, 2),
        bars_4h=len(c4), last_4h=datetime.fromtimestamp(int(c4[-1]["end_t"]), KST).strftime("%m-%d %H:%M"),
        last_1d=datetime.fromtimestamp(int(l1d[-1]["t"]), KST).strftime("%Y-%m-%d"),
    )

# ------------------------------------------------------------------ ⚡ 지수 선행 반등 (RS Lead)
# 지수(미국 QQQ·SPY / 국장 KODEX200·코스피200)가 저점을 찍기 **전에** 종목이 먼저 바닥을 만들고,
# 지수 저점 시점에 그 저점을 깨지 않은(Higher Low) 뒤 RS 라인(종목/지수)이 20·40일 고점을 돌파해
# 유지되는 종목 = 지수가 반등하기 전에 먼저 돌아선 선행주.
RS_LEAD_WIN = 40          # 지수 저점 탐색 구간(거래일)
RS_LEAD_RSW = (20, 40)    # RS 라인 신고가 비교 창
RS_LEAD_BRK_DAYS = 3      # 돌파 후 유지 확인 구간(최근 3일)
RS_LEAD_MIN_DD = -2.0     # 지수 하락 파동 최소 낙폭(%)
RS_LEAD_HL = 1.0          # 지수 저점 시점의 Higher Low 최소 상회(%)
RS_LEAD_MIN_LEAD = 2      # 선행 저점 최소 거래일


def _stock_index_align(l1d, bench_daily, tz):
    """종목 확정 일봉에 지수 종가를 날짜로 정렬(지수 휴장일은 직전 값 유지)."""
    bmap = {}
    for x in bench_daily or []:
        bmap[datetime.fromtimestamp(int(x["t"]), tz).date()] = x["c"]
    bdates = sorted(bmap)
    closes, bcl, bars = [], [], []
    j, last = 0, None
    for x in l1d or []:
        d = datetime.fromtimestamp(int(x["t"]), tz).date()
        while j < len(bdates) and bdates[j] <= d:
            last = bmap[bdates[j]]
            j += 1
        if last is None:                       # 지수 데이터보다 이른 과거 봉
            continue
        closes.append(x["c"])
        bcl.append(last)
        bars.append(x)
    return closes, bcl, bars


def analyze_rs_lead(l1d, bench_daily, market="US", bench_symbol=None):
    """⚡ 지수선행 판별 — 지수 확정 일봉과 종목 확정 일봉만 사용(미래정보 0%).

    A) 선행 바닥: 최근 40거래일 지수 저점(하락 파동 ≥2%)보다 **2거래일 이상 먼저** 종목 저점,
       지수 저점 시점에 종목이 자기 저점을 깨지 않은 Higher Low(+1% 이상) → 지수보다 먼저 바닥.
    B) RS 신고가 선행: 지수가 아직 20일 고점을 회복하지 못한 상태에서 종목 RS 라인만 20·40일 신고가.
    공통) RS 라인(종목 종가/지수 종가)이 20일(또는 40일) 고점을 최근 3일 내 돌파해 유지 + 종가가
          20일선 위 + 20일선 상승. A·B 모두 만족해야 rs_lead=True.

    반환: rs_lead(bool), rs_lead_days(int|None — 지수 저점 대비 선행 거래일, B는 0),
          rs_line_brk(bool), rs_lead_w(20|40), rs_lead_note(근거 문구)
    """
    out = dict(rs_lead=False, rs_lead_days=None, rs_line_brk=False,
               rs_lead_w=None, rs_lead_note=None)
    if not l1d or not bench_daily or len(l1d) < 45 or len(bench_daily) < 30:
        return out
    tz = NY_TZ if market == "US" else KST
    closes, bcl, bars = _stock_index_align(l1d, bench_daily, tz)
    n = len(closes)
    if n < 45:
        return out
    rs = [closes[i] / bcl[i] if bcl[i] else 0.0 for i in range(n)]

    # 1) RS 라인 20일(또는 40일) 신고가 돌파 후 최근 3일 내 유지
    wbrk = None
    for w in RS_LEAD_RSW:
        if n < w + RS_LEAD_BRK_DAYS + 2:
            continue
        if rs[-1] < max(rs[-w - 1:-1]):        # 오늘도 w일 고점 이상이어야 유지
            continue
        for k in range(1, RS_LEAD_BRK_DAYS + 1):
            i = n - k
            base = max(rs[i - w:i])
            if base > 0 and rs[i] > base and min(rs[i:]) >= base:
                wbrk = w
                break
        if wbrk:
            break
    if not wbrk:
        return out
    out["rs_line_brk"] = True
    out["rs_lead_w"] = wbrk

    # 2) 종가 > 20일선 그리고 20일선 상승
    m20 = sma(closes, 20)
    if m20[-1] is None or m20[-4] is None:
        return out
    if not (closes[-1] > m20[-1] and m20[-1] >= m20[-4]):
        return out

    label = (bench_symbol or ("QQQ" if market == "US" else "KODEX200")).lstrip("^")
    win = min(RS_LEAD_WIN, n)
    seg = bcl[-win:]
    ilow = min(range(win), key=lambda i: seg[i])
    pre = max(seg[:ilow + 1])
    dd = (seg[ilow] / pre - 1) * 100 if pre else 0.0
    sseg = closes[-win:]
    idx_low_date = datetime.fromtimestamp(
        int(bars[n - win + ilow]["t"]), tz).strftime("%m-%d")

    # A) 지수 하락 파동 + 종목 선행 저점 + Higher Low
    if dd <= RS_LEAD_MIN_DD and ilow >= RS_LEAD_MIN_LEAD:
        slow = min(range(ilow + 1), key=lambda i: sseg[i])
        lead = ilow - slow
        low_px = sseg[slow]
        hl_ok = (lead >= RS_LEAD_MIN_LEAD
                 and sseg[ilow] >= low_px * (1.0 + RS_LEAD_HL / 100.0)
                 and min(sseg[slow:]) >= low_px * 0.999)
        if hl_ok:
            out.update(rs_lead=True, rs_lead_days=int(lead),
                       rs_lead_note="%s 저점 %s보다 %d일 선행 · RS %d일 돌파"
                                    % (label, idx_low_date, lead, wbrk))
            return out

    # B) 지수가 20일 고점 미회복인데 종목 RS만 신고가 — 상대적 선행
    base20 = max(bcl[-21:-1]) if n >= 22 else None
    if base20 and bcl[-1] < base20 * 0.995:
        out.update(rs_lead=True, rs_lead_days=0,
                   rs_lead_note="%s 20일 고점 미회복 · RS %d일 신고가 선행" % (label, wbrk))
        return out
    return out


# ------------------------------------------------------------------ VCP (Volatility Contraction Pattern)
def bollinger(candles, n=20, k=2.0):
    """볼린저 밴드 → [(하단, 상단, BBW%)]. BBW = 4σ/중심 * 100 (폭 비교용)."""
    closes = [x["c"] for x in candles]
    mid = sma(closes, n)
    out = []
    for i in range(len(closes)):
        if mid[i] is None or not mid[i]:
            out.append((None, None, None))
            continue
        w = closes[i - n + 1:i + 1]
        m = mid[i]
        sd = (sum((v - m) ** 2 for v in w) / n) ** 0.5
        out.append((m - k * sd, m + k * sd, 4.0 * sd / m * 100.0))
    return out


def _avg(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def analyze_vcp(l1d, rs=None):
    """일봉(확정봉) 기반 VCP 스캔 — 마크 미너비니 SEPA 트렌드 템플릿 + 변동성 응축 + 피벗 돌파.

    l1d : [{t,o,h,l,c,v}] 확정 일봉(오래된 순)
    rs  : 지수 대비 상대강도 백분위(1~99, 없으면 None)

    반환: vcp_state(breakout/setup/None), vcp_score(0~100), pct_hi52(52주 고점 대비 %),
          vol_x(당일 거래량 / 50일 평균), tight_ratio(최근 10일 BBW / 직전 50일 BBW),
          pivot(직전 20일 고점), dist_pivot(피벗 대비 %), vcp_trend/vcp_tight/vcp_dry
    """
    out = dict(vcp_state=None, vcp_score=0, pct_hi52=None, vol_x=None,
               tight_ratio=None, tight_by=None, pivot=None, dist_pivot=None,
               vcp_trend=False, vcp_tight=False, vcp_dry=False)
    n = len(l1d or [])
    if n < 60:
        return out

    closes = [x["c"] for x in l1d]
    highs = [x["h"] for x in l1d]
    lows = [x["l"] for x in l1d]
    vols = [float(x.get("v") or 0.0) for x in l1d]
    close = closes[-1]

    # ---- 1) 트렌드 템플릿(정배열)
    s50, s150, s200 = sma(closes, 50), sma(closes, 150), sma(closes, 200)
    c1 = s50[-1] is not None and close > s50[-1]
    c2 = s50[-1] is not None and s150[-1] is not None and s50[-1] > s150[-1]
    c3 = s150[-1] is not None and s200[-1] is not None and s150[-1] > s200[-1]
    c4 = (s200[-1] is not None and n > 20 and s200[-21] is not None
          and s200[-1] >= s200[-21])                     # 200일선 20거래일 전 대비 상승/유지

    w = min(n, VCP_W52)
    lo52, hi52 = min(lows[-w:]), max(highs[-w:])
    pct_lo52 = (close / lo52 - 1) * 100 if lo52 else None
    pct_hi52 = (close / hi52 - 1) * 100 if hi52 else None
    c5 = pct_lo52 is not None and pct_lo52 >= 25          # 52주 저점 대비 +25% 이상
    c6 = pct_hi52 is not None and pct_hi52 >= -20         # 52주 고점 대비 -20% 이내
    trend = bool(c1 and c2 and c3 and c4 and c5 and c6)
    out["pct_hi52"] = None if pct_hi52 is None else round(pct_hi52, 2)
    out["vcp_trend"] = trend

    # ---- 2) 변동성 축소(응축) — 오늘 봉을 뺀 베이스 구간만으로 측정
    #      BBW(20): 최근 10일 평균 ÷ 직전 50일 평균. 가격폭: 최근 10일 고저폭 ÷ 직전 50일의 평균 10일 폭.
    tight_ratio = rng_ratio = None
    if n >= 62:
        bbw = [b[2] for b in bollinger(l1d[:-1], 20)]
        short = _avg(bbw[-10:])                    # 최근 10일(오늘 제외)
        long_ = _avg(bbw[-60:-10])                 # 직전 50일
        if short is not None and long_:
            tight_ratio = short / long_
    if n >= 69:
        rng_short = max(highs[-11:-1]) - min(lows[-11:-1])
        rolls = [max(highs[i - 9:i + 1]) - min(lows[i - 9:i + 1])
                 for i in range(n - 60, n - 10)]     # 직전 50일의 롤링 10일 폭
        rng_mean = _avg(rolls)
        if rng_mean:
            rng_ratio = rng_short / rng_mean
    tight = ((tight_ratio is not None and tight_ratio <= VCP_TIGHT_BBW) or
             (rng_ratio is not None and rng_ratio <= VCP_TIGHT_RNG))
    out["tight_ratio"] = None if tight_ratio is None else round(tight_ratio, 2)
    out["vcp_tight"] = bool(tight)
    bbw_ok = tight_ratio is not None and tight_ratio <= VCP_TIGHT_BBW
    rng_ok = rng_ratio is not None and rng_ratio <= VCP_TIGHT_RNG
    out["tight_by"] = ("both" if (bbw_ok and rng_ok) else "bbw" if bbw_ok
                       else "range" if rng_ok else None)

    # ---- 3) 거래량 마름 — 돌파일 직전 10거래일 평균 vs 50일 평균
    vol_x, dry = None, False
    if n >= 52 and sum(vols[-51:-1]) > 0:
        vol50 = _avg(vols[-51:-1])
        vol10 = _avg(vols[-11:-1])
        if vol50:
            if vols[-1] > 0:                       # 당일 거래량 0(데이터 결손)이면 배수 없음
                vol_x = vols[-1] / vol50
            dry = vol10 is not None and vol10 <= VCP_DRY * vol50
    out["vol_x"] = None if vol_x is None else round(vol_x, 2)
    out["vcp_dry"] = bool(dry)

    # ---- 4) 피벗 고점 / 볼린저 상단
    pivot = max(highs[-(VCP_PIVOT_N + 1):-1]) if n >= VCP_PIVOT_N + 1 else None
    dist_pivot = (close / pivot - 1) * 100 if pivot else None
    upper_prev = bollinger(l1d[:-1], 20)[-1][1] if n >= 21 else None
    out["pivot"] = None if pivot is None else round(pivot, 3)
    out["dist_pivot"] = None if dist_pivot is None else round(dist_pivot, 2)

    # ---- 5) 상태 분류
    broke = bool(pivot and close > pivot) or bool(upper_prev and close > upper_prev)
    if trend and tight and broke and vol_x is not None and vol_x >= VCP_BRK_VOL:
        out["vcp_state"] = "breakout"
    elif (trend and (tight or dry) and dist_pivot is not None
          and -5.0 <= dist_pivot <= 1.0):
        out["vcp_state"] = "setup"

    # ---- 6) 점수 (0~100) = 정배열 25 + RS 25 + 52주 고점 근접 20 + 응축 20 + 거래량 10
    tcount = sum(1 for c in (c1, c2, c3, c4, c5, c6) if c)
    sc = 25.0 * tcount / 6.0
    sc += 25.0 * (max(1, min(99, rs if rs is not None else 50))) / 99.0
    sc += 20.0 * max(0.0, min(1.0, (100.0 + (pct_hi52 or -100.0)) / 20.0))
    tight_pts = 0.0
    if tight_ratio is not None:
        tight_pts = max(tight_pts, 20.0 * max(0.0, min(1.0, (1.0 - tight_ratio) / 0.6)))
    if rng_ratio is not None:
        tight_pts = max(tight_pts, 20.0 * max(0.0, min(1.0, (1.0 - rng_ratio) / 0.7)))
    sc += tight_pts
    if dry:
        sc += 6.0
    if vol_x is not None:
        sc += 4.0 * max(0.0, min(1.0, (vol_x - 1.0) / (VCP_BRK_VOL - 1.0)))
    out["vcp_score"] = int(round(max(0.0, min(100.0, sc))))
    return out
