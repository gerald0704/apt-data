"""
KB 주간 아파트 시계열(KB부동산 'KB통계' 공개 엑셀)을 받아 지역별 지수로 정리합니다.

사용법:  python kb_weekly.py          # 새 주간 파일이 있으면 받아서 GitHub(apt-data/indices/kb.json)에 반영
         python kb_weekly.py --force  # 새 파일이 없어도 다시 만들기

- KB부동산 웹사이트가 공개하는 파일 목록/다운로드 주소를 그대로 사용합니다 (매주 1개 파일).
- 매매지수·전세지수 시트에서 최근 3년치(약 156주)만 뽑습니다.
- 지역 이름을 우리 시군구 코드(sigungu_codes.json)에 맞춰 붙입니다. 맞출 수 없는 묶음 지역(예: 강북14개구)은 이름으로만 저장.
출처 표기: "KB부동산 주간 아파트 시계열"
"""
import json
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

import os

HERE = Path(__file__).parent
KB_DIR = Path(os.environ.get("KB_DIR", HERE / "kb"))
# 데이터 저장소 위치: PC에서는 ../apt-data, GitHub 자동 실행에서는 APT_SITE 로 지정
SITE = Path(os.environ.get("APT_SITE", HERE.parent / "apt-data"))
OUT = SITE / "indices" / "kb.json"
STATE = KB_DIR / "last.json"
API = "https://api.kbland.kr/land-extra/statistics"
WEEKS = 160

SIDO_ALIASES = {
    "서울": "서울특별시", "부산": "부산광역시", "대구": "대구광역시", "인천": "인천광역시", "광주": "광주광역시",
    "대전": "대전광역시", "울산": "울산광역시", "세종": "세종특별자치시", "경기": "경기도", "강원": "강원특별자치도",
    "충북": "충청북도", "충남": "충청남도", "전북": "전북특별자치도", "전남": "전라남도", "경북": "경상북도",
    "경남": "경상남도", "제주": "제주특별자치도",
}


# KB 엑셀의 지역 이름 → 우리 시도 이름
RENAMES = {"(구)광주광역시": "광주광역시", "(구)전라남도": "전라남도", "제주도": "제주특별자치도"}
# 시도처럼 보이지만 여러 지역을 묶은 항목
GROUPS = {"수도권", "기타지방", "전남광주통합특별시"}


def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def latest_weekly_file():
    """최근 2달 목록에서 가장 최근 '주간시계열' 엑셀 찾기"""
    end = date.today()
    start = (end.replace(day=1) - timedelta(days=40)).replace(day=1)
    q = urllib.parse.urlencode({"주월간구분": 0, "기준년월시작일": start.isoformat(), "기준년월종료일": end.isoformat()})
    data = http_json(f"{API}/reference?{q}")["dataBody"]["data"]
    files = []

    def walk(o):
        if isinstance(o, dict):
            if "원본파일명" in o and "주간시계열" in str(o["원본파일명"]):
                files.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    if not files:
        return None
    return max(files, key=lambda f: f.get("기준년월일") or f["원본파일명"])


def download(f):
    KB_DIR.mkdir(exist_ok=True)
    urlpath = f"{f['파일경로']}/{f['파일명']}"
    url = f"{API}/getfiledown?" + urllib.parse.urlencode({"urlpath": urlpath, "filename": f["원본파일명"]})
    dest = KB_DIR / f["원본파일명"].replace("주간시계열", "weekly")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as out:
        out.write(r.read())
    return dest


def region_matcher():
    sgg = json.loads((HERE / "sigungu_codes.json").read_text(encoding="utf-8"))
    sido_codes = {}
    for s in sgg:
        sido_codes.setdefault(s["sido"], s["code"][:2])

    def match(sido, name):
        name = name.strip()
        if name in sido_codes:
            return sido_codes[name]
        cands = [s for s in sgg if s["sido"] == sido]
        for s in cands:
            if s["name"] == name or s["name"].replace(" ", "") == name.replace(" ", ""):
                return s["code"]
        for s in cands:  # '수원 장안구' ↔ '수원시 장안구'
            if s["name"].replace("시 ", " ") == name:
                return s["code"]
        return None
    return match, set(sido_codes)


def parse_sheet(ws, match, sidos):
    rows = list(ws.iter_rows(values_only=True))
    header = next(r for r in rows if r and r[0] == "구분")
    data_rows = [r for r in rows if r and isinstance(r[0], datetime)]
    data_rows = data_rows[-WEEKS:]
    out = {}
    sido, city = None, None
    for col, name in enumerate(header):
        if col == 0 or not name:
            continue
        name = str(name).strip()
        full = RENAMES.get(name, SIDO_ALIASES.get(name, name))
        key = None
        if name == "전국":
            key = "00"
        elif full in sidos:
            sido, city = full, None  # 시도 시작
            key = match(sido, full)
        elif "개" in name or name in GROUPS:
            city = None  # 강북14개구·수도권 같은 묶음 지역
        elif sido:
            metro = sido.endswith(("특별시", "광역시"))
            if not metro and name.endswith("시"):
                city = name  # 도 안의 시 (예: 성남시) - 뒤따르는 구는 이 시 소속
                key = match(sido, name)
            elif not metro and city and name.endswith("구"):
                key = match(sido, f"{city} {name}")
                full = f"{city} {name}"
            else:
                key = match(sido, name)
        series = [[r[0].strftime("%Y-%m-%d"), round(float(r[col]), 3)]
                  for r in data_rows if col < len(r) and isinstance(r[col], (int, float))]
        if not series:
            continue
        label = full if (not sido or full == sido) else f"{sido} {full}"
        out[key or f"name:{label}"] = {"name": label, "series": series}
    return out


def build(xlsx):
    import openpyxl
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    match, sidos = region_matcher()
    sale = parse_sheet(wb["3.매매지수"], match, sidos)
    jeonse = parse_sheet(wb["4.전세지수"], match, sidos)
    regions = {}
    for k, v in sale.items():
        regions[k] = {"name": v["name"], "sale": v["series"]}
    for k, v in jeonse.items():
        regions.setdefault(k, {"name": v["name"]})["jeonse"] = v["series"]
    last = max((s[-1][0] for r in regions.values() for s in [r.get("sale") or []] if s), default="")
    payload = {"source": "KB부동산 주간 아파트 시계열", "updated": last, "regions": regions}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    matched = sum(1 for k in regions if not k.startswith("name:"))
    print(f"KB 지수 저장: 지역 {len(regions)}개 (시군구 코드 연결 {matched}개), 기준일 {last} -> {OUT}")
    return last


def push(msg):
    def git(*a):
        return subprocess.run(["git", *a], cwd=SITE, capture_output=True, text=True, encoding="utf-8")
    git("add", "indices/kb.json")
    r = git("commit", "-q", "-m", msg)
    if "nothing to commit" in (r.stdout + r.stderr):
        print("바뀐 내용 없음")
        return
    r = git("push", "-q")
    print("GitHub 에 올림" if r.returncode == 0 else f"[오류] 올리기 실패: {r.stderr[:200]}")


def main():
    f = latest_weekly_file()
    if not f:
        sys.exit("[오류] KB 주간 시계열 파일을 찾지 못했습니다.")
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    if state.get("file") == f["원본파일명"] and "--force" not in sys.argv:
        print(f"새 파일 없음 (최신: {f['원본파일명']})")
        return
    print(f"새 파일: {f['원본파일명']} 받는 중…")
    xlsx = download(f)
    last = build(xlsx)
    STATE.write_text(json.dumps({"file": f["원본파일명"], "checked": date.today().isoformat()},
                                ensure_ascii=False), encoding="utf-8")
    if "--no-push" not in sys.argv:
        push(f"KB 주간 지수 갱신 ({last})")


if __name__ == "__main__":
    main()
