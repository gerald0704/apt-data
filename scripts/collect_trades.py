"""
아파트 실거래가(매매 + 전월세) 수집 스크립트 (국토교통부 공공데이터 API)

사용법 (PowerShell):
    python collect_trades.py 강남구 202611                # 한 개 구, 한 달
    python collect_trades.py 서울 202512 202611           # 서울 전체, 기간 지정 (시작월 ~ 끝월)
    python collect_trades.py 경기 202611                  # 경기도 전체
    python collect_trades.py 전국 202611                  # 전국
    python collect_trades.py 11680 202611                 # 시군구 5자리 코드

옵션:
    --no-rent        전월세는 빼고 매매만 수집
    --geocode-only   수집 없이, 이미 만든 앱 데이터에 지도 좌표만 찾아 넣기

필요한 파일 (같은 폴더):
    config.txt        공공데이터포털 인증키 (일반 인증키 Decoding) - 필수
    naver_key.txt     네이버 클라우드 Maps Client ID(1줄)/Secret(2줄) - 있으면 단지 좌표를 찾아 넣음
    kakao_key.txt     카카오 REST API 키 - 네이버 대신(또는 보조로) 좌표 찾기에 사용
    sigungu_codes.json  전국 시군구 코드 (build_regions.py 로 생성)

결과:
    output/*.csv                      거래 원본 (엑셀로 열림)
    ../apt-price-app/data/trades.json 앱용 요약 데이터
"""

import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
CONFIG_FILE = HERE / "config.txt"
KAKAO_FILE = HERE / "kakao_key.txt"
NAVER_FILE = HERE / "naver_key.txt"
SGG_FILE = HERE / "sigungu_codes.json"
GEO_CACHE_FILE = HERE / "geocode_cache.json"
OUTPUT_DIR = HERE / "output"
APP_DATA = HERE.parent / "apt-price-app" / "data" / "trades.json"

APIS = {
    "매매": "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev",
    "전월세": "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
}
# '상세 자료' 활용신청이 없으면 기본 매매 API로 대신 사용
TRADE_BASIC = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTrade/getRTMSDataSvcAptTrade"

# 단지·면적·거래유형별로 앱에 넣을 개별 거래 수 (그래프의 점 + 최근 거래 목록)
# 매매는 수집 기간 전체, 전월세는 건수가 많아 최근 것만
RECENT_PER_GROUP = {"매매": 10_000, "전세": 15, "월세": 15}


def ym_index(ym: str) -> int:
    """'2024-03' -> 2000년 1월부터 센 개월 수 (앱 용량을 줄이려고 숫자로 저장)"""
    return (int(ym[:4]) - 2000) * 12 + int(ym[5:7]) - 1


class ApiError(Exception):
    pass


# ---------------------------------------------------------------- 설정 읽기

def read_first_line(path: Path) -> str:
    if not path.exists():
        return ""
    lines = [l.strip() for l in path.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    key = lines[0] if lines else ""
    return "" if "여기에" in key else key


def read_naver_keys():
    """naver_key.txt: 1줄 Client ID, 2줄 Client Secret"""
    if not NAVER_FILE.exists():
        return None
    lines = [l.strip() for l in NAVER_FILE.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    lines = [l for l in lines if "여기에" not in l]
    return (lines[0], lines[1]) if len(lines) >= 2 else None


def load_sigungu():
    if not SGG_FILE.exists():
        sys.exit("[오류] sigungu_codes.json 이 없습니다. build_regions.py 를 먼저 실행하세요.")
    return json.loads(SGG_FILE.read_text(encoding="utf-8"))


def resolve_targets(arg: str, sgg_list):
    if arg == "전국":
        return sgg_list
    if arg.isdigit() and len(arg) == 5:
        found = [s for s in sgg_list if s["code"] == arg]
        return found or [{"code": arg, "sido": "", "name": arg}]
    by_sido = [s for s in sgg_list if s["sido"].startswith(arg)]
    if by_sido:
        return by_sido
    by_name = [s for s in sgg_list if s["name"] == arg]
    if len(by_name) > 1:  # '중구'처럼 여러 시도에 있는 이름은 서울 우선
        seoul = [s for s in by_name if s["sido"].startswith("서울")]
        by_name = seoul or by_name[:1]
    if by_name:
        return by_name
    sys.exit(f"[오류] '{arg}' 을(를) 찾을 수 없습니다. 예: 서울, 경기, 강남구, 전국, 11680")


def month_range(start: str, end: str):
    y, m = int(start[:4]), int(start[4:])
    ey, em = int(end[:4]), int(end[4:])
    while (y, m) <= (ey, em):
        yield f"{y}{m:02d}"
        m += 1
        if m > 12:
            y, m = y + 1, 1


# ---------------------------------------------------------------- 공공데이터 API

def fetch_month(url_base: str, key: str, lawd_cd: str, ymd: str):
    rows, page = [], 1
    key_part = key if "%" in key else urllib.parse.quote(key, safe="")
    while True:
        params = urllib.parse.urlencode({"LAWD_CD": lawd_cd, "DEAL_YMD": ymd, "pageNo": page, "numOfRows": 1000})
        url = f"{url_base}?serviceKey={key_part}&{params}"
        body = None
        for attempt in range(5):
            try:
                with urllib.request.urlopen(url, timeout=30) as resp:
                    body = resp.read().decode("utf-8")
                break
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", errors="replace")[:300]
                if e.code >= 500 and attempt < 4:  # 서버 일시 오류는 재시도
                    time.sleep(3 * (attempt + 1))
                    continue
                raise ApiError(f"HTTP {e.code}: {detail}")
            except Exception as e:  # 연결 끊김·시간 초과 등 네트워크 문제는 잠시 후 재시도
                if attempt == 4:
                    raise ApiError(f"네트워크 오류 (5회 재시도 실패: {type(e).__name__})")
                time.sleep(3 * (attempt + 1))

        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            raise ApiError(f"응답을 읽을 수 없음: {body[:300]}")
        code = root.findtext(".//resultCode") or ""
        if code not in ("00", "000"):
            msg = root.findtext(".//resultMsg") or root.findtext(".//returnAuthMsg") or body[:300]
            raise ApiError(f"API 오류 ({code}): {msg}")

        items = root.findall(".//item")
        for item in items:
            rows.append({c.tag: (c.text or "").strip() for c in item})
        total = int(root.findtext(".//totalCount") or 0)
        if page * 1000 >= total or not items:
            return rows
        page += 1


def to_int(s) -> int:
    try:
        return int(str(s).replace(",", "").strip())
    except ValueError:
        return 0


def normalize(row, kind: str, sgg):
    """API 한 줄 -> 공통 형식"""
    extra = None
    if kind == "매매":
        trade_type = "매매"
        price = to_int(row.get("dealAmount"))
        rent = 0
        canceled = row.get("cdealType", "").strip() == "O"
        # 상세 자료에만 있는 항목: [동, 등기일자, 매수자, 매도자, 거래유형, 중개사소재지, 토지임대부]
        e = [row.get(k, "").strip() for k in
             ("aptDong", "rgstDate", "buyerGbn", "slerGbn", "dealingGbn", "estateAgentSggNm", "landLeaseholdGbn")]
        if any(e):
            extra = e
    else:
        price = to_int(row.get("deposit"))
        rent = to_int(row.get("monthlyRent"))
        trade_type = "월세" if rent > 0 else "전세"
        canceled = False
    return {
        "sido": sgg["sido"], "sgg": sgg["name"], "sggCode": sgg["code"],
        "dong": row.get("umdNm", ""), "jibun": row.get("jibun", ""),
        "name": row.get("aptNm", ""), "buildYear": to_int(row.get("buildYear")),
        "type": trade_type, "price": price, "rent": rent,
        "area": round(float(row.get("excluUseAr") or 0), 2), "floor": to_int(row.get("floor")),
        "date": f"{row.get('dealYear', '')}-{to_int(row.get('dealMonth')):02d}-{to_int(row.get('dealDay')):02d}",
        "canceled": canceled,
        "extra": extra,
    }


# ---------------------------------------------------------------- 카카오 좌표 찾기

def kakao_get(path: str, query: str, key: str):
    url = f"https://dapi.kakao.com{path}?" + urllib.parse.urlencode({"query": query, "size": 1})
    req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {key}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        docs = json.loads(resp.read().decode("utf-8")).get("documents", [])
    if docs:
        return [round(float(docs[0]["y"]), 6), round(float(docs[0]["x"]), 6)]
    return None


NAVER_GEOCODE_URLS = [
    "https://maps.apigw.ntruss.com/map-geocode/v2/geocode",
    "https://naveropenapi.apigw.ntruss.com/map-geocode/v2/geocode",
]


def naver_get(query: str, key_id: str, secret: str):
    last_err = None
    for base in NAVER_GEOCODE_URLS:
        url = base + "?" + urllib.parse.urlencode({"query": query})
        req = urllib.request.Request(url, headers={
            "x-ncp-apigw-api-key-id": key_id, "x-ncp-apigw-api-key": secret, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                addrs = json.loads(resp.read().decode("utf-8")).get("addresses", [])
            if addrs:
                return [round(float(addrs[0]["y"]), 6), round(float(addrs[0]["x"]), 6)]
            return None
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 404:
                continue  # 다른 주소로 재시도
            raise
    if last_err:
        raise last_err
    return None


def geocode_complexes(complexes, kakao_key: str, naver_keys):
    cache = json.loads(GEO_CACHE_FILE.read_text(encoding="utf-8")) if GEO_CACHE_FILE.exists() else {}
    todo = [c for c in complexes if not cache.get(c["geoKey"])]
    provider = "네이버" if naver_keys else "카카오"
    print(f"좌표 찾기({provider}): {len(complexes)}개 단지 중 새로 찾을 곳 {len(todo)}개")
    for i, c in enumerate(todo, 1):
        pos = None
        try:
            addr = f"{c['sido']} {c['sgg']} {c['dong']} {c['jibun']}".strip()
            if naver_keys and c["jibun"]:
                pos = naver_get(addr, *naver_keys)
            if not pos and kakao_key:
                if c["jibun"]:
                    pos = kakao_get("/v2/local/search/address.json", addr, kakao_key)
                if not pos:
                    pos = kakao_get("/v2/local/search/keyword.json", f"{c['sgg']} {c['dong']} {c['name']}", kakao_key)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print(f"[경고] {provider} 키 오류 (HTTP {e.code}) - 좌표 찾기를 중단합니다. "
                      "(네이버: Geocoding 서비스 사용 설정과 Client ID/Secret 확인)")
                break
        except Exception:
            pass
        cache[c["geoKey"]] = pos
        if i % 200 == 0:
            print(f"  {i}/{len(todo)}")
            GEO_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        time.sleep(0.05)
    GEO_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    for c in complexes:
        c["pos"] = cache.get(c["geoKey"])


# ---------------------------------------------------------------- 앱 데이터 만들기

def build_app_data(label: str, trades, kakao_key: str):
    groups = defaultdict(list)
    info = {}
    for t in trades:
        if t["canceled"]:
            continue
        ck = (t["sggCode"], t["dong"], t["jibun"], t["name"])
        info.setdefault(ck, t)
        groups[(ck, t["type"], t["area"])].append(t)

    complexes = {}
    for ck, t in info.items():
        complexes[ck] = {
            "sido": t["sido"], "sgg": t["sgg"], "sggCode": t["sggCode"], "dong": t["dong"],
            "jibun": t["jibun"], "name": t["name"], "buildYear": t["buildYear"],
            "geoKey": "|".join(ck), "groups": [],
        }

    for (ck, ttype, area), items in groups.items():
        items.sort(key=lambda x: x["date"], reverse=True)
        monthly = defaultdict(list)
        for x in items:
            monthly[x["date"][:7]].append(x["price"])
        complexes[ck]["groups"].append({
            "t": ttype, "a": area,
            "m": [[ym_index(ym), round(sum(v) / len(v)), len(v)] for ym, v in sorted(monthly.items())],
            "r": [[x["date"], x["floor"], x["price"], x["rent"]] + ([x["extra"]] if x.get("extra") else [])
                  for x in items[:RECENT_PER_GROUP[ttype]]],
        })

    clist = list(complexes.values())
    naver_keys = read_naver_keys()
    if naver_keys or kakao_key:
        geocode_complexes(clist, kakao_key, naver_keys)
    else:
        print("[안내] naver_key.txt / kakao_key.txt 가 없어 지도 좌표는 넣지 않았습니다.")
        for c in clist:
            c["pos"] = None

    out = []
    for c in clist:
        out.append({
            "sido": c["sido"], "sgg": c["sgg"], "sggCode": c["sggCode"], "dong": c["dong"],
            "jibun": c["jibun"], "name": c["name"], "buildYear": c["buildYear"], "pos": c["pos"],
            "groups": c["groups"],
        })
    payload = {"region": label, "sample": False, "updated": date.today().isoformat(), "complexes": out}
    save_app_data(payload)


GBN_CODE = {"개인": "개", "법인": "법", "공공기관": "공", "기타": "기", "중개거래": "중", "직거래": "직"}


def compact_details(payload):
    """매매 상세 항목을 짧게 줄여 앱 용량 절약
    원래: [동, '24.02.15', '개인', '법인', '중개거래', '서울 송파구', 'N']
    줄임: [동, '240215', '개법중', 중개사지역번호(payload['agents'] 위치), 토지임대부면 1]
    """
    agents = payload.get("agents") or []
    idx = {a: i for i, a in enumerate(agents)}
    for c in payload["complexes"]:
        for g in c["groups"]:
            for r in g["r"]:
                if len(r) < 5 or len(r[4]) != 7:
                    continue  # 이미 줄였거나 상세 항목 없음
                dong, rg, b, s, d, ag, land = r[4]
                code = "".join(GBN_CODE.get(v, "-") for v in (b, s, d))
                if ag and ag not in idx:
                    idx[ag] = len(agents)
                    agents.append(ag)
                e = [dong, "".join(ch for ch in rg if ch.isdigit()), code, idx[ag] if ag else -1]
                if land == "Y":
                    e.append(1)
                r[4] = e
    payload["agents"] = agents


def write_chunks(payload):
    """앱이 로딩 화면에서 하나씩 읽을 수 있게 시군구별 파일(.dat)로 나눠 저장
    apt-price-app/data/chunks/
        11680.dat ...   단지 목록 (JSON)
        meta.json       지역명·갱신일·중개사지역표 (앱 코드에 포함되는 작은 파일)
        index.js        파일 목록 (앱이 읽는 순서)
    """
    folder = APP_DATA.parent / "chunks"
    folder.mkdir(exist_ok=True)
    for old in folder.glob("*.dat"):
        old.unlink()
    by_sgg = defaultdict(list)
    for c in payload["complexes"]:
        by_sgg[c["sggCode"]].append(c)
    entries = []
    for code in sorted(by_sgg):
        items = by_sgg[code]
        (folder / f"{code}.dat").write_text(json.dumps(items, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        entries.append((code, f"{items[0]['sido']} {items[0]['sgg']}", len(items)))
    meta = {k: payload.get(k) for k in ("region", "sample", "updated", "agents")}
    (folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    lines = ["// 수집기(collect_trades.py)가 자동으로 만드는 파일입니다. 직접 고치지 마세요.",
             "export default ["]
    for code, name, n in entries:
        lines.append(f"  {{ code: '{code}', name: '{name}', count: {n}, file: require('./{code}.dat') }},")
    lines.append("];")
    (folder / "index.js").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"앱용 지역 파일 {len(entries)}개 -> {folder}")


def save_app_data(payload):
    compact_details(payload)
    out = payload["complexes"]
    # 건축물대장 정보(building_info.py 결과)가 있으면 함께 넣기
    bcache_file = HERE / "building_cache.json"
    if bcache_file.exists():
        bcache = json.loads(bcache_file.read_text(encoding="utf-8"))
        for c in out:
            info = bcache.get(f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}")
            if info:
                c["info"] = info
    APP_DATA.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    write_chunks(payload)
    with_pos = sum(1 for c in out if c["pos"])
    print(f"앱 데이터 갱신: 단지 {len(out)}개 (좌표 있음 {with_pos}개), "
          f"{APP_DATA.stat().st_size // 1024} KB -> {APP_DATA}")


def geocode_only():
    """이미 만든 앱 데이터에 좌표만 다시 찾아 넣기 (공공데이터 API 호출 없음)"""
    payload = json.loads(APP_DATA.read_text(encoding="utf-8"))
    clist = payload["complexes"]
    if any("jibun" not in c for c in clist):
        sys.exit("[오류] 앱 데이터에 지번 정보가 없습니다. 수집을 한 번 다시 실행하세요.")
    for c in clist:
        c["geoKey"] = "|".join([c["sggCode"], c["dong"], c["jibun"], c["name"]])
    naver_keys, kakao_key = read_naver_keys(), read_first_line(KAKAO_FILE)
    if not (naver_keys or kakao_key):
        sys.exit("[오류] naver_key.txt 또는 kakao_key.txt 에 키를 넣어주세요.")
    geocode_complexes(clist, kakao_key, naver_keys)
    for c in clist:
        c.pop("geoKey", None)
    save_app_data(payload)


# ---------------------------------------------------------------- 실행

def main():
    if "--geocode-only" in sys.argv:
        return geocode_only()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    with_rent = "--no-rent" not in sys.argv
    if len(args) < 2:
        print(__doc__)
        sys.exit(1)

    key = read_first_line(CONFIG_FILE)
    if not key:
        sys.exit("[오류] config.txt 에 공공데이터포털 인증키를 넣어주세요.")
    kakao_key = read_first_line(KAKAO_FILE)

    label, start = args[0], args[1]
    end = args[2] if len(args) > 2 else start
    targets = resolve_targets(label, load_sigungu())
    months = list(month_range(start, end))
    kinds = ["매매"] + (["전월세"] if with_rent else [])
    print(f"대상: 시군구 {len(targets)}곳 × {len(months)}개월 × {'/'.join(kinds)}")

    # 매매: 상세 API 사용 가능 여부 확인 후 안 되면 기본 API 사용
    try:
        fetch_month(APIS["매매"], key, targets[0]["code"], months[0])
    except ApiError as e:
        if "NOT_REGISTERED" in str(e):
            try:
                fetch_month(TRADE_BASIC, key, targets[0]["code"], months[0])
                APIS["매매"] = TRADE_BASIC
                print("[안내] '매매 상세 자료' 대신 기본 '아파트 매매 실거래가 자료' API를 사용합니다.")
            except ApiError:
                pass

    trades = []
    for kind in kinds:
        try:
            for sgg in targets:
                n = 0
                for ymd in months:
                    rows = fetch_month(APIS[kind], key, sgg["code"], ymd)
                    trades.extend(normalize(r, kind, sgg) for r in rows)
                    n += len(rows)
                    time.sleep(0.1)
                print(f"[{kind}] {sgg['sido']} {sgg['name']}: {n}건")
        except ApiError as e:
            if kind == "매매":
                sys.exit(f"[오류] {e}\n -> 인증키가 아직 활성화 전이거나, '아파트 매매 실거래가 상세 자료' 활용신청이 안 됐을 수 있어요.")
            print(f"[경고] 전월세 수집 실패 - 매매만 사용합니다. ({e})\n"
                  " -> 공공데이터포털에서 '국토교통부_아파트 전월세 실거래가 자료' 활용신청을 확인하세요.")

    OUTPUT_DIR.mkdir(exist_ok=True)
    out = OUTPUT_DIR / f"trades_{label}_{start}_{end}.csv"
    cols = ["sido", "sgg", "dong", "jibun", "name", "buildYear", "type", "price", "rent", "area", "floor", "date", "canceled"]
    heads = ["시도", "시군구", "법정동", "지번", "단지명", "건축년도", "거래유형", "가격/보증금(만원)", "월세(만원)", "전용면적(㎡)", "층", "계약일", "해제여부"]
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(heads)
        for t in trades:
            w.writerow([t[c] for c in cols])
    print(f"\n수집 완료: 총 {len(trades)}건 -> {out}")

    build_app_data(label, trades, kakao_key)


if __name__ == "__main__":
    main()
