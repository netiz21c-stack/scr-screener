#!/usr/bin/env python3
"""미국(S&P500+나스닥100) · 국장(코스피200) SCR 스크리너 — 스캔 스크립트.

  python3 scanner.py                 # 전 종목 스캔 → docs/data.json
  python3 scanner.py --market US     # 미국만
  python3 scanner.py --limit 20      # 앞 20종목만(시험)

데이터: 야후 파이낸스(yfinance) — 1H 6개월 · 1D 1년, 배치 다운로드.
판정: scr_core.analyze() — 내부 엔진 scr_v9_0_engine.py 와 같은 지표·봉 규칙.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import urllib.request

import pandas as pd
import yfinance as yf

import scr_core as core

HERE = os.path.dirname(os.path.abspath(__file__))
UNIVERSE = os.path.join(HERE, "universe.json")
OUT_JSON = os.path.join(HERE, "docs", "data.json")

CHUNK = 50
P1H, P1D = "6mo", "1y"
RETRIES = 2


def rows_from_frame(df, sym):
    """yfinance 프레임 → [{t,o,h,l,c}] (중복 시각 제거, 결측 행 제거)."""
    try:
        sub = df[sym] if isinstance(df.columns, pd.MultiIndex) else df
    except Exception:
        return []
    if sub is None or not len(sub):
        return []
    need = ["Open", "High", "Low", "Close"]
    if any(k not in sub.columns for k in need):
        return []
    sub = sub[need].dropna()
    if not len(sub):
        return []
    idx = sub.index
    if getattr(idx, "tz", None) is None:
        idx = idx.tz_localize("UTC")
    out, seen = [], set()
    for ts, o, h, l, c in zip(idx, sub["Open"].values, sub["High"].values,
                              sub["Low"].values, sub["Close"].values):
        t = int(ts.timestamp())
        if t in seen:
            continue
        seen.add(t)
        out.append(dict(t=t, o=float(o), h=float(h), l=float(l), c=float(c)))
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
    out = []
    for i, t in enumerate(ts):
        try:
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        except (KeyError, IndexError, TypeError):
            continue
        if None in (o, h, l, c):
            continue
        out.append(dict(t=int(t), o=float(o), h=float(h), l=float(l), c=float(c)))
    return out


def download(tickers, interval, period, label):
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
                    rows = rows_from_frame(df, sym)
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
                    rows = rows_from_frame(df, sym)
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

    t_all = time.time()
    rows_out, meta_counts, missing, errors = [], {}, {}, []

    for market, lst in (("US", us), ("KR", kr)):
        if not lst:
            continue
        syms = [x["symbol"] for x in lst]
        print("== %s %d종목 ==" % (market, len(syms)), flush=True)
        d1 = download(syms, "1h", P1H, market + " 1H")
        dd = download(syms, "1d", P1D, market + " 1D")
        ok = 0
        miss = []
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
            rows_out.append(dict(
                s=sym, n=item.get("name") or sym, nk=item.get("name_ko") or "",
                m=market, sec=item.get("sector") or "",
                idx=item.get("index") or [],
                px=res["px"], chg=res["chg"],
                b1=res["b1"], b4=res["b4"], b1h=res["b1h"], s4=res["s4"],
                k1=res["k1"], k4=res["k4"], kh=res["kh"], kw=res["kw"], rsi=res["rsi"],
                z=res["z"], blk=res["blk"], fav=res["fav"], top=res["top"], score=res["score"],
                lb=res.get("last_4h"), ld=res.get("last_1d"), n4=res.get("bars_4h"),
            ))
        meta_counts[market] = dict(total=len(lst), ok=ok, failed=len(miss))
        missing[market] = miss
        print("  → %s 성공 %d / 실패 %d" % (market, ok, len(miss)), flush=True)

    rows_out.sort(key=lambda r: (-r["score"], -r["b4"], r["s"]))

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
        us_total=meta_counts.get("US", {}).get("total", 0),
        kr_total=meta_counts.get("KR", {}).get("total", 0),
        us_ok=meta_counts.get("US", {}).get("ok", 0),
        kr_ok=meta_counts.get("KR", {}).get("ok", 0),
    )
    now = datetime.now(core.KST)
    payload = dict(
        meta=dict(
            generated_utc=now.astimezone(core.ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
            generated_kst=now.strftime("%Y-%m-%d %H:%M KST"),
            elapsed_s=round(time.time() - t_all, 1),
            summary=summary,
            missing=missing,
            rules=dict(
                scr="Stoch(5,3) 상향턴/20선돌파 + CCI(20) 상향(<100) + SQZ(20) 상향(<0) = 3/3",
                block="1H 빠른 %K >= 85 또는 주봉 빠른 %K >= 80 이면 신규 롱 차단",
                top="👑 최상급 = 4H 3/3 + 1H 2/3+ + 1D 우호(Stoch<80 & (1D 2/3+ 또는 SQZ 음수 상승반전 또는 Stoch 상승)) + 비과열",
                z="SQZ Z1/Z2/Z3 = 음수 파동 상승반전 중 피크 대비 회복률 2/3·1/3 경계 (Z2=포착·조준)",
                us="미국 정규장 확정봉(09:30~16:00 ET) 기준 4H Bar1 09:30~13:30 / Bar2 13:30~16:00",
                kr="국장 정규장 확정봉(09:00~15:30 KST) 기준 4H Bar1 09:00~12:00 / Bar2 12:00~15:30",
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
    print("종목 %d (US %d / KR %d) · 4H 3/3 %d · 최상급 %d · SQZ Z2 %d · 3/3 숏 %d"
          % (summary["items"], summary["us"], summary["kr"], summary["h4_3"],
             summary["top"], summary["z2"], summary["short3"]))
    print("소요 %.1fs · 저장 %s (%.0f KB)"
          % (time.time() - t_all, OUT_JSON, os.path.getsize(OUT_JSON) / 1024))
    for m in ("US", "KR"):
        if m in meta_counts:
            print("%s 실패 %d: %s" % (m, meta_counts[m]["failed"],
                                      ", ".join(x["symbol"] + "(" + str(x["reason"]) + ")"
                                                for x in missing[m][:12])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
