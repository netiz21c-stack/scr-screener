# 🔍 SCR 스크리너 (미국 · 국장)

S&P 500 + 나스닥100(미국) 과 코스피200(국장) **전 종목**을 하루 두 번 자동 스캔해
SCR 3단 매매법의 신호를 한 화면에 모아 보여 주는 모바일 웹앱입니다.

- 앱: https://netiz21c-stack.github.io/scr-screener/
- 데이터: `docs/data.json` (GitHub Actions 가 갱신)
- 스캔: 매일 **07:00 KST**(미국장 마감 후) · **16:00 KST**(국장 마감 후) + 수동 실행

> 이 저장소에는 개인 보유 종목·투자금·매매 일지·비공개 전략 문구가 들어 있지 않습니다.
> 공개된 SCR 3단 매매법의 지표 정의만 사용합니다.

## 판정 기준

| 항목 | 내용 |
|---|---|
| **SCR n/3** | `Stoch(5,3)` 상향턴/20선돌파 + `CCI(20)` 상향(<100) + `SQZ(20)`(원조 LazyBear SQZMOM) 상향(<0) → bull 0~3, 대칭 bear 0~3 |
| **3/3** | 세 조건이 같은 봉에서 모두 성립 |
| **과열 차단** | 1H 빠른 %K ≥ 85 또는 주봉 빠른 %K(비평활) ≥ 80 → 신규 롱 진입 차단 |
| **SQZ Z1/Z2/Z3** | SQZ 음수 파동 상승 반전 중 피크 대비 회복률 — 2/3 초과 Z1(관심), 1/3~2/3 **Z2(포착·조준)**, 1/3 미만 Z3(0선 직전) |
| **👑 최상급** | 4H 3/3 + 1H 2/3 이상 + 1D 우호(Stoch<80 이면서 1D 2/3+ 또는 SQZ 음수 상승반전 또는 Stoch 상승) + 비과열 |
| **종합 점수** | 4H SCR×10 + 1H SCR×7 + 1D SCR×5 + SQZ(Z2 10·Z3 6·Z1 3) + 1D 우호 12 + 비과열 8 + 4H·1H 정렬 4 |
| **RS(상대강도)** | 20·60·120거래일 **지수 대비 초과수익률** 가중합(0.4·0.3·0.3)의 시장 내 백분위 1~99. 미국 SPY·QQQ 평균, 국장 KODEX200(069500.KS) |
| **섹터 로테이션** | GICS 11섹터별 **상위 10%(미국 52·국장 20종목) 점유율** + 1D·1W·1M SCR 평균·상승(2/3+) 비율·평균 수익률 |
| **누적 기록** | `docs/history.json` — 날짜별 상위 10% 섹터 비중·4H 3/3·최상급 수·RS 상위 종목. 최근 90일, 같은 날 재실행은 덮어쓰기 |

### 봉(확정봉) 규칙

- **미국** — 정규장 확정봉만 사용합니다. 09:30~16:00 ET, `:30` 봉, `16:00` 애프터장 봉 제외,
  조기 마감일(추수감사절 다음 날·12/24·7/3)은 13:00 ET 이후 봉 제외.
  4H = **Bar1 09:30~13:30 / Bar2 13:30~16:00**, 진행 중인 봉은 버립니다.
- **국장** — KRX 정규장(09:00~15:30 KST) 확정봉. 야후 1H 봉은 09:00~14:00 6개봉이라
  마지막 봉(14:00)이 14:00~15:30 을 덮도록 **그날 확정 일봉의 종가·고가·저가로 보정**합니다.
  4H = **Bar1 09:00~12:00 / Bar2 12:00~15:30**, 진행 중인 봉은 버립니다.

## 구성

```
scanner.py            전 종목 스캔 → docs/data.json · docs/history.json
scr_core.py           지표·봉 처리 (내부 엔진 scr_v9_0_engine.py 와 같은 수식)
gics.py               GICS 11개 섹터 표준(영문·한글·코드) + 표기 정규화
build_universe.py     유니버스 갱신 → universe.json (섹터는 GICS 11로 통일)
backfill.py           지난 N거래일 기록 재계산 → history.json (미래정보 없이 그날 봉만 사용)
universe.json         미국 518 + 국장 200 (S&P500·NDX100·코스피200)
docs/index.html       모바일 웹앱 (390×844 기준 · 다크/베이지 · 종목/섹터 로테이션)
docs/data.json        스캔 결과 (Actions 가 자동 갱신)
docs/history.json     누적 기록 90일 (Actions 가 자동 갱신)
```

## 로컬 실행

```bash
pip install -r requirements.txt
python3 scanner.py            # 전 종목 → docs/data.json (약 2분)
python3 scanner.py --limit 20 # 시험
python3 build_universe.py     # 지수 편입·편출 반영 (6·12월 정기변경 후)
python3 backfill.py --days 10 # 누적 기록 백필(그날까지의 봉만 사용 · 저장소에는 이미 8일치 포함)
```

소요 시간(718종목 + 지수 4개): **약 1분 50초**, 누락 0건 (로컬 실측).

`build_universe.py` 는 위키백과의 S&P 500 · 나스닥100 · 코스피200 구성종목 표와
네이버 증권 API(국장 한글명)를 읽습니다. 실행 후 `universe.json` 을 커밋하면 됩니다.


## 자동 스캔 (GitHub Actions) — 최초 1회 설정

`ci/scan.yml` 이 워크플로 원본입니다. Pickle(GitHub App)에는 `workflows` 권한이 없어
이 파일을 대신 올릴 수 없으므로, **최초 1회만** 다음과 같이 추가하면 됩니다.

1. `ci/scan.yml` 내용을 복사
2. https://github.com/netiz21c-stack/scr-screener/new/main?filename=.github/workflows/scan.yml → 붙여넣기 → Commit
3. 이후 매일 **07:00 KST**(미국장 마감 후) · **16:00 KST**(국장 마감 후) 자동 실행 + 수동 실행(`workflow_dispatch`)

워크플로는 `docs/data.json`·`docs/history.json` 을 main 에 커밋하고, 같은 파일을 `gh-pages` 브랜치에도 복사합니다
(GitHub Pages 가 어느 쪽을 보고 있어도 최신 상태 유지).

## 데이터 출처

- 시세: Yahoo Finance (1H 6개월 · 1D 1년)
- 유니버스: Wikipedia (S&P 500 · 나스닥100 · 코스피200), 네이버 증권 (한글 종목명)
