"""
건축물대장(국토교통부 건축HUB)에서 단지별 아파트 정보를 가져와 앱 데이터에 넣습니다.
  주소, 건물명, 세대수, 사용승인일(준공), 건폐율, 용적률, 주차대수

사용법:  python building_info.py
필요:    공공데이터포털 '국토교통부_건축HUB_건축물대장정보 서비스' 활용신청 (인증키는 config.txt 와 동일)
결과:    building_cache.json (다시 실행하면 이미 찾은 단지는 건너뜀)
         ../apt-price-app/data/trades.json 의 각 단지에 info 추가
"""
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
CONFIG_FILE = HERE / "config.txt"
CACHE_FILE = HERE / "building_cache.json"
APP_DATA = HERE.parent / "apt-price-app" / "data" / "trades.json"
REGIONS = HERE.parent / "apt-price-app" / "data" / "regions.json"
BASE = "https://apis.data.go.kr/1613000/BldRgstHubService"


def read_key():
    lines = [l.strip() for l in CONFIG_FILE.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    return lines[0]


def dong_codes():
    """시군구코드 -> {동이름: 법정동코드 뒤 5자리}"""
    out = {}
    for sido in json.loads(REGIONS.read_text(encoding="utf-8")):
        for sgg in sido["children"]:
            out[sgg["code"]] = {d["name"]: d["code"][5:10] for d in sgg["children"]}
    # 전남광주통합특별시(2026-07-01): 시군구코드만 12xxx 로 바뀌고 법정동 뒤 5자리는 그대로 → 새 코드에 옛 표 연결
    sg_file = REGIONS.parent / "sigungu_codes.json"
    if sg_file.exists():
        for s in json.loads(sg_file.read_text(encoding="utf-8")):
            if s.get("oldCode") in out and s["code"] not in out:
                out[s["code"]] = out[s["oldCode"]]
    # 읍·면 아래 '리' 코드 (예: '청량읍 삼정리' → 25321). 지역 목록엔 읍·면까지만 있어서, 없으면 읍·면 코드로 잘못 찾음
    if RI_CODES and RI_CODES.exists():
        for sgg, m in json.loads(RI_CODES.read_text(encoding="utf-8")).items():
            out.setdefault(sgg, {}).update(m)
    # 실거래 자료에서 모은 동 코드 (시군구가 나뉘어 동 코드가 바뀐 곳, 예: 화성시 → 4개 구)
    if DONG_EXTRA and DONG_EXTRA.exists():
        for sgg, m in json.loads(DONG_EXTRA.read_text(encoding="utf-8")).items():
            out.setdefault(sgg, {}).update(m)
    return out


DONG_EXTRA = None  # cloud_pipeline 이 state/dong_codes.json 으로 지정
RI_CODES = None  # cloud_pipeline 이 state/ri_codes.json 으로 지정 (행정표준 법정동 코드의 리 단위)


def parse_jibun(jibun: str):
    s = jibun.strip()
    plat = "1" if s.startswith("산") else "0"
    s = s.lstrip("산").strip()
    m = re.match(r"^(\d+)(?:-(\d+))?", s)
    if not m:
        return None
    return plat, m.group(1).zfill(4), (m.group(2) or "0").zfill(4)


class ApiError(Exception):
    def __init__(self, msg, quota=False):
        super().__init__(msg)
        self.quota = quota


# 초당 요청 수 제한(코드 23)을 넘지 않도록 요청 사이 간격을 둠 (여러 개를 동시에 조회해도 함께 지킴)
_gap = 1.0 / float(os.environ.get("BUILDING_RPS", "8"))
_lock = threading.Lock()
_next = [0.0]


def _pace():
    with _lock:
        now = time.time()
        t = max(now, _next[0])
        _next[0] = t + _gap
    if t > now:
        time.sleep(t - now)


def call(op, key, params):
    k = key if "%" in key else urllib.parse.quote(key, safe="")
    url = f"{BASE}/{op}?serviceKey={k}&" + urllib.parse.urlencode({**params, "numOfRows": 100, "pageNo": 1, "_type": "json"})
    for i in range(12):
        _pace()
        try:
            with urllib.request.urlopen(url, timeout=20) as resp:
                text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")
            if "PER_SECOND" not in text:
                if "LIMITED_NUMBER" in text:
                    raise ApiError("하루 한도 초과", quota=True)
                if e.code in (502, 503, 504) and i < 8:  # 서버가 잠깐씩 끊김 → 바로 다시
                    time.sleep(1 + i)
                    continue
                raise urllib.error.HTTPError(e.url, e.code, e.msg, e.hdrs, io.BytesIO(text.encode()))
        if not text.strip() and i < 8:  # 빈 응답이 가끔 옴 → 바로 다시
            time.sleep(1 + i)
            continue
        if "PER_SECOND" in text:  # 초당 한도 → 잠깐 쉬고 다시
            time.sleep(1 + i)
            continue
        break
    else:
        raise ApiError("초당 한도 계속")
    # 한도 초과, 서버 오류는 정상 응답(200)처럼 XML 로 올 때가 있음 → '자료 없음'으로 잘못 저장하지 않도록 오류로 알림
    if "LIMITED_NUMBER" in text:
        raise ApiError("하루 한도 초과", quota=True)
    try:
        body = json.loads(text)
    except ValueError:
        raise ApiError(text[:80])
    items = (body.get("response", {}).get("body", {}) or {}).get("items") or {}
    item = items.get("item", []) if isinstance(items, dict) else []
    return item if isinstance(item, list) else [item]


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parking_total(it):
    fields = ["indrMechUtcnt", "indrAutoUtcnt", "oudrMechUtcnt", "oudrAutoUtcnt"]
    vals = [num(it.get(f)) for f in fields]
    vals = [v for v in vals if v is not None]
    return int(sum(vals)) if vals else None


def to_info(it):
    apr = str(it.get("useAprDay") or "").strip()
    hhld = num(it.get("hhldCnt"))
    return {
        "addr": (it.get("platPlc") or "").strip() or None,
        "road": (it.get("newPlatPlc") or "").strip() or None,
        "fullName": (it.get("bldNm") or "").strip() or None,
        "hhld": int(hhld) if hhld else None,
        "useApr": apr[:6] if len(apr) >= 6 else None,
        "bcRat": round(num(it.get("bcRat")), 2) if num(it.get("bcRat")) else None,
        "vlRat": round(num(it.get("vlRat")), 2) if num(it.get("vlRat")) else None,
        "parking": parking_total(it),
        # 추가 기록 (앱 첫 화면 자료에는 넣지 않고 기록으로 보관)
        "platArea": num(it.get("platArea")) or None,   # 대지면적 ㎡
        "archArea": num(it.get("archArea")) or None,   # 건축면적 ㎡
        "totArea": num(it.get("totArea")) or None,     # 연면적 ㎡
        "useAprDay": day(it.get("useAprDay")),         # 준공일 (사용승인일, 일까지)
    }


def day(v):
    v = str(v or "").strip()
    return v if len(v) == 8 and v.isdigit() else None


def dong_details(info, apts, homes):
    """동별 건물에서 층수 등 기록 (이미 받은 표제부만 사용, 추가 조회 없음)"""
    rows = homes or apts
    n = lambda x, k: num(x.get(k)) or 0
    info["floors"] = int(max(n(x, "grndFlrCnt") for x in rows)) or None   # 최고 층수
    info["ugFloors"] = int(max(n(x, "ugrndFlrCnt") for x in rows)) or None  # 지하 층수
    # 동별 [동 이름, 지상층, 세대수]
    info["dongs"] = [[(x.get("dongNm") or "").strip(), int(n(x, "grndFlrCnt")), int(n(x, "hhldCnt"))] for x in rows]
    info["v"] = 2


def building_kind(apts):
    """주거동(공동주택)의 용도 설명으로 건축물 종류 판단
    예: '아파트' → 아파트, '아파트, 제1,2종근린생활시설' → 주상복합"""
    text = " ".join(f"{x.get('mainPurpsCdNm') or ''} {x.get('etcPurps') or ''}" for x in apts)
    if "도시형" in text:
        return "도시형생활주택"
    if "아파트" in text:
        if any(k in text for k in ("근린생활", "판매시설", "업무시설", "오피스텔")):
            return "주상복합"
        return "아파트"
    if "연립" in text:
        return "연립주택"
    if "다세대" in text:
        return "다세대주택"
    return None


def lookup(c, key, codes):
    bj = codes.get(c["sggCode"], {}).get(c["dong"]) or codes.get(c["sggCode"], {}).get(c["dong"].split(" ")[0])
    pj = parse_jibun(c.get("jibun", ""))
    if not bj or not pj:
        return None
    plat, bun, ji = pj
    params = {"sigunguCd": c["sggCode"], "bjdongCd": bj, "platGbCd": plat, "bun": bun, "ji": ji}
    # 1) 총괄표제부 (여러 동으로 된 단지 전체)
    info = None
    items = call("getBrRecapTitleInfo", key, params)
    main_bld = None
    if items:
        best = max(items, key=lambda x: num(x.get("hhldCnt")) or 0)
        info = to_info(best)
        main_bld = num(best.get("mainBldCnt"))
        if info["parking"] == 0:
            info["parking"] = None

    # 2) 표제부 (동별 건물): 아파트 동 수 세기 + 총괄표제부의 빈 항목 채우기 (오래된 단지에 흔함)
    titles = call("getBrTitleInfo", key, params)
    apts = [x for x in titles if "공동주택" in (x.get("mainPurpsCdNm") or "") or num(x.get("hhldCnt"))]
    # 동 수: 세대가 있는 주거동만 (관리동·경로당·어린이집 등 부대시설 제외)
    homes = [x for x in apts if (num(x.get("hhldCnt")) or 0) > 0 or (num(x.get("hoCnt")) or 0) > 0]
    if not apts:
        if info is not None:
            info["dongCnt"] = int(main_bld) if main_bld else None  # 동별 기록이 없으면 총괄의 주건축물 수
            info["kind"] = None
            info["v"] = 2
        return info
    kind = building_kind(homes or apts)
    if info is not None:
        info["dongCnt"] = len(homes) or len(apts)
        info["kind"] = kind
        dong_details(info, apts, homes)
        if all(info[k] for k in ("useApr", "bcRat", "vlRat", "parking")):
            return info
    fill = to_info(max(apts, key=lambda x: num(x.get("hhldCnt")) or 0))
    if info is None:
        info = fill
        hh = sum(num(x.get("hhldCnt")) or 0 for x in apts)
        info["hhld"] = int(hh) if hh else info["hhld"]
        info["dongCnt"] = len(homes) or len(apts)
        info["kind"] = kind
        dong_details(info, apts, homes)
    aprs = sorted(str(x.get("useAprDay") or "")[:6] for x in apts if len(str(x.get("useAprDay") or "")) >= 6)
    if not info["useApr"] and aprs:
        info["useApr"] = aprs[0]  # 가장 이른 사용승인
    for k in ("bcRat", "vlRat"):
        if not info[k]:
            vals = [to_info(x)[k] for x in apts if to_info(x)[k]]
            info[k] = vals[0] if vals else None
    if not info["parking"]:
        p = sum(parking_total(x) or 0 for x in apts)
        info["parking"] = p or None
    for k in ("fullName", "addr", "road", "platArea", "archArea", "totArea", "useAprDay"):
        info[k] = info[k] or fill[k]
    return info


def main():
    # --site: GitHub 데이터(../apt-data/regions)의 전국 단지를 대상으로 (앱 내장 데이터 대신)
    site_mode = "--site" in sys.argv
    key = read_key()
    codes = dong_codes()
    if site_mode:
        payload = None
        clist = []
        for f in sorted((HERE.parent / "apt-data" / "regions").glob("*.json")):
            clist.extend(json.loads(f.read_text(encoding="utf-8")))
    else:
        payload = json.loads(APP_DATA.read_text(encoding="utf-8"))
        clist = payload["complexes"]
    cache = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.exists() else {}
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}"
    # 아직 안 찾은 단지 + 예전에 찾았지만 '동 수'나 '건축물 종류'가 없는 단지
    todo = [c for c in clist if ck(c) not in cache
            or (cache[ck(c)] and ("dongCnt" not in cache[ck(c)] or "kind" not in cache[ck(c)]))]
    print(f"건축물대장 조회: 단지 {len(clist)}개 중 새로 조회 {len(todo)}개")

    for i, c in enumerate(todo, 1):
        try:
            cache[ck(c)] = lookup(c, key, codes)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if "NOT_REGISTERED" in body:
                sys.exit("[오류] 인증키가 건축물대장 API에 등록되지 않았습니다.\n"
                         " -> 공공데이터포털에서 '국토교통부_건축HUB_건축물대장정보 서비스' 활용신청 후 1~2시간 뒤 다시 실행하세요.")
            if e.code == 429 or "LIMITED" in body:
                print("[중단] 오늘 호출 한도에 도달했습니다. 내일 다시 실행하면 이어서 조회합니다.")
                break
        except Exception:
            cache[ck(c)] = None
        if i % 200 == 0:
            print(f"  {i}/{len(todo)}")
            CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        time.sleep(0.05)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    found = sum(1 for c in clist if cache.get(ck(c)))
    if site_mode:
        print(f"완료: 정보 찾은 단지 {found}/{len(clist)}개 (GitHub 반영은 build_site.py 실행 시)")
        return
    # 앱 데이터 저장 (정보 합치기 + 지역별 파일 나누기는 collect_trades 의 저장 함수가 처리)
    sys.path.insert(0, str(HERE))
    import collect_trades
    collect_trades.save_app_data(payload)
    print(f"완료: 정보 찾은 단지 {found}/{len(clist)}개")


if __name__ == "__main__":
    main()
