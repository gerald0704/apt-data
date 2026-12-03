"""
GitHub 서버에서 매일 실행되는 수집 프로그램 (PC가 꺼져 있어도 동작)

순서 (각 단계는 시간 제한·하루 호출 한도에 걸리면 멈추고 다음 날 이어서 진행):
  1) 실거래 수집: 아직 끝나지 않은 시군구를 하나씩 '매매+전월세 3년치 받기 → 지역 파일 만들기'
  2) 건축물대장: 세대수·동 수·건축물 종류 등이 없는 단지 조회
  3) 공시가격: 공시가격이 없는 단지 조회
  4) 지역 파일에 건축물대장·공시가격 반영, index.json 다시 만들기

진행 상태와 캐시는 저장소의 state/ 폴더에 저장 (progress.json, *_cache.json)
인증키는 GitHub 비밀 저장소(Secrets)에서 환경변수로 받음:
  DATA_GO_KR_KEY (공공데이터포털), KAKAO_KEY (카카오 REST), VWORLD_KEY (브이월드)
시간 제한(분): COLLECT_MINUTES, BUILDING_MINUTES, OFFICIAL_MINUTES
"""
import json
import os
import sys
import time
import urllib.error
from datetime import date, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("APT_SITE", SCRIPTS.parent))
STATE = ROOT / "state"
TMP = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "apt"
KEYS = TMP / "keys"
RAW = TMP / "raw"
for d in (STATE, KEYS, RAW):
    d.mkdir(parents=True, exist_ok=True)

# 인증키를 임시 파일로 (기존 수집기들이 파일에서 키를 읽음)
for env, name in (("DATA_GO_KR_KEY", "config.txt"), ("KAKAO_KEY", "kakao_key.txt"), ("VWORLD_KEY", "vworld_key.txt")):
    (KEYS / name).write_text((os.environ.get(env) or "").strip(), encoding="utf-8")

sys.path.insert(0, str(SCRIPTS))
import collect_trades as ct  # noqa: E402
import build_site as bs  # noqa: E402
import building_info as bi  # noqa: E402
import official_price as op  # noqa: E402

# 기존 수집기들의 파일 위치를 저장소 기준으로 바꿔 끼우기
ct.CONFIG_FILE = KEYS / "config.txt"
ct.KAKAO_FILE = KEYS / "kakao_key.txt"
ct.NAVER_FILE = KEYS / "naver_key_none.txt"
ct.GEO_CACHE_FILE = STATE / "geocode_cache.json"
ct.SGG_FILE = SCRIPTS / "sigungu_codes.json"
bs.RAW = RAW
bs.SITE = ROOT
bi.CONFIG_FILE = KEYS / "config.txt"
bi.CACHE_FILE = STATE / "building_cache.json"
bi.REGIONS = SCRIPTS / "regions.json"
op.KEY_FILE = KEYS / "vworld_key.txt"
op.CACHE = STATE / "official_cache.json"

def three_year_months():
    """지난달까지 최근 36개월 (예: 2026년 12월 실행 → 2023-12 ~ 2026-11)"""
    last = date.today().replace(day=1) - timedelta(days=1)
    total = last.year * 12 + last.month - 1 - 35
    start = f"{total // 12}{total % 12 + 1:02d}"
    return list(ct.month_range(start, last.strftime("%Y%m")))


MONTHS = three_year_months()
PROGRESS = STATE / "progress.json"


def minutes(name, default):
    return float(os.environ.get(name, default)) * 60


def load(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- 1) 실거래 수집

def fetch_kind(sgg, kind, key):
    """한 시군구의 3년치 매매 또는 전월세를 RAW 에 저장. 한도 초과면 ApiError"""
    out = RAW / f"{sgg['code']}_{kind}.jsonl"
    with open(out, "w", encoding="utf-8") as f:
        for ymd in MONTHS:
            for row in ct.fetch_month(ct.APIS[kind], key, sgg["code"], ymd):
                f.write(json.dumps(ct.normalize(row, kind, sgg), ensure_ascii=False) + "\n")
            time.sleep(0.05)
    (RAW / f"{sgg['code']}_{kind}.done").write_text("1", encoding="utf-8")


def step_collect():
    deadline = time.time() + minutes("COLLECT_MINUTES", 150)
    key = ct.read_first_line(ct.CONFIG_FILE)
    if not key:
        log("[건너뜀] DATA_GO_KR_KEY 없음")
        return 0
    progress = load(PROGRESS, {})
    targets = [s for s in ct.load_sigungu()
               if s["code"] not in bs.EXCLUDE_SGG and not (progress.get(s["code"], {}).get("rent"))]
    log(f"[실거래] 남은 시군구 {len(targets)}곳 (기간 {MONTHS[0]}~{MONTHS[-1]})")

    # 상세 자료 API 사용 가능 여부 확인 (안 되면 기본 매매 API)
    try:
        ct.fetch_month(ct.APIS["매매"], key, "11680", MONTHS[-1])
    except ct.ApiError as e:
        if "NOT_REGISTERED" in str(e):
            ct.APIS["매매"] = ct.TRADE_BASIC
        elif "LIMITED" in str(e) or "429" in str(e):
            log("[실거래] 오늘 호출 한도 소진 - 내일 이어서")
            return 0
        else:
            log(f"[실거래] API 오류: {e}")
            return 0

    bcache = load(STATE / "building_cache.json", {})
    ocache = load(STATE / "official_cache.json", {})
    kakao = ct.read_first_line(ct.KAKAO_FILE)
    built = 0
    for sgg in targets:
        if time.time() > deadline:
            log("[실거래] 시간 제한 - 내일 이어서")
            break
        for f in RAW.glob(f"{sgg['code']}_*"):
            f.unlink()
        stop = False
        for kind in ("매매", "전월세"):
            try:
                fetch_kind(sgg, kind, key)
            except ct.ApiError as e:
                log(f"[실거래] {sgg['sido']} {sgg['name']} {kind}: {str(e)[:80]}")
                stop = True
                break
        if not (RAW / f"{sgg['code']}_매매.done").exists():
            break  # 매매도 못 받았으면 오늘은 여기까지
        result = bs.build_region(sgg, kakao, None, bcache, ocache)
        if result:
            summary, details, _ = result
            save(ROOT / "regions" / f"{sgg['code']}.json", summary)
            save(ROOT / "details" / f"{sgg['code']}.json", details)
        rent = (RAW / f"{sgg['code']}_전월세.done").exists()
        progress[sgg["code"]] = {"sale": True, "rent": rent}
        save(PROGRESS, progress)
        built += 1
        log(f"[실거래] {sgg['sido']} {sgg['name']}: 단지 {len(result[0]) if result else 0}개"
            f"{'' if rent else ' (전월세는 내일 다시)'}")
        if stop:
            break
    return built


# ---------------------------------------------------------------- 2·3) 건축물대장·공시가격

def all_complexes():
    out = []
    for f in sorted((ROOT / "regions").glob("*.json")):
        out.extend(json.loads(f.read_text(encoding="utf-8")))
    return out


def step_building():
    deadline = time.time() + minutes("BUILDING_MINUTES", 90)
    key = ct.read_first_line(ct.CONFIG_FILE)
    codes = bi.dong_codes()
    cache = load(bi.CACHE_FILE, {})
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}"
    todo = [c for c in all_complexes() if ck(c) not in cache
            or (cache[ck(c)] and ("dongCnt" not in cache[ck(c)] or "kind" not in cache[ck(c)]))]
    log(f"[건축물대장] 조회할 단지 {len(todo)}개")
    n = 0
    for c in todo:
        if time.time() > deadline:
            log("[건축물대장] 시간 제한 - 내일 이어서")
            break
        try:
            cache[ck(c)] = bi.lookup(c, key, codes)
            n += 1
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            log(f"[건축물대장] 중단: HTTP {e.code} {body[:80]}")
            break
        except Exception:
            cache[ck(c)] = None
        if n % 200 == 0:
            save(bi.CACHE_FILE, cache)
        time.sleep(0.03)
    save(bi.CACHE_FILE, cache)
    log(f"[건축물대장] 이번에 {n}개 조회")
    return n


def step_official():
    deadline = time.time() + minutes("OFFICIAL_MINUTES", 90)
    key = op.KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        log("[공시가격] 건너뜀 (VWORLD_KEY 없음)")
        return 0
    year = date.today().year
    codes = bi.dong_codes()
    cache = load(op.CACHE, {})
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}|{year}"
    todo = [c for c in all_complexes() if ck(c) not in cache]
    log(f"[공시가격] 조회할 단지 {len(todo)}개")
    n = 0
    try:
        for c in todo:
            if time.time() > deadline:
                log("[공시가격] 시간 제한 - 내일 이어서")
                break
            bj = codes.get(c["sggCode"], {}).get(c["dong"]) or codes.get(c["sggCode"], {}).get(c["dong"].split(" ")[0])
            pj = bi.parse_jibun(c.get("jibun", ""))
            if not bj or not pj:
                cache[ck(c)] = None
                continue
            plat, bun, ji = pj
            pnu = f"{c['sggCode']}{bj}{'2' if plat == '1' else '1'}{bun}{ji}"
            cache[ck(c)] = op.summarize(op.fetch_all(key, pnu, year), year)
            n += 1
            if n % 100 == 0:
                save(op.CACHE, cache)
            time.sleep(0.03)
    except op.StopAll as e:
        log(f"[공시가격] 중단: {e}")
    save(op.CACHE, cache)
    log(f"[공시가격] 이번에 {n}개 조회")
    return n


# ---------------------------------------------------------------- 4) 반영·목록

def step_enrich_and_index():
    bcache = load(bi.CACHE_FILE, {})
    ocache = load(op.CACHE, {})
    progress = load(PROGRESS, {})
    sgg_map = {s["code"]: s for s in ct.load_sigungu()}
    years = (date.today().year, date.today().year - 1)
    index = []
    for f in sorted((ROOT / "regions").glob("*.json")):
        code = f.stem
        if code in bs.EXCLUDE_SGG:
            continue
        items = json.loads(f.read_text(encoding="utf-8"))
        changed = False
        for s in items:
            info = bcache.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}")
            if info and s.get("info") != info:
                s["info"] = info
                changed = True
            for y in years:
                o = ocache.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}|{y}")
                if o:
                    if s.get("o") != o:
                        s["o"] = o
                        changed = True
                    break
        if changed:
            save(f, items)
        pos = [s["pos"] for s in items if s.get("pos")]
        bbox = ([min(p[0] for p in pos), min(p[1] for p in pos), max(p[0] for p in pos), max(p[1] for p in pos)]
                if pos else None)
        s0 = sgg_map.get(code, {"sido": "", "name": code})
        index.append({"code": code, "sido": s0["sido"], "name": s0["name"], "count": len(items),
                      "bbox": bbox, "rent": bool(progress.get(code, {}).get("rent"))})
    save(ROOT / "index.json", {"updated": date.today().isoformat(), "period": "최근 3년", "regions": index})
    done = sum(1 for p in progress.values() if p.get("rent"))
    log(f"[목록] 지역 {len(index)}곳, 단지 {sum(r['count'] for r in index):,}개, 매매+전월세 완료 {done}곳")


if __name__ == "__main__":
    only = sys.argv[1:] or ["collect", "building", "official", "index"]
    if "collect" in only:
        step_collect()
    if "building" in only:
        step_building()
    if "official" in only:
        step_official()
    if "index" in only:
        step_enrich_and_index()
