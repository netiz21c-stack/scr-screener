#!/usr/bin/env python3
"""GICS 11개 섹터 표준 — 영문/한글/코드 통일.

미국은 S&P 500 의 GICS Sector 를 그대로 쓰고, 나스닥100 단독 편입 종목은 ICB 업종을,
국장은 야후 파이낸스의 섹터(11개 표준 분류)를 쓴 뒤 아래 표로 **GICS 11개 섹터**로 정규화한다.
"""
from __future__ import annotations

# (코드, 영문, 한글)
GICS = [
    ("IT", "Information Technology", "정보기술"),
    ("HC", "Health Care", "헬스케어"),
    ("FIN", "Financials", "금융"),
    ("CD", "Consumer Discretionary", "경기소비재"),
    ("CS", "Communication Services", "커뮤니케이션서비스"),
    ("IND", "Industrials", "산업재"),
    ("CST", "Consumer Staples", "필수소비재"),
    ("EN", "Energy", "에너지"),
    ("UT", "Utilities", "유틸리티"),
    ("RE", "Real Estate", "부동산"),
    ("MAT", "Materials", "소재"),
]

BY_CODE = {c: (c, en, ko) for c, en, ko in GICS}

# 표기 별칭 → GICS 코드
ALIAS = {
    # GICS 정식 명칭
    "information technology": "IT", "health care": "HC", "financials": "FIN",
    "consumer discretionary": "CD", "communication services": "CS", "industrials": "IND",
    "consumer staples": "CST", "energy": "EN", "utilities": "UT", "real estate": "RE",
    "materials": "MAT",
    # 야후 파이낸스 11섹터 명칭
    "technology": "IT", "healthcare": "HC", "financial services": "FIN",
    "consumer cyclical": "CD", "consumer defensive": "CST", "basic materials": "MAT",
    # ICB(나스닥100 표) 명칭
    "telecommunications": "CS",
    # 코스피200 위키 표의 업종 구분
    "it": "IT", "energy & chemicals": "MAT", "heavy industries": "IND",
    "steels & materials": "MAT", "constructions": "IND",
    # 기타 흔한 표기
    "financial": "FIN", "health": "HC", "materials & chemicals": "MAT",
    "communication": "CS", "information technology services": "IT",
}


def canon(name):
    """섹터 표기 → (코드, 영문, 한글). 모르는 표기는 None."""
    if not name:
        return None
    code = ALIAS.get(str(name).strip().lower())
    return BY_CODE.get(code) if code else None


def order_index(code):
    for i, (c, _e, _k) in enumerate(GICS):
        if c == code:
            return i
    return 99
