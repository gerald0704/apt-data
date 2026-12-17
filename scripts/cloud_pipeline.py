"""
GitHub 서버에서 매일 실행되는 수집 프로그램 (PC가 꺼져 있어도 동작)

순서 (각 단계는 시간 제한·하루 호출 한도에 걸리면 멈추고 다음 날 이어서 진행):
  1) 실거래 수집: 아직 끝나지 않은 시군구를 하나씩 '매매+전월세 3년치 받기 → 지역 파일 만들기'
  2) 건축물대장: 세대수·동 수·건축물 종류 등이 없는 단지 조회
  3) 공시가격: 공시가격이 없는 단지 조회
  4) 지역 파일에 건축물대장·공시가격 반영, index.json 다시 만들기

진행 상태와 캐시는 저장소의 state/ 폴더에 저장 (progress.json, *_cache.json)
  (kapt) K-apt: 건축물대장에 주차대수가 비어 있는 단지를 K-apt 단지 정보로 채움
인증키는 GitHub 비밀 저장소(Secrets)에서 환경변수로 받음:
  DATA_GO_KR_KEY (공공데이터포털), KAKAO_KEY (카카오 REST), VWORLD_KEY (브이월드),
  KAPT_KEY (K-apt 공동주택 단지 목록·기본 정보 서비스, 공공데이터포털 키)
시간 제한(분): COLLECT_MINUTES, BUILDING_MINUTES, OFFICIAL_MINUTES, KAPT_MINUTES
"""
import json
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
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
import name_resolve as nr  # noqa: E402
import official_price as op  # noqa: E402
import kapt_info as ki  # noqa: E402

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
bi.DONG_EXTRA = STATE / "dong_codes.json"
bi.RI_CODES = STATE / "ri_codes.json"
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

# 10년치를 받을 시도 (시군구 코드 앞 2자리). 11=서울, 41=경기. state/config.json 의 ten_year_prefixes 로 바꿀 수 있음
CONFIG = STATE / "config.json"


def ten_year_prefixes():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    return tuple(cfg.get("ten_year_prefixes", ["11", "41"]))


# 국토교통부 실거래 자료가 있는 가장 오래된 달: 매매 2006년 1월, 전월세 2011년 1월
FULL_START = "200601"
RENT_START = "201101"


def full_history_prefixes():
    """2006년부터 전부 받을 시도. state/config.json 의 full_history_prefixes 로 바꿀 수 있음"""
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    return tuple(cfg.get("full_history_prefixes", ["11", "41"]))


def months_for(code):
    """시군구별 수집 기간 (모두 지난달까지)
    - 전체 기간 대상: 2006년 1월부터
    - 10년치 대상: 120개월
    - 나머지: 36개월"""
    last = date.today().replace(day=1) - timedelta(days=1)
    if code[:2] in full_history_prefixes():
        return list(ct.month_range(FULL_START, last.strftime("%Y%m")))
    if code[:2] in ten_year_prefixes():
        last = date.today().replace(day=1) - timedelta(days=1)
        total = last.year * 12 + last.month - 1 - 119
        return list(ct.month_range(f"{total // 12}{total % 12 + 1:02d}", last.strftime("%Y%m")))
    return MONTHS


def needs_work(code, p):
    """아직 끝나지 않은 시군구: 전월세까지 안 끝났거나, 기간이 모자라거나, 결과 파일이 없어진 경우"""
    if not p.get("rent"):
        return True
    # 진행 기록은 '끝남'인데 지역 파일이 없으면 (예전에 저장 충돌로 사라진 경우) 다시 수집
    if not (ROOT / "regions" / f"{code}.json").exists():
        return True
    return p.get("months", 36) < len(months_for(code))


def minutes(name, default):
    return float(os.environ.get(name, default)) * 60


def load(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- 중간 저장 (GitHub 에 올리기)
# 작업이 중간에 실패·시간 초과로 끊겨도 그때까지 한 것은 남도록 15분마다 저장
_last_checkpoint = time.time()


def checkpoint(msg, force=False):
    global _last_checkpoint
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    if not force and time.time() - _last_checkpoint < 15 * 60:
        return
    _last_checkpoint = time.time()
    import subprocess

    def git(*a):
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True)

    git("add", "regions", "details", "index.json", "state", *(["movers.json"] if (ROOT / "movers.json").exists() else []), *(["buildings"] if (ROOT / "buildings").exists() else []))
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-q", "-m", f"중간 저장: {msg}")
    for _ in range(3):
        # 다른 작업(주간 지수 등)이 먼저 올렸으면 받아 와서 합침. 같은 파일이 겹치면 이 작업의 최신 내용을 우선
        git("pull", "-q", "--rebase", "-X", "theirs")
        if git("push", "-q").returncode == 0:
            log(f"[저장] {msg}")
            return
        time.sleep(5)
    log("[저장] 중간 저장 실패 - 다음에 다시 시도")


# ---------------------------------------------------------------- 1) 실거래 수집

def fetch_kind(sgg, kind, key, months):
    """한 시군구의 매매 또는 전월세를 RAW 에 저장 (기간: months). 한도 초과면 ApiError"""
    out = RAW / f"{sgg['code']}_{kind}.jsonl"
    seen = {}  # 동 이름 → 법정동 코드 뒤 5자리 (건축물대장 조회용)
    with open(out, "w", encoding="utf-8") as f:
        for ymd in months:
            for row in ct.fetch_month(ct.APIS[kind], key, sgg["code"], ymd):
                nm, cd = (row.get("umdNm") or "").strip(), str(row.get("umdCd") or "").strip()
                if nm and len(cd) == 5:
                    seen[nm] = cd
                f.write(json.dumps(ct.normalize(row, kind, sgg), ensure_ascii=False) + "\n")
            time.sleep(0.05)
    (RAW / f"{sgg['code']}_{kind}.done").write_text("1", encoding="utf-8")
    if seen:
        extra = load(bi.DONG_EXTRA, {})
        extra.setdefault(sgg["code"], {}).update(seen)
        save(bi.DONG_EXTRA, extra)


def step_collect():
    deadline = time.time() + minutes("COLLECT_MINUTES", 150)
    key = ct.read_first_line(ct.CONFIG_FILE)
    if not key:
        log("[건너뜀] DATA_GO_KR_KEY 없음")
        return 0
    progress = load(PROGRESS, {})
    only = [p for p in os.environ.get("ONLY_PREFIXES", "").split(",") if p]
    targets = [s for s in ct.load_sigungu()
               if s["code"] not in bs.EXCLUDE_SGG and needs_work(s["code"], progress.get(s["code"], {}))
               and (not only or s["code"][:2] in only)]
    # 지역 파일이 아예 없는 곳(앱에 안 보이는 곳)을 가장 먼저,
    # 그다음 3년치가 아직 안 끝난 지역, 그다음 기간을 늘릴 지역은
    # state/config.json 의 full_history_prefixes 에 적힌 순서대로 (예: 서울 → 경기 → 나머지),
    # 같은 시도 안에서는 짧은 기간만 있는 지역부터 늘림
    full = full_history_prefixes()

    def rank(code):
        return full.index(code[:2]) if code[:2] in full else len(full)

    targets.sort(key=lambda s: ((ROOT / "regions" / f"{s['code']}.json").exists(),
                                bool(progress.get(s["code"], {}).get("rent")),
                                rank(s["code"]),
                                progress.get(s["code"], {}).get("months", 0), s["code"]))
    log(f"[실거래] 남은 시군구 {len(targets)}곳 (3년치 기간 {MONTHS[0]}~{MONTHS[-1]}, "
        f"10년치 대상 시도 {','.join(ten_year_prefixes())}, 2006년~ 대상 시도 {','.join(full_history_prefixes())})")

    # 상세 자료 API 사용 가능 여부 확인 (안 되면 기본 매매 API)
    # WAIT_FOR_QUOTA=1 이면 하루 한도가 다 찼을 때 자정(한도 초기화)까지 기다렸다가 시작
    while True:
        try:
            ct.fetch_month(ct.APIS["매매"], key, "11680", MONTHS[-1])
            break
        except ct.ApiError as e:
            if "NOT_REGISTERED" in str(e):
                ct.APIS["매매"] = ct.TRADE_BASIC
                break
            if "LIMITED" in str(e) or "429" in str(e):
                if os.environ.get("WAIT_FOR_QUOTA") == "1" and time.time() + 600 < deadline:
                    log(f"[실거래] 오늘 호출 한도 소진 - 10분 뒤 다시 확인 ({time.strftime('%H:%M', time.gmtime(time.time() + 9 * 3600))} 한국시간)")
                    time.sleep(600)
                    continue
                log("[실거래] 오늘 호출 한도 소진 - 내일 이어서")
                return 0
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
        months = months_for(sgg["code"])
        prev = progress.get(sgg["code"], {})
        upgrading = bool(prev.get("rent"))  # 3년치는 이미 있고 10년치로 늘리는 중
        stop = False
        for kind in ("매매", "전월세"):
            try:
                # 전월세는 2011년부터만 자료가 있음 (그 전 달은 호출해도 빈 결과라 건너뜀)
                fetch_kind(sgg, kind, key, months if kind == "매매" else [m for m in months if m >= RENT_START])
            except ct.ApiError as e:
                log(f"[실거래] {sgg['sido']} {sgg['name']} {kind}: {str(e)[:80]}")
                stop = True
                break
        sale_ok = (RAW / f"{sgg['code']}_매매.done").exists()
        rent_ok = (RAW / f"{sgg['code']}_전월세.done").exists()
        # 매매를 못 받았거나, 10년치로 늘리는 중인데 전월세를 못 받았으면 기존 파일을 건드리지 않고 다음 날 다시
        if not sale_ok or (upgrading and not rent_ok):
            break
        result = bs.build_region(sgg, kakao, None, bcache, ocache)
        if result:
            summary, details, _ = result
            save(ROOT / "regions" / f"{sgg['code']}.json", summary)
            save(ROOT / "details" / f"{sgg['code']}.json", details)
        elif not (ROOT / "regions" / f"{sgg['code']}.json").exists():
            # 아파트 거래가 하나도 없는 지역: 빈 파일을 남겨 매일 다시 수집하지 않게 함
            save(ROOT / "regions" / f"{sgg['code']}.json", [])
            save(ROOT / "details" / f"{sgg['code']}.json", {"agents": [], "groups": {}})
        progress[sgg["code"]] = {"sale": True, "rent": rent_ok, "months": len(months) if rent_ok else 0}
        save(PROGRESS, progress)
        built += 1
        log(f"[실거래] {sgg['sido']} {sgg['name']}: {len(months) // 12}년치, 단지 {len(result[0]) if result else 0}개"
            f"{'' if rent_ok else ' (전월세는 내일 다시)'}")
        checkpoint(f"실거래 {sgg['sido']} {sgg['name']}")
        if stop:
            break
    return built


REFRESH_FILE = STATE / "refresh.json"
NEW_TRADES_FILE = STATE / "new_trades.json"  # {시군구: [[처음 본 날, 동, 지번, 이름, 면적, 계약일, 층, 가격, 직거래], ...]}
REFRESH_BACK = 2  # 이번 달 + 앞의 2달 (실거래 신고는 계약 뒤 30일 안, 취소 신고도 반영)


def step_refresh():
    """매시간 최근 달 실거래 갱신 (2026-12-15): 예전엔 '지난달까지'를 달이 바뀔 때만 받아서
    이번 달 거래와 늦게 신고된 지난달 거래가 한 달 가까이 안 들어왔음.
    지역마다 최근 3달만 새로 받아 기존 자료에 덮어씀 (오래 갱신 안 된 지역부터, 시간 안에서)"""
    deadline = time.time() + minutes("REFRESH_MINUTES", 25)
    key = ct.read_first_line(ct.CONFIG_FILE)
    if not key:
        return 0
    progress = load(PROGRESS, {})
    t = date.today()
    first = t.year * 12 + t.month - 1 - REFRESH_BACK
    cutoff = f"{first // 12}-{first % 12 + 1:02d}"
    ymds = [f"{m // 12}{m % 12 + 1:02d}" for m in range(first, t.year * 12 + t.month)]
    done = load(REFRESH_FILE, {})
    targets = [g for g in ct.load_sigungu()
               if g["code"] not in bs.EXCLUDE_SGG and not needs_work(g["code"], progress.get(g["code"], {}))
               and (ROOT / "regions" / f"{g['code']}.json").exists()]
    targets.sort(key=lambda g: done.get(g["code"], ""))
    kakao = ct.read_first_line(ct.KAKAO_FILE)
    bcache = load(STATE / "building_cache.json", {})
    ocache = load(STATE / "official_cache.json", {})
    from datetime import datetime, timezone
    n = added = 0
    # 2026-12-17 (사용자: '운영계정이라 한도 넉넉, 최대한 돌리자'): 예전엔 지역을 하나씩 받아 1시간에 약 140곳
    # → 여러 지역을 동시에 받고(REFRESH_WORKERS), 받은 지역부터 차례로 반영 → 매시간 전국 254곳
    stop_all = threading.Event()

    def fetch_region(g):
        if stop_all.is_set() or time.time() > deadline:
            return g, None, None
        fresh = []
        try:
            for kind in ("매매", "전월세"):
                for ymd in ymds:
                    fresh += [ct.normalize(row, kind, g) for row in ct.fetch_month(ct.APIS[kind], key, g["code"], ymd)]
        except ct.ApiError as e:
            if "LIMITED" in str(e) or "429" in str(e):
                stop_all.set()
            return g, None, e
        return g, fresh, None

    pool = ThreadPoolExecutor(int(os.environ.get("REFRESH_WORKERS", "8")))
    for g, fresh, err in pool.map(fetch_region, targets):
        if err:
            log(f"[실거래 갱신] {g['sido']} {g['name']}: {str(err)[:80]}")
            continue
        if fresh is None:
            continue
        old = load(ROOT / "regions" / f"{g['code']}.json", [])
        if not old:
            continue
        (summary, details, _), n_new, new_rows = bs.refresh_region(
            g, fresh, cutoff, old, load(ROOT / "details" / f"{g['code']}.json", {}), kakao, bcache, ocache)
        if not summary:
            continue
        save(ROOT / "regions" / f"{g['code']}.json", summary)
        save(ROOT / "details" / f"{g['code']}.json", details)
        done[g["code"]] = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
        save(REFRESH_FILE, done)
        # 새로 신고된 매매 거래 기록 (주간 등락): 처음 본 날과 함께, 14일 지난 것은 지움
        today_s = date.today().isoformat()
        keep_from = (date.today() - timedelta(days=14)).isoformat()
        nt = load(NEW_TRADES_FILE, {})
        nt[g["code"]] = [r for r in nt.get(g["code"], []) if r[0] >= keep_from] + [[today_s, *r] for r in new_rows]
        save(NEW_TRADES_FILE, nt)
        n += 1
        added += n_new
        checkpoint(f"실거래 갱신 {g['name']}")
    pool.shutdown(wait=True, cancel_futures=True)
    log(f"[실거래 갱신] 최근 3달({cutoff}~) 다시 받은 지역 {n}곳 / {len(targets)}곳, 새 단지 {added}개")
    return n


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
    # 되살릴 기록 (state/building_recover.json): 다시 조회하다 실패해 빈 값으로 덮어써진 단지를 예전 기록으로 채우고 파일은 지움
    rec_file = STATE / "building_recover.json"
    if rec_file.exists():
        rec = load(rec_file, {})
        back = 0
        for k, v in rec.items():
            if not cache.get(k) and v:
                v["keep"] = 1
                cache[k] = v
                back += 1
        save(bi.CACHE_FILE, cache)
        rec_file.unlink()
        log(f"[건축물대장] 예전 기록 되살림 {back}개")
    # 기록하지 않기로 한 항목 지우기 (승강기, 구조, 내진설계, 허가일, 착공일, 높이 등)
    for v in cache.values():
        for k in ("elevators", "structure", "quake", "purpose", "hoCnt", "pmsDay", "stcnsDay", "height"):
            if v:
                v.pop(k, None)
    # 다시 조회할 단지 (state/building_retry.json): 읍·면의 '리' 단지를 읍·면 코드로 잘못 찾아 '못 찾음'이 된 것 등
    retry_file = STATE / "building_retry.json"
    if retry_file.exists():
        n = 0
        for k in load(retry_file, []):
            if k in cache and not cache[k]:
                del cache[k]
                n += 1
        save(bi.CACHE_FILE, cache)
        retry_file.unlink()
        log(f"[건축물대장] 다시 조회하려고 '못 찾음' 기록 {n}개 지움")
    # '못 찾음'은 매일 다시 조회 (갓 준공한 단지는 건축물대장이 나중에 올라옴. 2026-12-17 일주일 → 매일)
    nf_file = STATE / "building_nf_retry.txt"
    last = nf_file.read_text().strip() if nf_file.exists() else ""
    if last < date.today().isoformat():
        drop = [k for k, v in cache.items() if v is None]
        for k in drop:
            del cache[k]
        nf_file.write_text(date.today().isoformat())
        log(f"[건축물대장] 매일 다시 찾기: '못 찾음' {len(drop)}개")
    # 광주·전남(12xxx)은 법정동 코드 연결 전에 '못 찾음'으로 저장된 것이 있어 다시 조회
    for k in [k for k, v in cache.items() if v is None and k.startswith("12")]:
        del cache[k]
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}"
    # 아직 안 찾은 단지 + 예전에 찾았지만 항목이 모자란 단지 (v 2 = 층수, 승강기, 구조, 면적 등 전체 기록)
    todo = [c for c in all_complexes() if ck(c) not in cache
            or (cache[ck(c)] and cache[ck(c)].get("v") != 2 and not cache[ck(c)].get("keep"))]
    # 처음 찾는 단지 먼저, 그다음 예전 기록 보충
    # 같은 순서 안에서는 작은 단지(공시가격 호수가 적은 곳)부터: 빌라형 건물(다세대, 연립)일 가능성이 높아 앱에서 먼저 걸러지게
    units = lambda c: sum(r[4] for r in (c.get("o") or {}).get("a", [])) or 10**6
    old_kind = lambda c: bool(cache.get(ck(c))) and "kind" in cache[ck(c)]
    todo.sort(key=lambda c: (old_kind(c), units(c)))
    log(f"[건축물대장] 조회할 단지 {len(todo)}개")
    # 국토부 서버가 잠깐씩 끊김(503 SERVICETIMEOUT) → 쉬었다가 다시 시도, 그래도 안 되면 이 단지는 건너뜀
    # 하루 한도 초과(429, LIMITED)만 그날 중단
    kakao = ct.read_first_line(ct.KAKAO_FILE)

    def lookup_with_map(c):
        """건축물대장 조회. 못 찾으면 지도 위치의 실제 지번으로 한 번 더
        (실거래 신고의 동 이름이 실제와 다른 경우, 예: 경희궁자이 3단지 신고 '교남동 233' → 실제 '평동 233')"""
        info = bi.lookup(c, key, codes)
        pos = c.get("pos")
        if info is not None or not kakao or not pos:
            return info
        info = by_coord(c, pos)
        if nr.plausible(info, c, c.get("mapName") or ""):  # 그 자리의 다른 건물이 아닌지 이름 확인
            return info
        # 단지 이름으로 카카오 지도에서 실제 지번 찾기 (재개발로 지번이 바뀐 새 단지 등, 예: 경희궁자이 2단지 → 홍파동 199)
        # 분류가 '아파트'이고 이름이 맞는 곳만, 찾은 대장의 건물 이름도 맞아야 씀
        try:
            cands = nr.candidates(kakao, c)
        except Exception:
            cands = []
        for dong, jibun, place in cands[:3]:
            info = bi.lookup({**c, "dong": dong, "jibun": jibun}, key, codes)
            if nr.plausible(info, c, place):
                return info
        return None

    def by_coord(c, pos):
        try:
            url = "https://dapi.kakao.com/v2/local/geo/coord2address.json?" + urllib.parse.urlencode({"x": pos[1], "y": pos[0]})
            req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {kakao}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                a = (json.loads(r.read().decode("utf-8")).get("documents") or [{}])[0].get("address") or {}
        except Exception:
            return None
        dong = " ".join(x for x in (a.get("region_3depth_name"), a.get("region_4depth_name")) if x)
        jibun = (("산 " if a.get("mountain_yn") == "Y" else "") + (a.get("main_address_no") or "")
                 + (f"-{a['sub_address_no']}" if a.get("sub_address_no") else ""))
        if not dong or not a.get("main_address_no") or (dong, jibun) == (c["dong"], c.get("jibun", "")):
            return None
        return bi.lookup({**c, "dong": dong, "jibun": jibun}, key, codes)

    def one(c):
        waits = [0, 15, 45, 90]
        busy = 0  # 너무 빨리 불러서 생긴 429 (하루 한도와 다름) → 잠깐 쉬고 다시
        while waits:
            wait = waits.pop(0)
            if wait:
                time.sleep(wait)
            try:
                return "ok", lookup_with_map(c)
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace")
                if "LIMITED_NUMBER" in body and "PER_SECOND" not in body:
                    return "stop", f"HTTP {e.code}"
                if e.code == 429 and busy < 8:
                    busy += 1
                    waits.insert(0, 5 * busy)
                    continue
                if e.code == 429:
                    return "stop", "HTTP 429 계속"
                last = f"HTTP {e.code}"
            except bi.ApiError as e:
                if e.quota:
                    return "stop", "LIMITED"
                last = str(e)
            except Exception as e:  # 접속 끊김 등 예상 못 한 오류: '못 찾음'으로 저장하지 않고 다음에 다시
                last = f"{type(e).__name__}: {e}"[:80]
        return "fail", last

    # 여러 단지를 동시에 조회 (운영계정이라 하루 한도가 넉넉함), 저장은 한 곳에서만
    workers = int(os.environ.get("BUILDING_WORKERS", "2"))
    n = 0
    fails = 0  # 연속 실패 수
    from concurrent.futures import ThreadPoolExecutor
    it = iter(todo)
    with ThreadPoolExecutor(workers) as ex:
        running = {}
        def feed():
            while len(running) < workers * 2 and time.time() < deadline:
                c = next(it, None)
                if c is None:
                    return
                running[ex.submit(one, c)] = c
        feed()
        stop = False
        while running:
            from concurrent.futures import wait as fwait, FIRST_COMPLETED
            done, _ = fwait(list(running), return_when=FIRST_COMPLETED)
            for f in done:
                c = running.pop(f)
                status, val = f.result()
                if status == "ok":
                    old = cache.get(ck(c))
                    if val is None and old:
                        # 예전에 찾은 단지를 보충하려고 다시 조회했는데 못 찾음 → 예전 기록을 지우지 않고 그대로 둠
                        old["v"] = 2
                        old["keep"] = 1  # 보충 조회 실패, 예전 기록 유지 표시
                    else:
                        cache[ck(c)] = val
                    n += 1
                    fails = 0
                    if n % 200 == 0:
                        save(bi.CACHE_FILE, cache)
                        log(f"[건축물대장] {n}개 조회 (남은 {len(todo) - n}개)")
                        checkpoint(f"건축물대장 {n}개")
                elif status == "stop":
                    if not stop:
                        log(f"[건축물대장] 하루 한도 - 내일 이어서 ({val})")
                    stop = True
                else:
                    log(f"[건축물대장] 서버 오류 계속 ({val}) - 이 단지는 다음에")
                    fails += 1
            if fails >= 10 and not stop:
                log("[건축물대장] 서버가 계속 응답하지 않음 - 내일 이어서")
                stop = True
            if not stop:
                feed()
        if time.time() >= deadline:
            log("[건축물대장] 시간 제한 - 내일 이어서")
    save(bi.CACHE_FILE, cache)
    log(f"[건축물대장] 이번에 {n}개 조회")
    return n


PROBE_PNU = "1168010600103160000"  # 강남구 대치동 316 은마아파트 (올해 공시가격이 나왔는지 확인용)


def step_official():
    deadline = time.time() + minutes("OFFICIAL_MINUTES", 90)
    key = op.KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        log("[공시가격] 건너뜀 (VWORLD_KEY 없음)")
        return 0
    year = date.today().year
    # 공시가격은 해마다 4월 말에 나옴 → 올해 것이 아직 없으면(은마아파트로 확인) 헛조회하지 않고 끝냄
    # (예전엔 1~4월에 돌리면 단지마다 '없음'으로 저장돼서, 정작 발표 뒤에 다시 조회하지 않았음)
    try:
        if not op.fetch_all(key, PROBE_PNU, year):
            log(f"[공시가격] {year}년 공시가격 아직 안 나옴 - 다음 달 다시 확인 (지금은 {year - 1}년 값 사용)")
            return 0
    except op.StopAll as e:
        log(f"[공시가격] 중단: {e}")
        return 0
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
                checkpoint(f"공시가격 {n}개")
            time.sleep(0.03)
    except op.StopAll as e:
        log(f"[공시가격] 중단: {e}")
    save(op.CACHE, cache)
    log(f"[공시가격] 이번에 {n}개 조회")
    return n


# ---------------------------------------------------------------- K-apt (주차대수 보충, 복도·난방, 공용관리비)

KAPT_CACHE = STATE / "kapt_cache.json"
# 공용관리비 갱신 규칙
#  - 매일 한 번, 단지마다 '가진 자료보다 새로운 달'이 올라왔는지 확인 (보통 약 3개월 늦게 올라옴)
#  - 가장 빠르면 2개월 전 달부터 찾아봄 → 새 달이 나오면 그 달로 바꾸고 기준 달(feeYm)도 함께 바뀜
#  - 아직 안 올라온 달은 1번만 물어보고 넘어감 (다음 날 다시 확인)
FEE_LAG = 2       # 가장 빠르게 올라올 수 있는 달 (12월이면 10월치)
FEE_BACK = 5      # 자료가 하나도 없는 단지는 몇 달 전까지 거슬러 찾을지


def fee_months(back=FEE_BACK):
    """관리비를 찾아볼 달, 최신부터 (예: 2026년 12월 → 202610, 202609, … 202606). 달이 바뀌면 저절로 밀림"""
    t = date.today()
    end = t.year * 12 + t.month - 1 - FEE_LAG
    return [f"{m // 12}{m % 12 + 1:02d}" for m in range(end, end - back, -1)]


def fee_entry(v):
    """kapt_cache 의 관리비 기록 {ym, v, tried}. 예전 형식 {년월: 합계} 은 가장 최근 달로 바꿈"""
    if not v:
        return {}
    if "tried" in v or "v" in v:
        return v
    got = sorted((ym, x) for ym, x in v.items() if x)
    return {"ym": got[-1][0], "v": got[-1][1]} if got else {}


def kapt_extra_map(kcache):
    """K-apt 기록 → {'시군구|동|지번': {parking, hall, heat, hh(세대수), feeM2, feeYm}}
    feeM2: 가장 최근 달 단지 전체 공용관리비 ÷ 단지 전체 전용면적 합 (원/㎡·월, K-apt 값 그대로).
    앱은 이 값에 고른 평형의 전용면적을 곱해 평형별 관리비 근사값을 보여 줌"""
    out = {}
    for k, m in kcache.get("match", {}).items():
        if not m:
            continue
        a = kcache.get("apt", {}).get(m["kaptCode"]) or {}
        e = {}
        if m.get("parking"):
            e["parking"] = m["parking"]
        for f in ("hall", "heat", "hh"):
            if a.get(f):
                e[f] = a[f]
        fe = fee_entry(kcache.get("fee", {}).get(m["kaptCode"]))
        if fe.get("v") and a.get("area"):
            e["feeM2"] = round(fe["v"] / a["area"], 1)
            e["feeYm"] = fe["ym"]
        if e:
            out[k] = e
    return out


def _kname(s):
    s = re.sub(r"\(.*?\)", "", s or "")
    return re.sub(r"[\s\-·.,]|아파트|주상복합", "", s)


def kapt_name_hit(c, codes_, apts, used):
    """같은 법정동 K-apt 단지 중 이름이 같은 곳 하나 (아직 다른 단지와 짝이 없고, 세대수가 크게 다르지 않을 때만).
    재개발로 새로 지은 단지는 K-apt 주소가 예전 지번이라 지번으로는 못 찾음 (예: 답십리파크자이 1014 ↔ K-apt '답십리동 25')"""
    n = _kname(c.get("name"))
    if len(n) < 3:
        return None
    hits = [x for x in codes_ if x not in used and _kname((apts.get(x) or {}).get("name")) == n]
    if len(hits) != 1:
        return None
    hh, kh = (c.get("info") or {}).get("hhld"), (apts.get(hits[0]) or {}).get("hh")
    if hh and kh and abs(hh - kh) > max(10, 0.15 * max(hh, kh)):
        return None
    return hits[0]


def step_kapt():
    deadline = time.time() + minutes("KAPT_MINUTES", 10)
    ki.DEADLINE[0] = deadline + 120  # 마지막 조회도 2분 안에 끝냄 → 받은 자료 저장·올리기까지 시간 안에
    key = (os.environ.get("KAPT_KEY") or "").strip()
    if not key:
        log("[K-apt] 건너뜀 (KAPT_KEY 없음)")
        return 0
    codes = bi.dong_codes()
    bcache = load(bi.CACHE_FILE, {})
    # dong {법정동10자리: [단지코드]}, apt {단지코드: 기본 정보 요약}, match {단지키: {kaptCode, parking}}, fee {단지코드: {년월: 합계}}
    kcache = load(KAPT_CACHE, {})
    for k in ("dong", "apt", "match", "fee"):
        kcache.setdefault(k, {})
    if kcache.get("v") != 2:
        # 한 번만: 예전 코드가 서버 오류를 '없음'으로 저장한 빈 값 지우기 → 다시 조회
        kcache["apt"] = {c: a for c, a in kcache["apt"].items() if a and a.get("addr")}
        kcache["dong"] = {b: v for b, v in kcache["dong"].items() if v}
        kcache["match"] = {k: m for k, m in kcache["match"].items() if m}
        kcache["v"] = 2
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}"
    full = full_history_prefixes()
    rank = lambda c: full.index(c["sggCode"][:2]) if c["sggCode"][:2] in full else len(full)
    cs_all = sorted(all_complexes(), key=rank)  # 서울 → 경기 → 나머지
    used_codes = lambda: {m["kaptCode"] for m in kcache["match"].values() if m and m.get("kaptCode")}
    if kcache.get("nm") != 1:
        # 한 번만: 지번으로 못 찾은 단지를 이미 받은 동 목록에서 이름·세대수로 다시 짝짓기 (조회 없음)
        used = used_codes()
        n_nm = 0
        for c in cs_all:
            if ck(c) not in kcache["match"] or kcache["match"][ck(c)] is not None:
                continue
            bj = codes.get(c["sggCode"], {}).get(c["dong"]) or codes.get(c["sggCode"], {}).get(c["dong"].split(" ")[0])
            lst = kcache["dong"].get(c["sggCode"] + bj) if bj else None
            if lst and (hit := kapt_name_hit(c, lst, kcache["apt"], used)):
                kcache["match"][ck(c)] = {"kaptCode": hit}
                used.add(hit)
                n_nm += 1
        kcache["nm"] = 1
        save(KAPT_CACHE, kcache)
        log(f"[K-apt] 이름으로 다시 짝짓기: {n_nm}곳 찾음")

    def stopped(name, e):
        if e.kind == "key":
            log(f"[K-apt] {name}: {e} - 공공데이터포털 활용신청 확인")
        elif e.kind == "quota":
            log(f"[K-apt] {name}: 하루 한도 - 내일 이어서")
        else:
            log(f"[K-apt] {name}: 오류 {e}")

    # 1) 단지 짝짓기 (단지 목록 서비스 + 기본 정보 서비스)
    by_dong = {}
    for c in cs_all:
        if ck(c) in kcache["match"]:
            continue
        bj = codes.get(c["sggCode"], {}).get(c["dong"]) or codes.get(c["sggCode"], {}).get(c["dong"].split(" ")[0])
        if bj:
            by_dong.setdefault(c["sggCode"] + bj, []).append(c)
    matched = 0
    checked = 0
    used_set = used_codes()
    from concurrent.futures import ThreadPoolExecutor
    W = int(os.environ.get("KAPT_WORKERS", "6"))

    def fetch_dong(bjd):
        """법정동 하나: 단지 목록 + 아직 없는 단지의 기본 정보 (여러 동을 동시에 조회)"""
        try:
            codes_ = kcache["dong"].get(bjd)
            if codes_ is None:
                codes_ = [x["kaptCode"] for x in ki.complexes_in_dong(key, bjd)]
            apts = {code: ki.basic_summary(ki.basic(key, code)) for code in codes_ if code not in kcache["apt"]}
            return bjd, codes_, apts
        except ki.KaptError as e:
            if e.kind != "other":
                raise
            return bjd, None, {}  # 서버 오류가 계속된 동: 저장하지 않고 다음 실행에 다시

    def match_dong(bjd, cs):
        nonlocal matched, checked
        for c in cs:
            want = bi.parse_jibun(c.get("jibun", ""))
            hit = next((code for code in kcache["dong"][bjd]
                        if want and (j := ki.jibun_of((kcache["apt"].get(code) or {}).get("addr"), c["dong"]))
                        and bi.parse_jibun(j) == want), None)
            if not hit:  # 재개발 단지 등: K-apt 주소가 예전 지번 → 같은 동에서 이름·세대수로
                hit = kapt_name_hit(c, kcache["dong"][bjd], kcache["apt"], used_set)
                if hit:
                    used_set.add(hit)
            kcache["match"][ck(c)] = {"kaptCode": hit} if hit else None  # None: K-apt 에 없는 단지(작은 단지 등)
            matched += bool(hit)
            checked += 1

    items = list(by_dong.items())
    try:
        with ThreadPoolExecutor(W) as ex:
            for i in range(0, len(items), W * 4):
                if time.time() > deadline:
                    break
                batch = items[i:i + W * 4]
                ok = set()
                for bjd, codes_, apts in ex.map(lambda it: fetch_dong(it[0]), batch):
                    if codes_ is not None:
                        kcache["dong"][bjd] = codes_
                        kcache["apt"].update(apts)
                        ok.add(bjd)
                for bjd, cs in batch:
                    if bjd in ok:
                        match_dong(bjd, cs)
                if (i // (W * 4)) % 10 == 9:
                    save(KAPT_CACHE, kcache)
    except ki.KaptError as e:
        stopped("단지 짝짓기", e)
    save(KAPT_CACHE, kcache)
    left = sum(len(v) for v in by_dong.values()) - checked
    log(f"[K-apt] 단지 짝짓기: 이번에 {checked}개 확인, {matched}개 찾음 (남은 단지 약 {left}개)")

    # 2) 주차대수: 건축물대장에 비어 있는 단지만 (기본 정보 서비스의 상세)
    need = [c for c in cs_all if (kcache["match"].get(ck(c)) or {}).get("kaptCode")
            and ("parking" not in kcache["match"][ck(c)]
                 # 못 받은 단지(갓 준공해 K-apt에 아직 없는 곳 등)는 매일 다시 (2026-12-17 일주일 → 매일)
                 or (kcache["match"][ck(c)]["parking"] is None
                     and kcache["match"][ck(c)].get("pt", "") < date.today().isoformat()))
            and not (bcache.get(ck(c)) or {}).get("parking")]  # 건축물대장 기록이 없는 단지도 포함
    n = 0
    try:
        with ThreadPoolExecutor(W) as ex:
            for i in range(0, len(need), W * 10):
                if time.time() > deadline:
                    break
                batch = need[i:i + W * 10]
                for c, p in zip(batch, ex.map(lambda c: ki.parking(key, kcache["match"][ck(c)]["kaptCode"]), batch)):
                    kcache["match"][ck(c)]["parking"] = p
                    kcache["match"][ck(c)]["pt"] = date.today().isoformat()  # 조회한 날
                    n += 1
    except ki.KaptError as e:
        stopped("주차대수", e)
    save(KAPT_CACHE, kcache)
    log(f"[K-apt] 주차대수: 이번에 {n}개 조회 (남은 {len(need) - n}개)")

    # 3) 공용관리비: 짝지은 단지 모두, 가장 최근 달 하나만 (단지 전체 합계 + 단지 전체 전용면적 합)
    #    매일 새 달이 올라왔는지 확인해 나오면 바로 바꿈 (매달 갱신, 기준 달도 같이), 여러 단지를 동시에 조회
    months = fee_months()
    # PC에서 함께 조회한 관리비 (state/kapt_fee_pc.json: {"fee": {코드: 기록}, "apt": {코드: 기본 정보}}) → 합치고 파일 지움
    for pc_file in sorted(STATE.glob("kapt_fee_pc*.json")):  # 여러 번 올린 것이 이름을 달리해 쌓일 수 있음
        pc = load(pc_file, {})
        n_pc = 0
        for code, e in (pc.get("fee") or {}).items():
            mine = kcache["fee"].get(code) or {}
            if isinstance(e, dict) and (e.get("ym") or "") >= (mine.get("ym") or "") and not mine.get("tried", "") > e.get("tried", ""):
                kcache["fee"][code] = e
                n_pc += 1
        for code, a in (pc.get("apt") or {}).items():
            if a and "area" not in (kcache["apt"].get(code) or {}):
                kcache["apt"][code] = a
        pc_file.unlink()
        save(KAPT_CACHE, kcache)
        log(f"[K-apt] PC에서 조회한 관리비 {n_pc}개 합침 ({pc_file.name})")
    codes_fee = list(dict.fromkeys(m["kaptCode"] for c in cs_all
                                   if (m := kcache["match"].get(ck(c))) and m.get("kaptCode")))
    for code in codes_fee:
        kcache["fee"][code] = fee_entry(kcache["fee"].get(code))
    today = date.today().isoformat()
    # 오늘 아직 확인 안 했고, 가진 자료가 가장 빠른 달보다 오래된 단지만
    week_ago = (date.today() - timedelta(days=1)).isoformat()  # 2026-12-17: 관리비 없는 단지도 매일 다시 (예전 일주일)
    months_long = fee_months(12)

    def need(code):
        e = kcache["fee"][code]
        if not e.get("v") and e.get("tried"):
            # 12달 거슬러 찾아도 없던 단지(lb 표시): 매일 한 번. 예전에 5달만 찾아본 단지는 바로 다시
            return e["tried"] <= week_ago or not e.get("lb")
        return e.get("tried") != today and (e.get("ym") or "") < months[0]

    # 한 번도 조회 안 한 단지(새로 짝지은 곳 등) → 관리비가 없는 단지 → 새 달 확인 순서
    # (예전엔 지역 순서라 이미 관리비가 있는 단지의 새 달 확인에 밀려 새 단지가 며칠씩 비었음)
    todo = sorted((code for code in codes_fee if need(code)),
                  key=lambda code: 0 if not kcache["fee"][code].get("tried") else 1 if not kcache["fee"][code].get("v") else 2)

    def one(code):
        if time.time() > deadline:
            return code, None  # 시간 끝: 남은 단지는 다음 실행에
        try:
            return one_(code)
        except ki.KaptError as e:
            if e.kind != "other":
                raise
            return code, None  # 접속 끊김 등: 이 단지만 건너뛰고 다음 실행에 다시 (예전엔 작업 전체가 멈췄음)

    def one_(code):
        a = kcache["apt"].get(code) or {}
        if "area" not in a:  # 전용면적 합을 받기 전에 저장된 기본 정보 → 다시 받음
            a = kcache["apt"][code] = ki.basic_summary(ki.basic(key, code))
        e = dict(kcache["fee"].get(code) or {})
        for ym in (months if e.get("ym") else months_long):  # 자료 없는 단지는 12달 전까지 찾아봄
            if e.get("ym") and ym <= e["ym"]:
                break  # 이미 가진 자료보다 오래된 달은 볼 필요 없음
            v = ki.fee_month(key, code, ym)
            if v:
                e.update(ym=ym, v=v)
                break
        if not e.get("v"):
            e["lb"] = 1  # 12달까지 찾아봄
        e["tried"] = today
        return code, e

    n = skipped = bad_rounds = 0
    try:
        with ThreadPoolExecutor(W) as ex:
            B = max(60, W * 3)  # 한 묶음 (동시 조회 수가 많으면 묶음도 크게, 느린 응답 하나에 덜 묶이게)
            for i in range(0, len(todo), B):
                if time.time() > deadline:
                    break
                fails = 0
                for code, e in ex.map(one, todo[i:i + B]):
                    if e is None:
                        fails += 1
                        continue
                    kcache["fee"][code] = e
                    n += 1
                save(KAPT_CACHE, kcache)
                skipped += fails
                bad_rounds = bad_rounds + 1 if fails == len(todo[i:i + B]) else 0
                if bad_rounds >= 3:  # 한 묶음씩 세 번 내리 모두 실패 → 서버가 막힌 것, 다음 실행에
                    log("[K-apt] 공용관리비: 서버 접속이 계속 안 돼 멈춤 - 다음 실행에 이어서")
                    break
    except ki.KaptError as e:
        stopped("공용관리비", e)
    save(KAPT_CACHE, kcache)
    have = sum(1 for code in codes_fee if kcache["fee"][code].get("v"))
    log(f"[K-apt] 공용관리비: 이번에 {n}개 단지 조회, 접속 실패로 건너뜀 {skipped}개 (남은 {len(todo) - n}개), 자료 있는 단지 {have}/{len(codes_fee)}개 ({months[0]} 기준)")
    checkpoint("K-apt")
    return matched + n


# ---------------------------------------------------------------- 지도 이름 (카카오맵에 보이는 단지 이름)

NAME_CACHE = STATE / "mapname_cache.json"
_SKIP_WORDS = ("관리사무소", "상가", "어린이집", "경로당", "주차장", "부동산", "공인중개", "노인정", "독서실")


def _kakao_places(key, query, lat, lng, radius):
    import urllib.request
    url = "https://dapi.kakao.com/v2/local/search/keyword.json?" + urllib.parse.urlencode(
        {"query": query, "x": lng, "y": lat, "radius": radius, "sort": "distance", "size": 15})
    req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {key}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8")).get("documents", [])


def _pick_apartment(docs, max_dist):
    for d in docs:
        if "아파트" not in d.get("category_name", ""):
            continue
        if any(w in d.get("place_name", "") for w in _SKIP_WORDS):
            continue
        if int(d.get("distance") or 9999) <= max_dist:
            return _clean_name(d["place_name"])
    return None


# 영문 글자 → 한글 읽기 (신고 이름 '아이엔에스새터' ↔ 지도 이름 'INS새터아파트', 'SK' ↔ '에스케이')
_ABC = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "에이 비 씨 디 이 에프 지 에이치 아이 제이 케이 엘 엠 엔 오 피 큐 알 에스 티 유 브이 더블유 엑스 와이 지".split()))


def _name_core(s, hangul=False):
    t = re.sub(r"\(.*?\)", "", s)
    if not re.sub(r"\s", "", t):
        t = re.sub(r"[()]", "", s)  # 이름 전체가 괄호 안 '(아이엔에스새터)' → 괄호만 뺌
    t = re.sub(r"아파트|APT|apt|주상복합|단지|차|\s", "", t)
    return "".join(_ABC.get(ch, ch) for ch in t.upper()) if hangul else t


def _close(a, b, short_ok=True):
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return (short_ok or len(set(a)) >= 3) and len(set(a) & set(b)) / len(set(a)) >= 0.5


def name_matches(orig, mapname):
    """카카오맵 이름이 실거래 신고 이름과 같은 단지인지 (글자가 절반 이상 겹치거나 한쪽이 다른 쪽을 포함).
    영문은 한글 읽기로도 비교 (2026-12-16 사용자 지적: '(아이엔에스새터)' ↔ 지도 'INS새터아파트')"""
    return (_close(_name_core(orig), _name_core(mapname))
            or _close(_name_core(orig, True), _name_core(mapname, True), short_ok=False))


def _clean_name(name):
    """'○○아파트 105동' → '○○아파트', '○○아파트(371-1)' → '○○아파트'"""
    import re
    name = re.sub(r"\s*\d+동$", "", name.strip())
    name = re.sub(r"\s*\(\d+(-\d+)?\)$", "", name)
    return name.strip()


LOT_CACHE = STATE / "mapname_lot.json"  # "시군구|동|지번|이름" → 그 지번에 있는 카카오 지도 아파트 이름 ("" = 없음)


def _nospace(s):
    return re.sub(r"\s", "", s or "")


def lot_map_name(key, c):
    """카카오 지도에서 주소가 이 단지 지번과 똑같은 아파트 이름 (사용자 요구 2026-12-16: 지도 이름 그대로).
    가까운 아파트가 아니라 '같은 지번'만 인정 → 옆 단지 이름이 붙지 않음. 공사 중('예정')은 뺌"""
    lat, lng = c["pos"]
    want = _nospace(f"{c['dong']} {c.get('jibun', '')}")
    full = (c.get("info") or {}).get("fullName")
    for q in dict.fromkeys(x for x in (c["name"], full, "아파트") if x):
        hits = {}
        for d in _kakao_places(key, q, lat, lng, 400):
            pn = d.get("place_name", "")
            if "아파트" not in d.get("category_name", "") or "예정" in pn or any(w in pn for w in _SKIP_WORDS):
                continue
            if _nospace(d.get("address_name")).endswith(want):
                hits.setdefault(_clean_name(pn), int(d.get("distance") or 9999))
        if hits:
            return min(hits, key=hits.get)
    return ""


def map_name(key, c):
    """단지 위치 근처에서 분류가 '아파트'인 카카오맵 장소 이름 찾기 (예: 코오롱 → 당산코오롱아파트)"""
    lat, lng = c["pos"]
    name = _pick_apartment(_kakao_places(key, c["name"], lat, lng, 300), 150)
    if not name:
        name = _pick_apartment(_kakao_places(key, "아파트", lat, lng, 80), 60)
    return name


# ---------------------------------------------------------------- 이름 없는 단지 (실거래 신고에 단지 이름이 빈칸 → '(1-10)'처럼 지번만)
# 사용자 결정 2026-12-14: 이름 없는 단지는 지도에 있으면 안 됨 → 카카오 지도·건축물대장에서 그 자리 이름을 찾아 쓰고, 못 찾으면 지도에서 뺌
NONAME_FILE = STATE / "noname_names.json"  # "시군구|동|지번" → 찾은 이름 ("" = 못 찾음)
_GENERIC = {"아파트", "공동주택", "다세대주택", "연립주택", "빌라", "주택", "다가구주택", "도시형생활주택"}


def is_noname(name):
    return bool(re.fullmatch(r"\(?\s*(산\s*)?[\d\- ]+\)?", (name or "").strip()))


def _good_name(n, c):
    n = (n or "").strip()
    if len(n) < 2 or n in _GENERIC or re.fullmatch(r"[\d\-\s]+", n) or (c.get("jibun") and c["jibun"] in n):
        return None
    return n


def resolve_noname(key, c, reg):
    """그 지번에 있는 카카오 지도 아파트 이름 → 도로명 주소의 건물 이름 → 건축물대장 이름 순서로"""
    lat, lng = c["pos"]
    own = f"{c['dong'].split()[-1]} {c.get('jibun', '')}"
    for d in nr.kakao_places(key, "아파트", lat, lng, 40):
        if (d.get("address_name") or "").endswith(own) and any(w in d.get("category_name", "") for w in ("아파트", "주거시설")):
            n = _good_name(d.get("place_name"), c)
            if n:
                return n
    url = "https://dapi.kakao.com/v2/local/geo/coord2address.json?" + urllib.parse.urlencode({"x": lng, "y": lat})
    req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {key}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        for d in json.load(r).get("documents", []):
            ad = (d.get("address") or {}).get("address_name", "")
            if ad.endswith(own):
                n = _good_name((d.get("road_address") or {}).get("building_name"), c)
                if n:
                    return n
    return _good_name((reg or {}).get("fullName"), c) or ""


def step_noname(key):
    names = load(NONAME_FILE, {})
    bcache = load(bi.CACHE_FILE, {})
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}"
    todo = [c for c in all_complexes() if c.get("pos") and is_noname(c["name"]) and ck(c) not in names]
    if not todo:
        return
    for c in todo:
        try:
            names[ck(c)] = resolve_noname(key, c, bcache.get(ck(c)))
        except Exception as e:
            log(f"[이름 없는 단지] {ck(c)} 확인 못 함: {e}")
            continue
        log(f"[이름 없는 단지] {ck(c)} → {names[ck(c)] or '못 찾음 (지도에서 뺌)'}")
    save(NONAME_FILE, names)


def step_names():
    import urllib.parse  # noqa: F401  (map_name 에서 사용)
    deadline = time.time() + minutes("NAMES_MINUTES", 120)
    key = ct.read_first_line(ct.KAKAO_FILE)
    if not key:
        log("[지도 이름] 건너뜀 (KAKAO_KEY 없음)")
        return 0
    step_noname(key)
    cache = load(NAME_CACHE, {})
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}|{c['name']}"
    todo = [c for c in all_complexes() if c.get("pos") and ck(c) not in cache]
    log(f"[지도 이름] 찾을 단지 {len(todo)}개")
    n = 0
    for c in todo:
        if time.time() > deadline:
            log("[지도 이름] 시간 제한 - 내일 이어서")
            break
        try:
            cache[ck(c)] = map_name(key, c)
            n += 1
        except urllib.error.HTTPError as e:
            log(f"[지도 이름] 중단: HTTP {e.code} (하루 한도 등)")
            break
        except Exception:
            continue
        if n % 300 == 0:
            save(NAME_CACHE, cache)
            checkpoint(f"지도 이름 {n}개")
        time.sleep(0.03)
    save(NAME_CACHE, cache)
    log(f"[지도 이름] 이번에 {n}개 찾음")
    # 가까운 아파트 이름이 신고 이름과 달라 버려졌거나 못 찾은 단지 → 같은 지번의 지도 이름
    lot = load(LOT_CACHE, {})
    todo = [c for c in all_complexes() if c.get("pos") and ck(c) in cache and ck(c) not in lot
            and not (cache[ck(c)] and name_matches(c["name"], cache[ck(c)]))]
    m = 0
    for c in todo:
        if time.time() > deadline:
            break
        try:
            lot[ck(c)] = lot_map_name(key, c)
            m += 1
        except urllib.error.HTTPError as e:
            log(f"[지도 이름] 지번 일치 중단: HTTP {e.code}")
            break
        except Exception:
            continue
        if m % 300 == 0:
            save(LOT_CACHE, lot)
        time.sleep(0.03)
    save(LOT_CACHE, lot)
    log(f"[지도 이름] 같은 지번 이름: 이번에 {m}개 확인, {sum(1 for c in todo[:m] if lot.get(ck(c)))}개 찾음 (남은 {len(todo) - m}개)")
    return n


# ---------------------------------------------------------------- 4) 반영·목록

EXTRA_KEYS = ("addr", "road", "useAprDay", "floors", "ugFloors", "platArea", "archArea", "totArea", "dongs")
# 주소(addr, road)는 상세를 열 때 받는 buildings/ 로 옮김 (첫 로딩을 가볍게)
INFO_KEYS = ("fullName", "hhld", "useApr", "bcRat", "vlRat", "parking", "dongCnt", "kind")


# 카테고리(가격대·실거래 기준연도)용: 평형마다 연도별 "평균 거래가격" (이상거래 뺌) — 사용자 결정 2026-12-14
# - 앱 상세 화면과 같이 전용면적 차이 1㎡ 이하는 한 평형으로 보고(AREA_GAP), 그 평형의 그 해 거래로 판단
# - 이상거래: 그 평형의 그 해·앞 해 거래가격 중간값보다 25% 넘게 싸거나 33% 넘게 비싼 거래는 평균에서 뺌
#   (그 해 거래가 모두 이상거래면 그 해는 없는 것으로 → 앱은 그 앞 해 평균을 씀)
#   (예: 천호동 삼익 24평 2026년 8~9억대 거래 속 5.4억 한 건). 월세는 보증금이 제각각이라 빼지 않음
# - 2020년 이전(20)은 그 안에서 가장 최근 해(예: 2019년) 거래만
# 형식: "연도:평균가격:평균월세:거래수,..." (예전 앱은 앞의 두세 값만 읽음)
AREA_GAP = 1.0
OUTLIER_LO, OUTLIER_HI = 0.75, 1.33


def _yy(date_s):
    y = int(str(date_s)[:4])
    return 20 if y <= 2020 else y - 2000


def _cluster(dg):
    """같은 거래 종류에서 전용면적 차이 1㎡ 이하 묶기 (앱 ComplexDetail.mergeAreas 와 같은 규칙)"""
    out = []
    for t in dict.fromkeys(g["t"] for g in dg):
        cl = []
        for g in sorted((g for g in dg if g["t"] == t), key=lambda g: g["a"]):
            if cl and g["a"] - cl[-1][0]["a"] <= AREA_GAP:
                cl[-1].append(g)
            else:
                cl.append([g])
        out.extend(cl)
    return out


def year_prices_cluster(gs):
    """한 평형(면적 묶음) → {id(g): "연도:평균:평균월세:거래수,..."}"""
    rows_by_yy = {}
    for g in gs:
        for r in g["r"]:
            rows_by_yy.setdefault(_yy(r[0]), []).append((g, r))
    # 2020년 이전은 그 안에서 가장 최근 해만
    if 20 in rows_by_yy:
        last = max(int(str(r[0])[:4]) for _, r in rows_by_yy[20])
        rows_by_yy[20] = [(g, r) for g, r in rows_by_yy[20] if int(str(r[0])[:4]) == last]
    per = {id(g): [] for g in gs}
    for yy, lst in rows_by_yy.items():
        # 이상거래 기준(중간값)은 그 해 + 바로 앞 해 거래로: 그 해 거래가 한두 건뿐이어도 시세에서 크게 벗어난 거래를 걸러냄
        # (예: 고덕리엔파크1단지 24평 2025년 9~10억, 2026년 6억 한 건 → 이상거래)
        prices = sorted(r[2] for _, r in lst + rows_by_yy.get(yy - 1, []))
        med = prices[len(prices) // 2] if len(prices) % 2 else (prices[len(prices) // 2 - 1] + prices[len(prices) // 2]) / 2
        acc = {}
        for g, r in lst:
            if gs[0]["t"] != "월세" and not (med * OUTLIER_LO <= r[2] <= med * OUTLIER_HI):
                continue  # 이상거래
            a = acc.setdefault(id(g), [0, 0, 0])
            a[0] += r[2]
            a[1] += r[3] or 0
            a[2] += 1
        for k, (ps, rs, n) in acc.items():
            per[k].append((yy, round(ps / n), round(rs / n), n))
    # 이 면적의 거래가 모두 이상거래로 빠지면 빈 칸이 되어 앱이 멈췄음 (예: 공릉1단지 전세 24.79㎡)
    # → 그 면적의 가장 최근 해 거래를 거르지 않고 평균
    for g in gs:
        if not per[id(g)] and g["r"]:
            yy = max(_yy(r[0]) for r in g["r"])
            rs_ = [r for r in g["r"] if _yy(r[0]) == yy]
            per[id(g)].append((yy, round(sum(r[2] for r in rs_) / len(rs_)), round(sum(r[3] or 0 for r in rs_) / len(rs_)), len(rs_)))
    return {k: ",".join(f"{yy}:{p}:{rt}:{n}" for yy, p, rt, n in sorted(v)) for k, v in per.items()}


def add_year_prices(items, details):
    """지도용 요약(regions)의 평형마다 6번째 값으로 연도별 평균 가격을 붙임. 바뀌었으면 True"""
    groups = (details or {}).get("groups") or []
    changed = False
    for s in items:
        i = s.get("id")
        if not isinstance(i, int) or i >= len(groups):
            continue
        dg = [g for g in groups[i] if g.get("r")]
        if len(dg) != len(s.get("g") or []):
            continue  # 순서가 맞지 않으면 건드리지 않음
        yps = {}
        for cl in _cluster(dg):
            yps.update(year_prices_cluster(cl))
        for e, g in zip(s["g"], dg):
            if e[0] != g["t"] or e[1] != g["a"]:
                continue
            base = e[:5]
            while len(base) < 5:
                base.append(0)
            new = base + [yps[id(g)]]
            if e != new:
                e[:] = new
                changed = True
    return changed


_EXCLUDE_NAME = re.compile(r"실버|시니어|고령자|노인|요양|senior|빌라|\(임대|임대아파트|공공임대|국민임대|영구임대", re.I)
_RENTAL_NAME = re.compile(r"임대(?!부)|행복주택")


def app_hides(s):
    """앱이 보여주지 않는 단지: 실버·노인주택, 빌라, 임대 전용(매매 기록 없음), 다세대·연립주택"""
    name = s.get("name") or ""
    if _EXCLUDE_NAME.search(name):
        return True
    if _RENTAL_NAME.search(name) and not any(g[0] == "매매" for g in s.get("g") or []):
        return True
    return (s.get("info") or {}).get("kind") in ("다세대주택", "연립주택")


def too_minor(s):
    """앱을 가볍게 하려고 지도에서 빼는 단지 (사용자 결정 2026-12-06)
    - 매매 기록이 없는 곳 (전월세만)
    - 30세대 미만 작은 건물이면서 최근 매매가격이 모두 4억원 이하"""
    sales = [g for g in s.get("g") or [] if g[0] == "매매"]
    if not sales:
        return True
    hh = (s.get("info") or {}).get("hhld") or 0
    return 0 < hh < 30 and max(g[3] for g in sales) <= 40000


def link_renamed(items):
    """신고 이름이 바뀌어 옛 이름으로 따로 떠 있는 단지 → 지금 이름 단지에 합치라고 표시 (사용자 결정 2026-12-14)
    - 옛 단지: 2021년 이후 거래 없음
    - 지금 단지: 2021년 이후 거래 있음 + (같은 동·지번, 또는 80m 안에 카카오 지도 이름이 같음) + 건축년도 차이 2년 이내
      → 옛 단지에 "to": 지금 단지 id (앱 dataLoader.mergeRenamed 가 거래를 합치고 지금 단지 이름·지도 이름으로 보여줌)
    - 같은 지번인데 건축년도가 2년 넘게 다르면 옛 건물을 헐고 새로 지은 것 → 옛 단지는 지도에서 뺌
    돌려줌: (합친 수, 뺀 단지 목록)"""
    def last(s):
        return max(e[2] for e in s["g"])[:4]

    def dist(a, b):
        return ((a[0] - b[0]) * 111000) ** 2 + ((a[1] - b[1]) * 88000) ** 2

    cur = [s for s in items if last(s) > "2020"]
    linked, rebuilt = 0, []
    for s in items:
        s.pop("to", None)
    for s in items:
        if last(s) > "2020":
            continue
        same = [t for t in cur if t["dong"] == s["dong"] and t.get("jibun") and t.get("jibun") == s.get("jibun")]
        near = [t for t in cur if s.get("pos") and t.get("pos") and s.get("mapName") and t.get("mapName") == s["mapName"]
                and dist(s["pos"], t["pos"]) < 80 ** 2]
        by = s.get("buildYear")
        ok = lambda t: by and t.get("buildYear") and abs(int(t["buildYear"]) - int(by)) <= 2
        tgt = next((t for t in same + near if ok(t)), None)
        if tgt:
            s["to"] = tgt["id"]
            linked += 1
        elif same and by and all(t.get("buildYear") and int(t["buildYear"]) > int(by) + 2 for t in same):
            rebuilt.append(s)
    return linked, rebuilt


MOVERS_PREV = 3      # 비교 기준: 그 평형의 그 전 거래 3건 평균 (1년 안)
MOVERS_MAX = 0.5     # 50% 넘게 차이 나면 특수 거래(가족 간 등)로 보고 뺌


def movers_week(today=None):
    """주간 등락 기간: 지난주 월요일 ~ 일요일 (매주 월요일에 바뀜, 사용자 요청 2026-12-15 '매주 업데이트')"""
    today = today or date.today()
    end = today - timedelta(days=today.weekday() + 1)  # 지난 일요일
    return end - timedelta(days=6), end


def weekly_movers(items, details, new_trades, start=None, end=None):
    """주간 상승·하락 단지 (사용자 요청 2026-12-15): 매매만, 평형(전용 1㎡ 이내 묶음)마다
    지난주(월~일) 새로 신고된 거래 평균 ↔ 그 전 거래 최근 3건 평균(1년 안) → 변동률.
    (계약일 기준으로 하면 신고가 계약 뒤 최대 30일이라 이번 주 계약은 거의 안 보여서 '신고된 날' 기준)
    직거래는 뺌(가족 간 거래 등 시세와 먼 경우가 많음).
    결과: [시군구, id, 면적, 새 거래 평균, 이전 평균, 변동률%, 새 거래 수, 새 거래 중 가장 최근 계약일]"""
    if start is None:
        start, end = movers_week()
    since, until = start.isoformat(), end.isoformat()
    year_ago = (end - timedelta(days=365)).isoformat()
    groups = (details or {}).get("groups") or []
    fresh = defaultdict(list)  # (동, 지번, 이름) → [(면적, 계약일, 층, 가격)]
    later = defaultdict(list)  # 기간 뒤에 신고된 거래 → '그 전 거래'에서도 뺌
    for r in new_trades or []:
        if since <= r[0] <= until and not r[8]:
            fresh[(r[1], r[2], r[3])].append((r[4], r[5], r[6], r[7]))
        elif r[0] > until:
            later[(r[1], r[2], r[3])].append((r[4], r[5], r[6], r[7]))
    out = []
    for s in items:
        i = s.get("id")
        if s.get("to") or not isinstance(i, int) or i >= len(groups):
            continue
        mine = fresh.get((s["dong"], s.get("jibun", ""), s["name"]))
        if not mine:
            continue
        dg = [g for g in groups[i] if g.get("r") and g["t"] == "매매"]
        for cl in _cluster(dg):
            areas = {g["a"] for g in cl}
            now = [x for x in mine if x[0] in areas]
            if not now:
                continue
            taken = Counter((x[1], x[2], x[3]) for x in now + [x for x in later.get((s["dong"], s.get("jibun", ""), s["name"]), []) if x[0] in areas])
            prev = []
            for r in sorted((r for g in cl for r in g["r"]), key=lambda r: r[0], reverse=True):
                k = (r[0], r[1], r[2])
                if taken[k] > 0:
                    taken[k] -= 1
                    continue
                if r[0] < year_ago:
                    break
                if len(r) > 4 and r[4] and len(r[4]) > 2 and str(r[4][2])[2:3] == "직":
                    continue
                prev.append(r)
                if len(prev) >= MOVERS_PREV:
                    break
            if not prev:
                continue
            p_now = sum(x[3] for x in now) / len(now)
            p_prev = sum(r[2] for r in prev) / len(prev)
            pct = (p_now - p_prev) / p_prev
            if abs(pct) > MOVERS_MAX or abs(pct) < 0.001:
                continue
            main = max(cl, key=lambda g: len(g["r"]))
            out.append([s["sggCode"], i, main["a"], round(p_now), round(p_prev), round(pct * 100, 1),
                        len(now), max(x[1] for x in now)])
    return out


def step_enrich_and_index():
    bcache = load(bi.CACHE_FILE, {})
    ocache = load(op.CACHE, {})
    ncache = load(NAME_CACHE, {})
    lot = load(LOT_CACHE, {})
    kextra = kapt_extra_map(load(KAPT_CACHE, {}))
    progress = load(PROGRESS, {})
    sgg_map = {s["code"]: s for s in ct.load_sigungu()}
    years = (date.today().year, date.today().year - 1)
    index = []
    movers = []
    new_trades = load(NEW_TRADES_FILE, {})
    # 주간 등락은 매주 한 번(월요일): 가진 목록이 지난주 일요일까지를 담고 있으면 그대로 둠
    mv_start, mv_end = movers_week()
    remake_movers = (load(ROOT / "movers.json", {}).get("to") or "") < mv_end.isoformat()
    hidden = load(STATE / "hidden_complexes.json", {})
    noname = load(NONAME_FILE, {})
    for f in sorted((ROOT / "regions").glob("*.json")):
        code = f.stem
        if code in bs.EXCLUDE_SGG:
            continue
        items = json.loads(f.read_text(encoding="utf-8"))
        # 철거된 단지(재건축·재개발)는 지도에서 뺌: state/hidden_complexes.json (지운 이유 함께 기록)
        n0 = len(items)
        items = [s for s in items if f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}" not in hidden]
        # 앱이 어차피 숨기는 곳은 아예 빼서 앱이 받는 양을 줄임 (앱 dataLoader.js 의 EXCLUDE_NAME·rentalOnly·NOT_APT 와 같은 기준)
        items = [s for s in items if not app_hides(s) and not too_minor(s)]
        # 이름 없는 단지('(1-10)')는 찾은 이름이 있을 때만 남김 (못 찾았거나 아직 확인 전이면 뺌)
        items = [s for s in items if not is_noname(s["name"])
                 or noname.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}")]
        changed = len(items) != n0
        changed = add_year_prices(items, load(ROOT / "details" / f"{code}.json", {})) or changed
        # 이름이 바뀐 옛 단지는 지금 이름 단지에 합치고, 같은 자리에 새로 지은 단지가 있으면 옛 단지는 뺌
        before = [(s.get("id"), s.get("to")) for s in items]
        n_link, rebuilt = link_renamed(items)
        if rebuilt:
            gone = {id(s) for s in rebuilt}
            items = [s for s in items if id(s) not in gone]
            changed = True
        changed = changed or before != [(s.get("id"), s.get("to")) for s in items]
        if n_link or rebuilt:
            log(f"[목록] {code}: 이름 바뀐 단지 {n_link}곳 합침 표시, 새로 지어진 자리의 옛 단지 {len(rebuilt)}곳 뺌")
        extra = {}  # buildings/{코드}.json: 단지 상세를 열 때만 받는 건축물대장 추가 정보
        for s in items:
            info = bcache.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}")
            ex = {k: info[k] for k in EXTRA_KEYS if info and info.get(k)}
            if ex:
                extra[f"{s['dong']}|{s.get('jibun', '')}"] = ex
            # 앱이 처음에 받는 요약 파일에는 화면에 쓰는 항목만 (나머지는 state/building_cache.json 에 기록으로 보관)
            info = {k: v for k, v in info.items() if k in INFO_KEYS and v is not None} if info else info
            # K-apt: 건축물대장에 주차대수가 없으면 채움 + 복도 유형, 난방 방식
            # 공용관리비: ㎡당 금액(가장 최근 달 단지 전체 합계 ÷ 단지 전체 전용면적 합)과 기준 달 → 앱이 평형 면적을 곱해 표시
            ke = kextra.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}") or {}
            if ke:
                info = dict(info or {})  # 건축물대장에 기록이 없는 단지도 K-apt 자료로 채움
                if not info.get("parking") and ke.get("parking"):
                    info["parking"] = ke["parking"]
                if not info.get("hhld") and ke.get("hh"):
                    info["hhld"] = ke["hh"]  # 건축물대장에 세대수가 없으면 K-apt 세대수
                for fld in ("hall", "heat", "feeM2", "feeYm"):
                    if ke.get(fld):
                        info[fld] = ke[fld]
            if info and s.get("info") != info:
                s["info"] = info
                changed = True
            # 시도·시군구 이름은 앱이 지역 목록(index.json)에서 채움 → 단지마다 넣지 않음
            if "sido" in s or "sgg" in s:
                s.pop("sido", None)
                s.pop("sgg", None)
                changed = True
            mname = ncache.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}|{s['name']}")
            if mname and not name_matches(s["name"], mname):
                mname = None  # 옆 단지 이름이 잘못 잡힌 경우 → 원래 이름 사용
            if not mname:
                mname = lot.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}|{s['name']}") or None  # 같은 지번의 지도 이름
            if is_noname(s["name"]):
                mname = noname.get(f"{s['sggCode']}|{s['dong']}|{s.get('jibun', '')}") or None
            if s.get("mapName") != mname:
                if mname:
                    s["mapName"] = mname  # 카카오맵에 보이는 이름 (앱은 이 이름을 우선 표시)
                else:
                    s.pop("mapName", None)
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
        if remake_movers:
            movers += weekly_movers(items, load(ROOT / "details" / f"{code}.json", {}), new_trades.get(code), mv_start, mv_end)
        bf = ROOT / "buildings" / f"{code}.json"
        if extra and load(bf, None) != extra:
            bf.parent.mkdir(exist_ok=True)
            save(bf, extra)
        pos = [s["pos"] for s in items if s.get("pos")]
        bbox = ([min(p[0] for p in pos), min(p[1] for p in pos), max(p[0] for p in pos), max(p[1] for p in pos)]
                if pos else None)
        s0 = sgg_map.get(code, {"sido": "", "name": code})
        p = progress.get(code, {})
        import hashlib
        # v: 지역 파일 지문 → 앱은 지문이 바뀐 지역만 새로 받음 (매시간 전체를 다시 받지 않게)
        index.append({"code": code, "v": hashlib.md5(f.read_bytes()).hexdigest()[:10],
                      "sido": s0["sido"], "name": s0["name"], "count": len(items),
                      "bbox": bbox, "rent": bool(p.get("rent")), "years": max(p.get("months", 36), 36) // 12})
    # 갱신 표시는 '날짜 시각'(한국시간): 앱은 이 값이 바뀌면 지역 파일을 새로 받음 (같은 날 여러 번 갱신돼도 반영)
    from datetime import datetime, timezone
    stamp = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    # 주간 상승·하락 목록 (앱 '주간 등락' 버튼): 변동률 큰 순서는 앱이 정렬
    if remake_movers:
        save(ROOT / "movers.json", {"updated": stamp, "from": mv_start.isoformat(), "to": mv_end.isoformat(), "items": movers})
        log(f"[주간 등락] {mv_start}~{mv_end} 신고 거래 기준, 평형 {len(movers)}개")
    save(ROOT / "index.json", {"updated": stamp, "period": "2006년부터 (서울 → 경기 → 전국 순으로 채우는 중)", "regions": index})
    done = sum(1 for p in progress.values() if p.get("rent"))
    ten = sum(1 for c, p in progress.items() if p.get("months", 0) >= 120)
    log(f"[목록] 10년치 완료 시군구 {ten}곳")
    log(f"[목록] 지역 {len(index)}곳, 단지 {sum(r['count'] for r in index):,}개, 매매+전월세 완료 {done}곳")


# ---------------------------------------------------------------- 5) 철거 단지 확인 (매달 한 번)
# 사용자 결정 2026-12-14: 지금 지도(카카오)에 없으면 지도에서 뺌 (지도가 가장 정확)
# 대상: 최근 2년(올해·작년) 거래가 없는 단지
# 뺌: 카카오 지도 300m 안에 그 이름(아파트·주거시설·도시형생활주택)이 없음 + 건축물대장이 없거나 다른 건물(지번·준공년도 다름)
# 안전장치: 카카오 검색이 되는지 먼저 시험(래미안퍼스티지), 카카오 오류가 난 단지는 건너뜀, 한 번에 200곳 넘게 빠지면 반영 안 함
EXIST_FILE = STATE / "exist_check.txt"
EXIST_MAX = 200


def _reg_ok(c, info):
    if not info:
        return False
    m = re.search(r"(\S+)\s+(산\s*)?(\d+(?:-\d+)?)번지", info.get("addr") or "")
    own = bool(m) and m.group(3) == c.get("jibun") and m.group(1) == c["dong"].split()[-1]
    ua = (info.get("useApr") or "")[:4]
    return own and bool(c.get("buildYear")) and ua.isdigit() and abs(int(ua) - int(c["buildYear"])) <= 2


def _on_map(key, c):
    """카카오 지도 300m 안에 이 단지 이름이 있으면 True, 없으면 False, 확인 못 하면 None"""
    q = re.sub(r"\([^)]*\)", "", c["name"]).strip() or c["name"]
    base = re.sub(r"\d+단지", "", nr.norm(c["name"]))
    if len(base) < 2:
        return None  # '(204-11)'처럼 이름이 없으면 이름으로 확인 못 함
    names = [c["name"]] + ([c["mapName"]] if c.get("mapName") else [])  # 지도 이름(예: 비룡4차벨로스텔라아파트)으로도
    queries = [f"{q} 아파트", q] + ([re.sub(r"\([^)]*\)", "", c["mapName"]).strip()] if c.get("mapName") else [])
    for query in queries:
        try:
            docs = nr.kakao_places(key, query, c["pos"][0], c["pos"][1], 300)
        except Exception:
            return None
        for d in docs:
            pn = d.get("place_name", "")
            if not any(w in d.get("category_name", "") for w in ("아파트", "주거시설", "도시형생활주택")):
                continue
            if any(w in pn for w in nr._SKIP):
                continue
            if any(nr.same_name(pn, n) for n in names) and int(d.get("distance") or 9999) <= 300:
                return True
        time.sleep(0.05)
    return False


def step_exist():
    last = EXIST_FILE.read_text().strip() if EXIST_FILE.exists() else ""
    if last > (date.today() - timedelta(days=28)).isoformat() and not os.environ.get("EXIST_FORCE"):
        log(f"[철거 확인] 지난 확인 {last} - 매달 한 번만")
        return
    key = ct.read_first_line(ct.KAKAO_FILE)
    if not key:
        log("[철거 확인] 건너뜀 (KAKAO_KEY 없음)")
        return
    # 카카오 이름 검색이 되는지 먼저 시험 (안 되면 모두 '지도에 없음'이 되므로)
    test = {"name": "래미안퍼스티지", "pos": [37.502602, 127.000668], "dong": "반포동"}
    if _on_map(key, test) is not True:
        log("[철거 확인] 카카오 이름 검색 시험 실패 - 이번엔 건너뜀")
        return
    hidden = load(STATE / "hidden_complexes.json", {})
    bcache = load(bi.CACHE_FILE, {})
    cutoff = str(date.today().year - 1)  # 작년 1월 이후 거래가 없으면 확인 대상
    ck = lambda c: f"{c['sggCode']}|{c['dong']}|{c.get('jibun', '')}"
    todo = [c for c in all_complexes() if c.get("pos") and ck(c) not in hidden
            and max(e[2] for e in c["g"])[:4] < cutoff
            and (c.get("buildYear") or 0) < date.today().year - 5]  # 새 건물은 지도에 늦게 올라올 수 있어 빼지 않음
    log(f"[철거 확인] 최근 거래 없는 단지 {len(todo)}곳 확인")
    gone, unknown = [], 0
    for c in todo:
        if _reg_ok(c, bcache.get(ck(c))):
            continue  # 건축물대장이 그 자리 그 건물 그대로 → 남아 있음
        r = _on_map(key, c)
        if r is None:
            unknown += 1
        elif r is False:
            gone.append(c)
    log(f"[철거 확인] 지도에 없음 {len(gone)}곳, 확인 못 함 {unknown}곳")
    if len(gone) > EXIST_MAX:
        log(f"[철거 확인] {EXIST_MAX}곳 넘게 빠지게 돼서 반영 안 함 - 사람이 확인 필요 (오류!)")
        return
    today = date.today().isoformat()
    for c in gone:
        last_y = max(e[2] for e in c["g"])[:4]
        hidden[ck(c)] = {"name": c["name"], "last": last_y,
                         "why": f"철거({today} 매달 확인): {cutoff}년 이후 거래 없음, 카카오 지도 300m 안에 그 이름 없음, 건축물대장 없음/다른 건물"}
        log(f"[철거 확인] 뺌: {c['name']} ({ck(c)}, 마지막 거래 {last_y})")
    if gone:  # 사람이 읽기 쉽게 줄 나눠 저장 (예전 형식 그대로)
        (STATE / "hidden_complexes.json").write_text(json.dumps(hidden, ensure_ascii=False, indent=1), encoding="utf-8")
    EXIST_FILE.write_text(today)


def step_diag():
    """GitHub 서버에서 각 API 에 접속되는지 한 번씩 시험 (키는 출력하지 않음)"""
    import urllib.request
    tests = {
        "공공데이터(매매)": ct.APIS["매매"] + "?serviceKey=x&LAWD_CD=11680&DEAL_YMD=202611&numOfRows=1",
        "브이월드": "https://api.vworld.kr/ned/data/getApartHousingPriceAttr?key=x&pnu=1168010600103160000&stdrYear=2026&format=json&numOfRows=1",
        "카카오": "https://dapi.kakao.com/v2/local/search/address.json?query=x",
    }
    for name, url in tests.items():
        t0 = time.time()
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                log(f"[진단] {name}: HTTP {r.status} ({time.time() - t0:.1f}초)")
        except urllib.error.HTTPError as e:
            log(f"[진단] {name}: HTTP {e.code} 응답 (접속은 됨, {time.time() - t0:.1f}초)")
        except Exception as e:
            log(f"[진단] {name}: 접속 실패 {type(e).__name__}: {str(e)[:120]} ({time.time() - t0:.1f}초)")


if __name__ == "__main__":
    only = sys.argv[1:] or ["collect", "building", "official", "index"]
    if "diag" in only:
        step_diag()
    if "collect" in only:
        step_collect()
        step_refresh()
    if "building" in only:
        step_building()
    if "official" in only:
        step_official()
    if "names" in only:
        step_names()
    if "kapt" in only:
        step_kapt()
    if "exist" in only:
        step_exist()
    if "index" in only:
        step_enrich_and_index()
    checkpoint("작업 끝", force=True)
