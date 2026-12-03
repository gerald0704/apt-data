"""
공동주택 공시가격(국토교통부, 브이월드 API)을 단지별·전용면적별로 정리합니다.

사용법:  python official_price.py            # GitHub 데이터(../apt-data/regions)에 있는 단지 대상
         python official_price.py --year 2025

- 브이월드 '공동주택가격속성조회' API (getApartHousingPriceAttr), 인증키: vworld_key.txt
- 한 단지의 모든 호 공시가격을 받아 전용면적별 [면적, 중간값, 최저, 최고, 호수] 로 요약 (단위: 만원)
- official_cache.json 에 저장하며 이어받기 가능. 하루 한도 등 오류가 나면 저장 후 멈춤.
- GitHub 반영은 build_site.py 실행 시 (요약 파일에 함께 들어감)
"""
import json
import statistics
import sys
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import building_info as bi  # noqa: E402  (동 코드·지번 해석 재사용)

KEY_FILE = HERE / "vworld_key.txt"
CACHE = HERE / "official_cache.json"
REGIONS = HERE.parent / "apt-data" / "regions"
URL = "https://api.vworld.kr/ned/data/getApartHousingPriceAttr"


class StopAll(Exception):
    pass


def fetch_all(key, pnu, year):
    rows, page = {}, 1
    while True:
        q = urllib.parse.urlencode({"key": key, "pnu": pnu, "stdrYear": year, "format": "json",
                                    "numOfRows": 1000, "pageNo": page})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(f"{URL}?{q}", timeout=40) as r:
                    body = r.read().decode("utf-8")
                break
            except Exception:
                if attempt == 3:
                    raise StopAll("네트워크 오류 반복")
                time.sleep(3 * (attempt + 1))
        try:
            d = json.loads(body)
        except json.JSONDecodeError:
            raise StopAll(f"응답 해석 불가: {body[:150]}")
        resp = d.get("response")
        if isinstance(resp, dict) and str(resp.get("totalCount")) == "0":
            return list(rows.values())  # 공시가격 자료 없음 (정상)
        if "apartHousingPrices" not in d:
            # 키 오류·한도 초과 등은 다른 형식으로 옴
            raise StopAll(f"API 응답 이상: {body[:200]}")
        a = d["apartHousingPrices"]
        for f in a.get("field") or []:
            rows[(f.get("dongNm"), f.get("hoNm"))] = f  # 같은 호가 여러 번 오는 경우 하나로
        total = int(a.get("totalCount") or 0)
        if page * 1000 >= total or not a.get("field"):
            return list(rows.values())
        page += 1
        time.sleep(0.05)


def summarize(rows, year):
    by_area = {}
    for f in rows:
        try:
            area = round(float(f["prvuseAr"]), 2)
            price = int(f["pblntfPc"]) // 10000  # 원 → 만원
        except (KeyError, TypeError, ValueError):
            continue
        if price > 0:
            by_area.setdefault(area, []).append(price)
    if not by_area:
        return None
    areas = [[a, int(statistics.median(v)), min(v), max(v), len(v)] for a, v in sorted(by_area.items())]
    return {"y": year, "a": areas}


def main():
    year = int(sys.argv[sys.argv.index("--year") + 1]) if "--year" in sys.argv else date.today().year
    key = KEY_FILE.read_text(encoding="utf-8").strip()
    codes = bi.dong_codes()
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    clist = []
    for f in sorted(REGIONS.glob("*.json")):
        clist.extend(json.loads(f.read_text(encoding="utf-8")))
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}|{year}"
    todo = [c for c in clist if ck(c) not in cache]
    print(f"공시가격({year}) 조회: 단지 {len(clist)}개 중 새로 조회 {len(todo)}개")

    done = 0
    try:
        for i, c in enumerate(todo, 1):
            bj = codes.get(c["sggCode"], {}).get(c["dong"]) or codes.get(c["sggCode"], {}).get(c["dong"].split(" ")[0])
            pj = bi.parse_jibun(c.get("jibun", ""))
            if not bj or not pj:
                cache[ck(c)] = None
                continue
            plat, bun, ji = pj
            pnu = f"{c['sggCode']}{bj}{'2' if plat == '1' else '1'}{bun}{ji}"  # PNU: 1=일반, 2=산
            cache[ck(c)] = summarize(fetch_all(key, pnu, year), year)
            done += 1
            if i % 100 == 0:
                print(f"  {i}/{len(todo)}")
                CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            time.sleep(0.05)
    except StopAll as e:
        print(f"[중단] {e} - 다음 실행 때 이어서 조회합니다.")
    CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    found = sum(1 for c in clist if cache.get(ck(c)))
    print(f"이번 실행 {done}개 조회, 공시가격 있는 단지 {found}/{len(clist)}개")


if __name__ == "__main__":
    main()
