#!/usr/bin/env python3
"""누적 기록 백필 — 지난 N거래일의 스캔 결과를 **그 시점 데이터로 다시 계산**해 history.json 에 채운다.

  python3 backfill.py --days 10

· 각 날짜 D 의 장 마감 직후(미국 16:20 ET · 국장 15:50 KST) 시점으로 봉을 잘라 analyze() 를 다시 돌린다.
  미래 정보를 쓰지 않는다(그날까지의 봉만 사용).
· 이미 기록된 날짜(오늘 등)는 건드리지 않는다.
· 실행 뒤 `python3 scanner.py` 를 한 번 더 돌리면 오늘 기록의 '직전 대비 ▲▼' 가 채워진다.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

import scr_core as core
import scanner as S


def trading_dates(rows, tz, limit):
    seen = []
    for x in rows:
        d = datetime.fromtimestamp(int(x["t"]), tz).date()
        if not seen or seen[-1] != d:
            seen.append(d)
    return seen[-limit:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    args = ap.parse_args()

    with open(S.UNIVERSE, encoding="utf-8") as f:
        uni = json.load(f)
    sectors = [(s["code"], s["en"], s["ko"]) for s in uni["sectors"]]
    days = S.load_history()
    have = {}                       # {날짜: {기록된 시장}} — 한쪽 시장만 있는 날도 나머지를 채운다
    for d in days:
        have.setdefault(d.get("date"), set()).update((d.get("markets") or {}).keys())
    added = {}

    for market, lst, bench_syms in (("US", uni["us"], S.BENCH_US), ("KR", uni["kr"], S.BENCH_KR)):
        tz = core.NY_TZ if market == "US" else core.KST
        syms = [x["symbol"] for x in lst]
        print("== %s %d종목 (백필 %d일) ==" % (market, len(syms), args.days), flush=True)
        d1 = S.download(syms, "1h", S.P1H, market + " 1H", tz)
        dd = S.download(syms, "1d", S.P1D, market + " 1D", tz)
        bg = S.download(bench_syms, "1d", S.P1D, market + " 지수", tz)
        brows = None
        for s in bench_syms:
            if bg.get(s):
                b = (core.drop_open_daily_us(bg[s]) if market == "US"
                     else core.drop_open_daily_kr(bg[s]))
                if len(b) > 130:
                    brows = b
                    break
        dates = trading_dates(brows or [], tz, args.days + 1)
        now_tz = datetime.now(tz)
        # 그날 '마감 직후' 시점이 이미 지난 날짜만 대상(뉴욕 저녁 = 미장 당일 마감 후 포함)
        dates = [d for d in dates
                 if datetime(d.year, d.month, d.day,
                             16 if market == "US" else 15,
                             20 if market == "US" else 50, tzinfo=tz) < now_tz][-args.days:]
        print("  대상 날짜:", ", ".join(str(d) for d in dates), flush=True)

        for D in dates:
            ds = D.isoformat()
            if market in have.get(ds, set()):
                print("  %s %s 이미 기록됨 — 건너뜀" % (ds, market))
                continue
            cutoff = datetime(D.year, D.month, D.day,
                              16 if market == "US" else 15,
                              20 if market == "US" else 50, tzinfo=tz)
            ct = cutoff.timestamp()
            bcut = S.bench_returns([x for x in brows if x["t"] < ct]) if brows else {}
            rows = []
            for item in lst:
                sym = item["symbol"]
                r1h = [x for x in (d1.get(sym) or []) if x["t"] < ct]
                r1d = [x for x in (dd.get(sym) or []) if x["t"] < ct]
                try:
                    res = core.analyze(r1h, r1d, market, now=cutoff)
                except Exception:  # noqa: BLE001
                    continue
                if not res.get("ok"):
                    continue
                rows.append(S.make_row(item, res, market))
            if not rows:
                print("  %s 데이터 없음 — 건너뜀" % ds)
                continue
            S.apply_rs(rows, [bcut] if bcut else [])
            top_n = max(1, int(round(len(rows) * 0.10)))
            rot, _top = S.sector_rotation(rows, sectors, top_n)
            added.setdefault(ds, {})[market] = dict(
                scanned=len(rows),
                h4_3=sum(1 for r in rows if r["b4"] >= 3),
                top=sum(1 for r in rows if r["top"]),
                z2=sum(1 for r in rows if r["z"] == "Z2"),
                top10=[dict(c=s["code"], n=s["top"], sh=s["share"]) for s in rot],
                rs_top=[dict(s=r["s"], nk=r["nk"], rs=r["rs"]) for r in
                        sorted([x for x in rows if x.get("rs")], key=lambda x: -x["rs"])[:5]],
            )
            print("  %s 완료 — %d종목 · 상위10%% %s" % (
                ds, len(rows), ", ".join("%s %.0f%%" % (s["code"], s["share"]) for s in rot[:4])),
                flush=True)

    base = {d.get("date"): d for d in days}
    for ds in sorted(added):
        old = base.get(ds) or {}
        merged = dict(old.get("markets") or {})
        merged.update(added[ds])          # 같은 날짜에 한 시장만 있던 기록은 보존하고 합친다
        days = [d for d in days if d.get("date") != ds]
        days.append(dict(date=ds, kst=old.get("kst") or "(재계산)", backfill=True, markets=merged))
    days.sort(key=lambda d: d.get("date", ""))
    days = days[-S.HIST_DAYS:]
    with open(S.OUT_HIST, "w", encoding="utf-8") as f:
        json.dump(dict(updated_kst=datetime.now(core.KST).strftime("%Y-%m-%d"),
                       days=days), f, ensure_ascii=False, separators=(",", ":"))
    print("\nhistory.json 저장 — %d일 (%s ~ %s)"
          % (len(days), days[0]["date"], days[-1]["date"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
