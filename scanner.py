#!/usr/bin/env python3
"""미국(S&P500+나스닥100) · 국장(코스피200) SCR 스크리너 — 스캔 스크립트.

  python3 scanner.py                 # 전 종목 스캔 → docs/data.json · docs/history.json
  python3 scanner.py --market US     # 미국만
  python3 scanner.py --limit 20      # 앞 20종목만(시험)

데이터: 야후 파이낸스(yfinance) — 1H 6개월 · 1D 5년, 배치 다운로드.
판정: scr_core.analyze() — 내부 엔진 scr_v9_0_engine.py 와 같은 지표·봉 규칙.
부가: GICS 11섹터 로테이션(1D·1W·1M) · 상위 10% 섹터 점유율 · 지수 대비 상대강도(RS) · 누적 기록
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import sys
import time
import traceback
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pandas as pd
import yfinance as yf

import scr_core as core

HERE = os.path.dirname(os.path.abspath(__file__))
UNIVERSE = os.path.join(HERE, "universe.json")
OUT_JSON = os.path.join(HERE, "docs", "data.json")
OUT_HIST = os.path.join(HERE, "docs", "history.json")

VERSION = "v1.6"          # v1.0 초기 → v1.1 VCP → v1.2 ⚡ 지수선행 → v1.3 🏹 초입만 → v1.4 🛡 포착비율(참고) → v1.5 🛡 포착 차이 순위 → v1.6 🛡 A/B/C 베타 매칭 검증·상위 표 조건(하락<100·상승≥100)
CHUNK = 50
P1H, P1D = "6mo", "5y"
RETRIES = 2
HIST_DAYS = 90

# 지수 대비 상대강도(RS) 벤치마크 — 미국 SPY·QQQ / 국장 코스피200
BENCH_US = ["SPY", "QQQ"]
BENCH_KR = ["^KS200", "069500.KS", "^KS11"]
# ⚡ 지수선행 판별 벤치마크 — 시장당 하나로 고정(미국 QQQ · 국장 KODEX200=코스피200 추종 ETF)
# ^KS200 은 야후 일봉 이력이 1봉만 내려와 쓸 수 없어 KODEX200(069500.KS)을 지수 대용으로 쓴다.
LEAD_US = ["QQQ"]
LEAD_KR = ["069500.KS"]
RS_W = (0.4, 0.3, 0.3)          # 20일·60일·120일 가중치


def rows_from_frame(df, sym, tz=None):
    """yfinance 프레임 → [{t,o,h,l,c,v}] (중복 시각 제거, 결측 행 제거).

    일봉 인덱스는 tz 없는 날짜(00:00)라 **거래소 시간대**로 해석해야 한다(tz 인자).
    UTC 로 밀면 미국 일봉이 하루 앞당겨져 주·월 경계가 틀어진다.
    """
    try:
        sub = df[sym] if isinstance(df.columns, pd.MultiIndex) else df
    except Exception:
        return []
    if sub is None or not len(sub):
        return []
    need = ["Open", "High", "Low", "Close"]
    if any(k not in sub.columns for k in need):
        return []
    # Volume 은 VCP(거래량 마름·돌파 배수) 분석에 쓴다 — 없으면 0 으로 채운다.
    hasv = "Volume" in sub.columns
    sub = sub[(need + (["Volume"] if hasv else []))].dropna(subset=need)
    if not len(sub):
        return []
    idx = sub.index
    if getattr(idx, "tz", None) is None:
        idx = idx.tz_localize(tz or core.NY_TZ)
    vol = sub["Volume"].values if hasv else [0.0] * len(sub)
    out, seen = [], set()
    for ts, o, h, l, c, v in zip(idx, sub["Open"].values, sub["High"].values,
                                 sub["Low"].values, sub["Close"].values, vol):
        t = int(ts.timestamp())
        if t in seen:
            continue
        seen.add(t)
        out.append(dict(t=t, o=float(o), h=float(h), l=float(l), c=float(c),
                        v=float(v) if v == v and v is not None else 0.0))   # NaN 가드
    out.sort(key=lambda x: x["t"])
    return out


def yahoo_chart(symbol, interval, rng, include_prepost=True):
    """yfinance 가 비었을 때의 2차 경로 — 야후 차트 API 직접 조회(인증 불필요)."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s?interval=%s&range=%s"
           "&includePrePost=%s" % (urllib.parse.quote(symbol), interval, rng,
                                   "true" if include_prepost else "false"))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    res = (data.get("chart") or {}).get("result") or []
    if not res:
        return []
    res = res[0]
    ts = res.get("timestamp") or []
    q = (res.get("indicators") or {}).get("quote") or [{}]
    q = q[0]
    vols = q.get("volume") or []
    out = []
    for i, t in enumerate(ts):
        try:
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        except (KeyError, IndexError, TypeError):
            continue
        if None in (o, h, l, c):
            continue
        try:
            v = vols[i]
        except (IndexError, TypeError):
            v = None
        out.append(dict(t=int(t), o=float(o), h=float(h), l=float(l), c=float(c),
                        v=float(v) if v is not None else 0.0))
    return out


def download(tickers, interval, period, label, tz=None):
    """청크 배치 다운로드 → {symbol: rows}. 실패분은 개별 재시도."""
    got = {}
    t0 = time.time()
    for i in range(0, len(tickers), CHUNK):
        part = tickers[i:i + CHUNK]
        for attempt in range(RETRIES + 1):
            try:
                df = yf.download(part, period=period, interval=interval, group_by="ticker",
                                 threads=True, progress=False, auto_adjust=False)
                for sym in part:
                    rows = rows_from_frame(df, sym, tz)
                    if rows:
                        got[sym] = rows
                break
            except Exception as exc:  # noqa: BLE001
                print("  [%s] 청크 %d 실패(%d/%d): %s" % (label, i // CHUNK, attempt + 1,
                                                          RETRIES + 1, exc))
                time.sleep(3 + 3 * attempt)
        print("  [%s] %d/%d (%.1fs)" % (label, min(i + CHUNK, len(tickers)), len(tickers),
                                        time.time() - t0), flush=True)
    missing = [s for s in tickers if s not in got]
    if missing:
        print("  [%s] 누락 %d종목 개별 재시도" % (label, len(missing)), flush=True)

        def one(sym):
            for attempt in range(2):
                try:
                    df = yf.download(sym, period=period, interval=interval,
                                     group_by="ticker", threads=False, progress=False,
                                     auto_adjust=False)
                    rows = rows_from_frame(df, sym, tz)
                    if rows:
                        return sym, rows
                except Exception:  # noqa: BLE001
                    time.sleep(1.5)
            try:                              # 2차 경로 — 야후 차트 API 직접
                rows = yahoo_chart(sym, interval, period,
                                   include_prepost=(interval == "1h"))
                if rows:
                    return sym, rows
            except Exception:  # noqa: BLE001
                pass
            return sym, []

        with ThreadPoolExecutor(max_workers=8) as ex:
            for sym, rows in ex.map(one, missing):
                if rows:
                    got[sym] = rows
    print("  [%s] 완료 %d/%d (%.1fs)" % (label, len(got), len(tickers), time.time() - t0), flush=True)
    return got


# ------------------------------------------------------------------ 지수 대비 상대강도
def bench_returns(rows):
    """벤치마크 확정 일봉 → {20·60·120: 수익률(%)}."""
    out = {}
    for n in (20, 60, 120):
        out[n] = ((rows[-1]["c"] / rows[-1 - n]["c"] - 1) * 100
                  if len(rows) > n and rows[-1 - n]["c"] else None)
    return out


def apply_rs(rows, bench_list):
    """행 목록에 지수 대비 초과수익(가중합)과 1~99 백분위 RS 를 붙인다."""
    for r in rows:
        ex = []
        ok = True
        for n, w in zip((20, 60, 120), RS_W):
            s = r.get("r%d" % n)
            bvals = [b.get(n) for b in bench_list if b.get(n) is not None]
            if s is None or not bvals:
                ok = False
                break
            ex.append((s - sum(bvals) / len(bvals)) * w)
        r["rse"] = round(sum(ex), 2) if ok and ex else None
    vals = sorted(x["rse"] for x in rows if x.get("rse") is not None)
    n = len(vals)
    if not n:
        for r in rows:
            r["rs"] = None
        return
    for r in rows:
        if r.get("rse") is None:
            r["rs"] = None
            continue
        i = bisect.bisect_right(vals, r["rse"])
        r["rs"] = int(round(1 + 98.0 * (i - 1) / max(n - 1, 1)))


# ------------------------------------------------------------------ 63일 포착비율(참고 표시 전용)
# 🛡 2026-12-16 — 「덜 빠지고 세게 오르는 종목」 지시서의 지표 ①. 스크리너 판정·점수·순위에는 들어가지 않고
#   "포착 차이 상위" 정렬과 종목 행 표시(🛡 배지 · 포착 숫자)에만 쓰는 참고값이다.
#   계산: 지수 상승일 종목 기하평균 수익률 ÷ 지수 기하평균(상승 포착), 하락일 같은 방식(하락 포착).
#   **순위 기준 = 포착 차이(상승 − 하락)** (v28.0 보완) · 포착비율 = 상승 포착 ÷ 하락 포착은 참고 열.
#   상승일·하락일 각각 20일 미만이면 None(–). **하락 포착 ≤ 10(음수 포함)이면 비율 None(–)** — 나눗셈 폭발 방지.
#   벤치마크: 미국 SPY · 국장 ^KS11(없으면 069500.KS) — 시장이 다른 종목과는 비교하지 않는다.
CAP_WIN = 63
CAP_MIN_DAYS = 20
CAP_MIN_CORR = 0.3
CAP_MIN_DN_RATIO = 10.0     # 하락 포착 ≤ 10 → 비율 무효(–)


def _daily_map(rows, tz):
    """확정 일봉 → {YYYY-MM-DD: 종가} (같은 날이면 마지막 값)."""
    out = {}
    for r in rows or []:
        try:
            d = datetime.fromtimestamp(r["t"], tz).strftime("%Y-%m-%d")
        except Exception:
            continue
        out[d] = r["c"]
    return out


def capture63(stock_rows, bench_rows, market, window=CAP_WIN, min_days=CAP_MIN_DAYS):
    """63거래일 상승·하락 포착 + 포착비율 + 베타·상관. 부족하면 None."""
    if not stock_rows or not bench_rows:
        return None
    tz = core.NY_TZ if market == "US" else core.KST
    sm = _daily_map(stock_rows, tz)
    bm = _daily_map(bench_rows, tz)
    dates = sorted(set(sm) & set(bm))
    if len(dates) < window + 1:
        return None
    dates = dates[-(window + 1):]
    sr = [sm[dates[i]] / sm[dates[i - 1]] - 1.0 for i in range(1, len(dates))]
    ir = [bm[dates[i]] / bm[dates[i - 1]] - 1.0 for i in range(1, len(dates))]
    up = [(s, i) for s, i in zip(sr, ir) if i > 0]
    dn = [(s, i) for s, i in zip(sr, ir) if i < 0]
    if len(up) < min_days or len(dn) < min_days:
        return None

    def gmean(pairs, k):
        vals = [math.log1p(p[k]) for p in pairs]
        return math.expm1(sum(vals) / len(vals))

    giu = gmean(up, 1)
    gid = gmean(dn, 1)
    if giu <= 0 or gid >= 0:
        return None
    up_cap = gmean(up, 0) / giu * 100.0
    dn_cap = gmean(dn, 0) / gid * 100.0
    if dn_cap == 0:
        return None
    ms = sum(sr) / len(sr)
    mi = sum(ir) / len(ir)
    cov = sum((a - ms) * (b - mi) for a, b in zip(sr, ir)) / len(sr)
    vis = sum((a - ms) ** 2 for a in sr) / len(sr)
    vii = sum((b - mi) ** 2 for b in ir) / len(ir)
    if vis <= 0 or vii <= 0:
        return None
    corr = cov / math.sqrt(vis * vii)
    beta = cov / vii
    # v28.0 보완 — 순위는 포착 차이, 비율은 참고(하락 포착 ≤ 10 또는 음수면 None → 화면 –)
    diff = up_cap - dn_cap
    ratio = round(up_cap / dn_cap, 2) if dn_cap > CAP_MIN_DN_RATIO else None
    return dict(up=round(up_cap, 1), dn=round(dn_cap, 1), diff=round(diff, 1), ratio=ratio,
                ratio_invalid=(ratio is None), beta=round(beta, 2),
                corr=round(corr, 2), n_up=len(up), n_dn=len(dn))


def apply_capture(rows, daily, cap_bench, market):
    """행에 63일 포착·포착 차이를 붙이고, 시장 안에서 **포착 차이 상위 20%**·🛡 판정·상관 필터를 매긴다(표시 전용)."""
    vals = []
    for r in rows:
        c = capture63(daily.get(r["s"]), cap_bench, market) if cap_bench else None
        r["cap"] = c
        if c and c["corr"] >= CAP_MIN_CORR:
            vals.append(c["diff"])
        elif c:
            c["low"] = True          # 상관 < 0.3 — 지수와 따로 노는 종목(순위 제외)
    vals.sort()
    n = len(vals)
    if not n:
        return
    for r in rows:
        c = r.get("cap")
        if not c or c.get("low"):
            continue
        i = bisect.bisect_right(vals, c["diff"])
        pct = 100.0 * (i - 1) / max(n - 1, 1)
        c["pct"] = round(pct, 1)
        c["shield"] = bool(pct >= 80.0 and c["dn"] < 100 and c["up"] > 100)


# ------------------------------------------------------------------ 행 만들기
def make_row(item, res, market):
    """analyze() 결과 → data.json 행(dict)."""
    return dict(
        s=item["symbol"], n=item.get("name") or item["symbol"], nk=item.get("name_ko") or "",
        m=market, sec=item.get("sec") or "ETC", sec_en=item.get("sec_en") or "",
        sec_ko=item.get("sec_ko") or "",
        idx=item.get("index") or [],
        px=res["px"], chg=res["chg"],
        b1=res["b1"], b4=res["b4"], b1h=res["b1h"], s4=res["s4"],
        b1w=res["wb"], b1m=res["mb"],
        k1=res["k1"], k4=res["k4"], kh=res["kh"], kw=res["kw"], rsi=res["rsi"],
        z=res["z"], blk=res["blk"], fav=res["fav"], top=res["top"], score=res["score"],
        r1=res["r1"], r20=res["r20"], r60=res["r60"], r120=res["r120"],
        rw=res["rw"], rm=res["rm"],
        lb=res.get("last_4h"), ld=res.get("last_1d"), n4=res.get("bars_4h"),
    )


# ------------------------------------------------------------------ 섹터 로테이션
def sector_rotation(rows, sector_list, top_n):
    """GICS 11섹터별 상위 10% 점유율 + 1D·1W·1M 리듬(SCR 평균·상승비율·평균수익률)."""
    top = sorted(rows, key=lambda r: -r["score"])[:top_n]
    cnt = Counter(r["sec"] for r in top)
    out = []
    for code, en, ko in sector_list:
        grp = [r for r in rows if r["sec"] == code]

        def agg(bkey, rkey):
            bs = [r[bkey] for r in grp if r.get(bkey) is not None]
            rs_ = [r[rkey] for r in grp if r.get(rkey) is not None]
            return dict(
                bull=round(sum(bs) / len(bs), 2) if bs else 0,
                up=round(100.0 * sum(1 for b in bs if b >= 2) / len(bs), 1) if bs else 0,
                ret=round(sum(rs_) / len(rs_), 2) if rs_ else 0,
            )

        out.append(dict(
            code=code, en=en, ko=ko, n=len(grp),
            top=cnt.get(code, 0),
            share=round(100.0 * cnt.get(code, 0) / max(top_n, 1), 1),
            d=agg("b1", "r1"), w=agg("b1w", "rw"), m=agg("b1m", "rm"),
        ))
    out.sort(key=lambda x: (-x["share"], -x["n"]))
    for i, s in enumerate(out):
        s["rank"] = i + 1
    return out, top


# ------------------------------------------------------------------ 누적 기록
def load_history():
    if not os.path.exists(OUT_HIST):
        return []
    try:
        with open(OUT_HIST, encoding="utf-8") as f:
            d = json.load(f)
        days = d.get("days") or []
        return days if isinstance(days, list) else []
    except Exception:  # noqa: BLE001
        return []


def save_history(days, today, entry):
    days = [d for d in days if d.get("date") != today]
    days.append(entry)
    days.sort(key=lambda d: d.get("date", ""))
    days = days[-HIST_DAYS:]
    with open(OUT_HIST, "w", encoding="utf-8") as f:
        json.dump(dict(updated_kst=today, days=days), f, ensure_ascii=False,
                  separators=(",", ":"))
    return days


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["US", "KR", "ALL"], default="ALL")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    with open(UNIVERSE, encoding="utf-8") as f:
        uni = json.load(f)
    us, kr = uni["us"], uni["kr"]
    if args.limit:
        us, kr = us[:args.limit], kr[:args.limit]
    if args.market == "US":
        kr = []
    elif args.market == "KR":
        us = []

    sectors = [(s["code"], s["en"], s["ko"]) for s in uni["sectors"]]
    t_all = time.time()
    rows_by_market, meta_counts, missing, errors, lead_used = {}, {}, {}, [], {}
    cap_used = {}

    # 벤치마크(지수) — RS 계산용
    bench, bench_daily = {}, {}
    for market, syms, lst in (("US", BENCH_US, us), ("KR", BENCH_KR, kr)):
        if not lst:
            continue
        got = download(syms, "1d", P1D, market + " 지수", core.NY_TZ if market == "US" else core.KST)
        picked = None
        daily_ok = []
        for s in syms:
            if got.get(s):
                b = (core.drop_open_daily_us(got[s]) if market == "US"
                     else core.drop_open_daily_kr(got[s]))
                if len(b) > 130:
                    daily_ok.append((s, b))
                    if picked is None:
                        picked = (s, bench_returns(b))
        bench[market] = picked
        bench_daily[market] = daily_ok
        print("  [%s] 벤치마크 %s (1D %s)" % (market, picked[0] if picked else "없음",
                                             len(got.get(syms[0]) or [])), flush=True)

    for market, lst in (("US", us), ("KR", kr)):
        if not lst:
            continue
        syms = [x["symbol"] for x in lst]
        print("== %s %d종목 ==" % (market, len(syms)), flush=True)
        d1 = download(syms, "1h", P1H, market + " 1H", core.NY_TZ if market == "US" else core.KST)
        dd = download(syms, "1d", P1D, market + " 1D", core.NY_TZ if market == "US" else core.KST)
        ok = 0
        miss, rows, daily = [], [], {}
        for item in lst:
            sym = item["symbol"]
            r1h, r1d = d1.get(sym) or [], dd.get(sym) or []
            try:
                res = core.analyze(r1h, r1d, market)
            except Exception as exc:  # noqa: BLE001
                res = dict(ok=False, reason="%s: %s" % (type(exc).__name__, exc))
                errors.append(dict(symbol=sym, error=traceback.format_exc(limit=2)))
            if not res.get("ok"):
                miss.append(dict(symbol=sym, name=item.get("name"),
                                 reason=res.get("reason") or "데이터 없음"))
                continue
            ok += 1
            daily[sym] = core.confirmed_daily(r1d, market)
            rows.append(make_row(item, res, market))
        # 지수 대비 상대강도
        bp = bench.get(market)
        apply_rs(rows, [bp[1]] if bp else [])
        # ⚡ 지수선행 — 지수 확정 일봉 대비 선행 바닥·RS 라인 돌파
        lead_list = []
        order = LEAD_US if market == "US" else LEAD_KR
        got_daily = dict(bench_daily.get(market) or [])
        for sym in order:
            if sym in got_daily:
                lead_list.append((sym, got_daily[sym]))
        lead_used[market] = [sym for sym, _b in lead_list]
        for r in rows:
            best = None
            for sym, brows in lead_list:
                try:
                    cand = core.analyze_rs_lead(daily.get(r["s"]), brows, market, sym)
                except Exception:  # noqa: BLE001
                    continue
                if not cand.get("rs_lead"):
                    continue
                if best is None:            # 우선순위(미국 QQQ → SPY / 국장 KODEX200 → 코스피200) 먼저 성립한 지수 채택
                    best = dict(cand, rs_lead_idx=sym)
                    break
            r.update(best or dict(rs_lead=False, rs_lead_days=None, rs_line_brk=False,
                                  rs_lead_w=None, rs_lead_note=None, rs_lead_idx=None))
        # 🛡 63일 포착비율(참고 표시 전용) — 미국 SPY · 국장 ^KS11(없으면 069500.KS) 기준 · 판정·점수 무변경
        cap_bench, cap_bench_sym = None, None
        for sym in (("SPY", "QQQ") if market == "US" else ("^KS11", "069500.KS")):
            if sym in got_daily:
                cap_bench, cap_bench_sym = got_daily[sym], sym
                break
        apply_capture(rows, daily, cap_bench, market)
        cap_used[market] = cap_bench_sym
        # VCP — 일봉 + RS 백분위로 판정(SCR 행에 필드 추가)
        for r in rows:
            r.update(core.analyze_vcp(daily.get(r["s"]), r.get("rs")))
        meta_counts[market] = dict(total=len(lst), ok=ok, failed=len(miss),
                                   bench=(bp[0] if bp else None))
        missing[market] = miss
        rows_by_market[market] = rows
        print("  → %s 성공 %d / 실패 %d · RS 벤치마크 %s"
              % (market, ok, len(miss), bp[0] if bp else "-"), flush=True)

    rows_out = [r for m in ("US", "KR") for r in rows_by_market.get(m, [])]
    rows_out.sort(key=lambda r: (-r["score"], -r["b4"], r["s"]))

    # ---- 섹터 로테이션 (시장별 상위 10%)
    rotation = {}
    for market in ("US", "KR"):
        rows = rows_by_market.get(market) or []
        if not rows:
            continue
        top_n = max(1, int(round(len(rows) * 0.10)))
        rot, _top = sector_rotation(rows, sectors, top_n)
        rotation[market] = dict(top_n=top_n, sectors=rot)

    # ---- 누적 기록 — 직전 기록 대비 변화량
    now = datetime.now(core.KST)
    today = now.strftime("%Y-%m-%d")
    days = load_history()
    prev = None
    if days:
        cand = [d for d in days if d.get("date") != today]
        prev = cand[-1] if cand else None
    for market in rotation:
        prev_shares = {}
        if prev and isinstance(prev.get("markets", {}).get(market), dict):
            prev_shares = {x["c"]: x.get("sh", 0)
                           for x in (prev["markets"][market].get("top10") or [])}
        for s in rotation[market]["sectors"]:
            p = prev_shares.get(s["code"])
            s["share_prev"] = p
            s["share_delta"] = None if p is None else round(s["share"] - p, 1)

    entry = {"date": today, "kst": now.strftime("%H:%M"), "markets": {}}
    for market in rotation:
        rows = rows_by_market.get(market) or []
        entry["markets"][market] = dict(
            scanned=len(rows),
            h4_3=sum(1 for r in rows if r["b4"] >= 3),
            top=sum(1 for r in rows if r["top"]),
            z2=sum(1 for r in rows if r["z"] == "Z2"),
            top10=[dict(c=s["code"], n=s["top"], sh=s["share"])
                   for s in rotation[market]["sectors"]],
            rs_top=[dict(s=r["s"], nk=r["nk"], rs=r["rs"]) for r in
                    sorted([x for x in rows if x.get("rs")], key=lambda x: -x["rs"])[:5]],
        )
    days = save_history(days, today, entry)

    def count(pred):
        return sum(1 for r in rows_out if pred(r))

    summary = dict(
        items=len(rows_out),
        us=count(lambda r: r["m"] == "US"),
        kr=count(lambda r: r["m"] == "KR"),
        h4_3=count(lambda r: r["b4"] >= 3),
        top=count(lambda r: r["top"]),
        z2=count(lambda r: r["z"] == "Z2"),
        short3=count(lambda r: r["s4"] >= 3),
        cool=count(lambda r: not r["blk"]),
        rs80=count(lambda r: r.get("rs") is not None and r["rs"] >= 80),
        vcp_brk=count(lambda r: r.get("vcp_state") == "breakout"),
        vcp_set=count(lambda r: r.get("vcp_state") == "setup"),
        vcp_trend=count(lambda r: r.get("vcp_trend")),
        rs_lead=count(lambda r: r.get("rs_lead")),
        rs_lead_us=count(lambda r: r.get("rs_lead") and r["m"] == "US"),
        rs_lead_kr=count(lambda r: r.get("rs_lead") and r["m"] == "KR"),
        rs_lead_a=count(lambda r: r.get("rs_lead") and (r.get("rs_lead_days") or 0) > 0),
        rs_lead_b=count(lambda r: r.get("rs_lead") and not (r.get("rs_lead_days") or 0)),
        cap_n=count(lambda r: r.get("cap") is not None),
        cap_shield=count(lambda r: (r.get("cap") or {}).get("shield")),
        us_total=meta_counts.get("US", {}).get("total", 0),
        kr_total=meta_counts.get("KR", {}).get("total", 0),
        us_ok=meta_counts.get("US", {}).get("ok", 0),
        kr_ok=meta_counts.get("KR", {}).get("ok", 0),
    )
    payload = dict(
        meta=dict(
            version=VERSION,
            generated_utc=now.astimezone(core.ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
            generated_kst=now.strftime("%Y-%m-%d %H:%M KST"),
            elapsed_s=round(time.time() - t_all, 1),
            summary=summary,
            missing=missing,
            bench={m: (bench[m][0] if bench.get(m) else None) for m in bench},
            rs_lead_bench=lead_used,
            capture_bench=cap_used,
            sectors=[dict(code=c, en=en, ko=ko) for c, en, ko in sectors],
            rotation=rotation,
            history_days=len(days),
            rules=dict(
                scr="Stoch(5,3) 상향턴/20선돌파 + CCI(20) 상향(<100) + SQZ(20) 상향(<0) = 3/3",
                block="1H 빠른 %K >= 85 또는 주봉 빠른 %K >= 80 이면 신규 롱 차단",
                top="👑 최상급 = 4H 3/3 + 1H 2/3+ + 1D 우호(Stoch<80 & (1D 2/3+ 또는 SQZ 음수 상승반전 또는 Stoch 상승)) + 비과열",
                z="SQZ Z1/Z2/Z3 = 음수 파동 상승반전 중 피크 대비 회복률 2/3·1/3 경계 (Z2=포착·조준)",
                vcp="VCP 트렌드 템플릿 = 종가 > SMA50 > SMA150 > SMA200 · SMA200 20거래일 전 대비 상승/유지 · 52주 저점 대비 +25% 이상 · 52주 고점 대비 -20% 이내",
                vcp_brk="🚀 VCP 돌파 = 정배열 + 변동성 응축(최근 10일 BBW/직전 50일 BBW <= 0.80 또는 최근 10일 가격폭/직전 50일 평균 10일 폭 <= 0.65) + 직전 20일 피벗 고점(또는 볼린저 상단) 돌파 + 당일 거래량 >= 1.4x(50일 평균)",
                vcp_set="🎯 VCP 대기 = 정배열 + 응축/거래량 마름(직전 10일 평균 <= 0.90x 50일 평균) + 피벗 고점 -5% 이내 근접",
                vcp_score="VCP 점수 = 정배열 25 + RS 25 + 52주 고점 근접 20 + 응축도 20 + 거래량(마름·확장) 10",
                rs_lead="⚡ 지수선행 = 지수 저점보다 2거래일 이상 먼저 저점(선행 바닥) + 지수 저점 시점에 자기 저점을 깨지 않은 Higher Low(+1%) 또는 지수 20일 고점 미회복 속 RS 라인 단독 신고가 + RS 라인(종목/지수) 20·40일 고점을 최근 3일 내 돌파해 유지 + 종가 > 20일선 위 + 20일선 상승 (지수: 미국 QQQ · 국장 KODEX200 069500.KS). 검증 참고 — 한국만 두 기간 통과 · 미국 미통과(신호로 쓰지 않습니다).",
                capture="🛡 포착 차이(63일 · 참고) = 지수 상승일 종목 기하평균 수익률 ÷ 지수 기하평균(상승 포착)과 하락일 같은 방식(하락 포착)의 차이(상승 − 하락). 순위는 이 포착 차이로 매기고, 포착비율(상승 ÷ 하락)은 참고 숫자로만 보여 줍니다 — 하락 포착이 10 이하이거나 음수면 비율은 –(나눗셈 폭발 방지). 상승일·하락일 각 20일 미만이면 –. 상관 < 0.3이면 ⚠ 지수 무관으로 순위 제외. 🛡 덜빠짐·세게오름 = 시장 안 포착 차이 상위 20% + 하락 포착 < 100 + 상승 포착 > 100 (벤치마크: 미국 SPY · 국장 코스피). 자체 검증(A/B/C 베타 매칭) — 매월 말 A(🛡)와 C(A와 같은 0.2 베타 구간의 비🛡 종목)의 다음 21·63일 지수 대비 초과수익: 미국 63일 A−C +0.55%p(2012~21)·+1.54%p(2022~), 한국 63일 +0.62%p·+0.93%p — 두 기간·21일·63일 모두 A > C → 조건 통과. 단 현재 구성종목 기준(생존편향)이라 참고용이며, 스크리너 판정·점수·공식 순위에는 들어가지 않는 표시 전용 값입니다.",
                vcp_entry="🏹 초입만 = 피벗 거리 -3% ~ +3% 이내(아직 피벗을 크게 넘지 않은 초입) + 당일 등락률 +5% 미만(이미 급등하지 않은 종목). 화면 필터(다른 칩과 조합 가능)·정렬 전용이며 SCR 산식·판정에는 영향 없음",
                us="미국 정규장 확정봉(09:30~16:00 ET) 기준 4H Bar1 09:30~13:30 / Bar2 13:30~16:00",
                kr="국장 정규장 확정봉(09:00~15:30 KST) 기준 4H Bar1 09:00~12:00 / Bar2 12:00~15:30",
                rs="RS = 20·60·120거래일 지수 대비 초과수익률 가중합(0.4·0.3·0.3)의 시장 내 백분위(1~99). 미국 SPY·QQQ 평균, 국장 코스피200",
                rotation="상위 10% = 시장별 종합 점수 상위 10% 종목. 1D·1W·1M = 일봉·주봉·월봉 SCR 평균·상승(2/3+) 비율·평균 수익률",
            ),
            universe_generated_at=uni.get("generated_at"),
            universe_sources=uni.get("sources"),
        ),
        rows=rows_out,
    )
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    tmp = OUT_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT_JSON)

    print("\n=== 결과 ===")
    print("종목 %d (US %d / KR %d) · 4H 3/3 %d · 최상급 %d · SQZ Z2 %d · 3/3 숏 %d · RS80+ %d"
          % (summary["items"], summary["us"], summary["kr"], summary["h4_3"],
             summary["top"], summary["z2"], summary["short3"], summary["rs80"]))
    print("VCP · 🚀 돌파 %d · 🎯 대기 %d · 정배열 %d"
          % (summary["vcp_brk"], summary["vcp_set"], summary["vcp_trend"]))
    print("⚡ 지수선행 %d (US %d / KR %d · 선행 바닥 %d · RS 신고가 선행 %d)"
          % (summary["rs_lead"], summary["rs_lead_us"], summary["rs_lead_kr"],
             summary["rs_lead_a"], summary["rs_lead_b"]))
    for m in ("US", "KR"):
        if m in rotation:
            r = rotation[m]
            print("%s 상위10%%(%d) 섹터: %s" % (m, r["top_n"], ", ".join(
                "%s %.0f%%" % (s["code"], s["share"]) for s in r["sectors"][:5])))
    print("소요 %.1fs · data %.0fKB · history %.0fKB"
          % (time.time() - t_all, os.path.getsize(OUT_JSON) / 1024,
             os.path.getsize(OUT_HIST) / 1024))
    for m in ("US", "KR"):
        if m in meta_counts:
            print("%s 실패 %d: %s" % (m, meta_counts[m]["failed"],
                                      ", ".join(x["symbol"] + "(" + str(x["reason"]) + ")"
                                                for x in missing[m][:12])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
