#!/usr/bin/env python3
"""유니버스 생성 — 미국(S&P 500 + 나스닥100) · 국장(코스피200) → universe.json

원칙
  · 유니버스는 **공개 출처**에서 받아온다(위키백과 S&P500·나스닥100·코스피200 목록).
  · 국장 종목의 한글명은 네이버 증권 모바일 API(`/api/stock/{code}/basic`)에서 가져온다.
  · 섹터는 **GICS 11개 섹터**로 통일한다(gics.py).
      미국 = S&P 500 의 GICS Sector · 나스닥100 단독 = ICB 업종 → GICS 매핑
      국장 = 야후 파이낸스 섹터 → GICS 매핑(실패 시 위키 표 업종으로 대체)
  · 결과는 `screener/universe.json` 에 저장하고, 필요할 때 `python build_universe.py` 로 갱신한다.

사용
  python3 build_universe.py            # universe.json 갱신
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import yfinance as yf

import gics

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "universe.json")

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

SP500_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
NDX_URL = "https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies"
KOSPI200_URL = "https://en.wikipedia.org/wiki/KOSPI_200"


def http_get(url: str, encoding: str = "utf-8", timeout: int = 60) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(encoding, "ignore")


def read_tables(url: str, tries: int = 3):
    last = None
    for i in range(tries):
        try:
            return pd.read_html(io.StringIO(http_get(url)))
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2 + 2 * i)
    raise RuntimeError("표 파싱 실패 %s: %s" % (url, last))


def yahoo_symbol(sym: str) -> str:
    """위키 표기의 티커를 야후 표기로 — `BRK.B` → `BRK-B`."""
    return sym.strip().upper().replace(".", "-")


def sector_fields(raw, fallback=None):
    """표기 → (code, en, name_ko, raw). 모르면 fallback, 그것도 모르면 기타(IT 아님) 표기 보존."""
    g = gics.canon(raw) or gics.canon(fallback)
    if g:
        return dict(sec=g[0], sec_en=g[1], sec_ko=g[2], sec_raw=str(raw or ""))
    return dict(sec="ETC", sec_en="Unclassified", sec_ko="기타", sec_raw=str(raw or ""))


# ------------------------------------------------------------------ 미국
def us_universe():
    rows = {}

    sp_tables = read_tables(SP500_URL)
    sp = next(t for t in sp_tables if "Symbol" in [str(c) for c in t.columns])
    for _, r in sp.iterrows():
        sym = yahoo_symbol(str(r["Symbol"]))
        rows[sym] = dict(symbol=sym, name=str(r["Security"]).strip(),
                         industry=str(r.get("GICS Sub-Industry", "")).strip(),
                         market="US", index=["SP500"],
                         **sector_fields(r.get("GICS Sector", "")))
    n_sp = len(rows)

    nd_tables = read_tables(NDX_URL)
    nd = next(t for t in nd_tables if "Ticker" in [str(c) for c in t.columns])
    n_nd_new = 0
    for _, r in nd.iterrows():
        sym = yahoo_symbol(str(r["Ticker"]))
        if not re.fullmatch(r"[A-Z0-9\-]{1,8}", sym):
            continue
        if sym in rows:
            rows[sym]["index"].append("NDX100")
        else:
            rows[sym] = dict(symbol=sym, name=str(r["Company"]).strip(),
                             industry=str(r.get("ICB Subsector[2]", "")).strip(),
                             market="US", index=["NDX100"],
                             **sector_fields(r.get("ICB Industry[2]", "")))
            n_nd_new += 1
    print("US: SP500 %d · NDX100 추가 %d · 합계 %d" % (n_sp, n_nd_new, len(rows)))
    return list(rows.values())


# ------------------------------------------------------------------ 국장
def kr_name(code: str):
    """네이버 증권 모바일 API 에서 한글 종목명."""
    url = "https://m.stock.naver.com/api/stock/%s/basic" % code
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        return d.get("stockName") or None
    except Exception:  # noqa: BLE001
        return None


def yahoo_sector(sym: str):
    """야후 파이낸스 섹터(11섹터) — 실패하면 None."""
    try:
        info = yf.Ticker(sym).info or {}
        return info.get("sector"), info.get("industry")
    except Exception:  # noqa: BLE001
        return None, None


def kr_universe():
    tables = read_tables(KOSPI200_URL)
    t = None
    for cand in tables:
        cols = [str(c) for c in cand.columns]
        if "Symbol" in cols and "Company" in cols and len(cand) >= 150:
            t = cand
            break
    if t is None:
        raise RuntimeError("코스피200 구성종목 표를 찾지 못했습니다")
    base = []
    for _, r in t.iterrows():
        code = re.sub(r"[^0-9A-Z]", "", str(r["Symbol"]).strip().upper())
        if len(code) != 6:
            continue
        base.append(dict(code=code, symbol=code + ".KS", name=str(r["Company"]).strip(),
                         market="KR", wiki_sector=str(r.get("GICS Sector", "")).strip()))
    print("KR: 표 %d행" % len(base))

    codes = [b["code"] for b in base]
    names, secs = {}, {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for code, nm in zip(codes, ex.map(kr_name, codes)):
            names[code] = nm
    with ThreadPoolExecutor(max_workers=8) as ex:
        for b, (sec, ind) in zip(base, ex.map(lambda x: yahoo_sector(x["symbol"]), base)):
            secs[b["symbol"]] = (sec, ind)
    got = sum(1 for v in names.values() if v)
    ys = sum(1 for s in secs.values() if s[0])
    print("KR: 한글명 확보 %d/%d · 야후 섹터 확보 %d/%d" % (got, len(base), ys, len(base)))

    out = []
    for b in base:
        sec, ind = secs.get(b["symbol"], (None, None))
        out.append(dict(code=b["code"], symbol=b["symbol"], name=b["name"],
                        name_ko=names.get(b["code"]), market="KR",
                        industry=ind or "",
                        **sector_fields(sec, fallback=b["wiki_sector"])))
    return out


def main():
    us = us_universe()
    kr = kr_universe()

    # 누락 점검 — 11개 섹터 밖(ETC) 종목이 있으면 알려 준다.
    for label, lst in (("US", us), ("KR", kr)):
        bad = [x["symbol"] for x in lst if x["sec"] == "ETC"]
        if bad:
            print("⚠️ %s 섹터 미분류 %d: %s" % (label, len(bad), ", ".join(bad)))

    data = dict(
        generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        sources=dict(
            us=["https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                "https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies"],
            kr=["https://en.wikipedia.org/wiki/KOSPI_200",
                "https://m.stock.naver.com/api/stock/{code}/basic (한글명)",
                "Yahoo Finance sector (GICS 11개 섹터 정규화)"],
            sectors="GICS 11 — gics.py",
        ),
        sectors=[dict(code=c, en=en, ko=ko) for c, en, ko in gics.GICS],
        counts=dict(us=len(us), kr=len(kr)),
        us=us, kr=kr,
    )
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)

    from collections import Counter
    for label, lst in (("US", us), ("KR", kr)):
        c = Counter(x["sec"] for x in lst)
        print("%s 섹터분포: %s" % (label, dict(sorted(c.items(), key=lambda kv: -kv[1]))))
    print("저장:", OUT, "US", len(us), "KR", len(kr))


if __name__ == "__main__":
    sys.exit(main())
