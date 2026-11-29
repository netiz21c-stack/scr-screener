#!/usr/bin/env python3
"""유니버스 생성 — 미국(S&P 500 + 나스닥100) · 국장(코스피200) → universe.json

원칙
  · 유니버스는 **공개 출처**에서 받아온다(위키백과 S&P500·나스닥100·코스피200 목록).
  · 국장 종목의 한글명은 네이버 증권 모바일 API(`/api/stock/{code}/basic`)에서 가져온다.
  · 결과는 `screener/universe.json` 에 저장하고, 필요할 때 `python build_universe.py` 로 갱신한다.
  · 한국 시장 정기변경(6·12월)이나 지수 편입·편출이 생기면 이 스크립트를 다시 돌리면 된다.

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


# ------------------------------------------------------------------ 미국
def us_universe():
    rows = {}

    sp_tables = read_tables(SP500_URL)
    sp = next(t for t in sp_tables if "Symbol" in [str(c) for c in t.columns])
    for _, r in sp.iterrows():
        sym = yahoo_symbol(str(r["Symbol"]))
        rows[sym] = dict(symbol=sym, name=str(r["Security"]).strip(),
                         sector=str(r.get("GICS Sector", "")).strip(),
                         industry=str(r.get("GICS Sub-Industry", "")).strip(),
                         market="US", index=["SP500"])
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
                             sector=str(r.get("ICB Industry[2]", "")).strip(),
                             industry=str(r.get("ICB Subsector[2]", "")).strip(),
                             market="US", index=["NDX100"])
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
                         sector=str(r.get("GICS Sector", "")).strip(), market="KR"))
    print("KR: 표 %d행" % len(base))
    names = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for code, nm in zip([b["code"] for b in base], ex.map(kr_name, [b["code"] for b in base])):
            names[code] = nm
    got = sum(1 for v in names.values() if v)
    print("KR: 한글명 확보 %d/%d" % (got, len(base)))
    out = []
    for b in base:
        b["name_ko"] = names.get(b["code"])
        out.append(b)
    return out


def main():
    us = us_universe()
    kr = kr_universe()
    data = dict(
        generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        sources=dict(
            us=["https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                "https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies"],
            kr=["https://en.wikipedia.org/wiki/KOSPI_200",
                "https://m.stock.naver.com/api/stock/{code}/basic (한글명)"],
        ),
        counts=dict(us=len(us), kr=len(kr)),
        us=us, kr=kr,
    )
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print("저장:", OUT, "US", len(us), "KR", len(kr))


if __name__ == "__main__":
    sys.exit(main())
