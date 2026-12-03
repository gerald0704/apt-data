"""
한국부동산원 주간 아파트 가격지수 (R-ONE 오픈API) → 지역별 지수 파일

사용법:  python reb_weekly.py            # 받아서 GitHub(apt-data/indices/reb.json)에 반영
         python reb_weekly.py --no-push

- 인증키: reb_key.txt
- 통계표: (주) 매매가격지수 T244183132827305, (주) 전세가격지수 T247713133046872 (항목 10001 = 지수)
- 최근 약 3년치(160주). 지역 경로(예: 서울>강남지역>동남권>강남구)를 시군구 코드에 연결.
출처 표기: "한국부동산원 전국주택가격동향조사(주간)"
"""
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import truststore

truststore.inject_into_ssl()  # reb.or.kr 인증서를 윈도우 인증서 저장소로 확인

import os

HERE = Path(__file__).parent
# 데이터 저장소 위치: PC에서는 ../apt-data, GitHub 자동 실행에서는 APT_SITE 로 지정
SITE = Path(os.environ.get("APT_SITE", HERE.parent / "apt-data"))
OUT = SITE / "indices" / "reb.json"
API = "https://www.reb.or.kr/r-one/openapi"
TABLES = {"sale": "T244183132827305", "jeonse": "T247713133046872"}
SHORT_SIDO = {
    "서울": "서울특별시", "부산": "부산광역시", "대구": "대구광역시", "인천": "인천광역시", "광주": "광주광역시",
    "대전": "대전광역시", "울산": "울산광역시", "세종": "세종특별자치시", "경기": "경기도", "강원": "강원특별자치도",
    "충북": "충청북도", "충남": "충청남도", "전북": "전북특별자치도", "전남": "전라남도", "경북": "경상북도",
    "경남": "경상남도", "제주": "제주특별자치도",
}


def call(op, **params):
    # 인증키: GitHub 자동 실행에서는 비밀 저장소(REB_KEY), PC에서는 reb_key.txt
    key = (os.environ.get("REB_KEY") or (HERE / "reb_key.txt").read_text(encoding="utf-8")).strip().lstrip("﻿")
    q = urllib.parse.urlencode({"KEY": key, "Type": "json", **params})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(f"{API}/{op}.do?{q}", timeout=60) as r:
                d = json.loads(r.read().decode("utf-8"))
            break
        except Exception:
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))
    if "RESULT" in d:
        code = d["RESULT"].get("CODE")
        if code == "INFO-200":
            return []
        raise RuntimeError(f"R-ONE 오류: {d['RESULT']}")
    return d[op][1]["row"]


def code_matcher():
    sgg = json.loads((HERE / "sigungu_codes.json").read_text(encoding="utf-8"))
    sido_code = {}
    for s in sgg:
        sido_code.setdefault(s["sido"], s["code"][:2])

    def match(fullnm):
        parts = fullnm.split(">")
        if parts[0] == "전국" and len(parts) == 1:
            return "00"
        sido = SHORT_SIDO.get(parts[0])
        if not sido:
            return None
        if len(parts) == 1:
            return sido_code.get(sido)
        last = parts[-1]
        cands = [s for s in sgg if s["sido"] == sido]
        # 도 안의 시+구: '...>성남시>분당구' → '성남시 분당구'
        if len(parts) >= 2 and parts[-2].endswith("시") and last.endswith("구"):
            name = f"{parts[-2]} {last}"
            for s in cands:
                if s["name"] == name:
                    return s["code"]
        for s in cands:
            if s["name"] == last:
                return s["code"]
        if sido == "세종특별자치시" and last in ("세종", "세종시"):
            return cands[0]["code"] if cands else None
        return None
    return match


def main():
    match = code_matcher()
    regions_meta = [r for r in call("SttsApiTblItm", STATBL_ID=TABLES["sale"], pSize=500) if r["ITM_TAG"] == "분류"]
    start = date.today() - timedelta(weeks=160)
    start_wk = f"{start.isocalendar()[0]}{start.isocalendar()[1]:02d}"
    # 지역을 지정하지 않고 기간 전체를 1,000줄씩 한꺼번에 받기 (지역별로 따로 요청하는 것보다 요청 수가 훨씬 적음)
    by_cls = {}
    for kind, tbl in TABLES.items():
        page = 1
        while True:
            t0 = time.time()
            rows = call("SttsApiTblData", STATBL_ID=tbl, DTACYCLE_CD="WK", ITM_ID=10001,
                        START_WRTTIME=start_wk, pIndex=page, pSize=1000)
            print(f"  {kind} {page}쪽: {len(rows)}줄 ({time.time() - t0:.1f}초)", flush=True)
            for r in rows:
                if r.get("DTA_VAL") is None:
                    continue
                by_cls.setdefault(r["CLS_ID"], {}).setdefault(kind, []).append(
                    [r["WRTTIME_DESC"], round(float(r["DTA_VAL"]), 3)])
            if len(rows) < 1000:
                break
            page += 1
            time.sleep(0.2)

    regions = {}
    for m in regions_meta:
        full = m["ITM_FULLNM"]
        data = by_cls.get(m["ITM_ID"], {})
        if "sale" not in data:
            continue
        entry = {"name": full.replace(">", " ")}
        for kind, series in data.items():
            entry[kind] = sorted(series)
        regions[match(full) or f"name:{entry['name']}"] = entry

    last = max((r["sale"][-1][0] for r in regions.values() if r.get("sale")), default="")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"source": "한국부동산원 전국주택가격동향조사(주간)", "updated": last, "regions": regions},
                              ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    matched = sum(1 for k in regions if not k.startswith("name:"))
    print(f"부동산원 지수 저장: 지역 {len(regions)}개 (시군구 코드 연결 {matched}개), 기준일 {last}")

    if "--no-push" not in sys.argv:
        def git(*a):
            return subprocess.run(["git", *a], cwd=SITE, capture_output=True, text=True, encoding="utf-8")
        git("add", "indices/reb.json")
        r = git("commit", "-q", "-m", f"부동산원 주간 지수 갱신 ({last})")
        if "nothing to commit" not in (r.stdout + r.stderr):
            r = git("push", "-q")
            print("GitHub 에 올림" if r.returncode == 0 else f"[오류] 올리기 실패: {r.stderr[:200]}")


if __name__ == "__main__":
    main()
