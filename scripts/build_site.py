"""
전국 원본(national/raw)을 GitHub Pages 용 지역별 파일로 만들고 올립니다.

사용법:
    python build_site.py            # 파일 만들기 + GitHub 에 올리기
    python build_site.py --no-push  # 파일만 만들기

결과 (../apt-data 저장소):
    index.json              지역 목록 (코드, 이름, 단지 수, 지도 범위)
    regions/{코드}.json      지도·필터용 요약 (단지 위치, 면적·유형별 최근 가격)
    details/{코드}.json      단지 상세 (3년치 거래, 그래프용 월평균) - 단지를 누를 때 받음

- 수집이 끝난(.done) 시군구만 포함합니다. 전월세가 아직이면 매매만 들어갑니다.
- 지도 좌표는 카카오(kakao_key.txt)로 찾고 geocode_cache.json 에 저장해 재사용합니다.
- 건축물대장 정보는 building_cache.json 에 있는 것만 넣습니다 (building_info.py 로 채움).
"""
import json
import re
import subprocess
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import collect_trades as ct  # noqa: E402

RAW = HERE / "national" / "raw"

# 실버타운(노인복지주택·고령자 주택)은 제외 - 이름에 확실한 표현이 있는 단지만
# ('노블', '헤리티지', '웰빙타운' 같은 일반 아파트 브랜드는 제외하지 않음)
EXCLUDE_NAME = re.compile(r"실버|시니어|고령자|노인|요양|senior|빌라", re.IGNORECASE)
# 제외할 시군구: 울릉군
EXCLUDE_SGG = {"47940"}
SITE = HERE.parent / "apt-data"
BCACHE = HERE / "building_cache.json"


def read_jsonl(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def build_region(sgg, kakao_key, naver_keys, bcache, ocache):
    trades = []
    for kind in ("매매", "전월세"):
        if (RAW / f"{sgg['code']}_{kind}.done").exists():
            trades.extend(read_jsonl(RAW / f"{sgg['code']}_{kind}.jsonl"))
    if not trades:
        return None

    # 단지별·유형별·면적별 묶기 (collect_trades 와 같은 규칙)
    groups, info = defaultdict(list), {}
    for t in trades:
        if t.get("canceled") or EXCLUDE_NAME.search(t.get("name", "")):
            continue
        ck = (t["dong"], t["jibun"], t["name"])
        info.setdefault(ck, t)
        groups[(ck, t["type"], t["area"])].append(t)

    complexes = {}
    for ck, t in info.items():
        complexes[ck] = {
            "sido": sgg["sido"], "sgg": sgg["name"], "sggCode": sgg["code"], "dong": t["dong"],
            "jibun": t["jibun"], "name": t["name"], "buildYear": t["buildYear"],
            "geoKey": "|".join([sgg["code"], *ck]), "groups": [],
        }
    for (ck, ttype, area), items in groups.items():
        items.sort(key=lambda x: x["date"], reverse=True)
        monthly = defaultdict(list)
        for x in items:
            monthly[x["date"][:7]].append(x["price"])
        complexes[ck]["groups"].append({
            "t": ttype, "a": area,
            "m": [[ct.ym_index(ym), round(sum(v) / len(v)), len(v)] for ym, v in sorted(monthly.items())],
            "r": [[x["date"], x["floor"], x["price"], x["rent"]] + ([x["extra"]] if x.get("extra") else [])
                  for x in items[:ct.RECENT_PER_GROUP[ttype]]],
        })

    clist = sorted(complexes.values(), key=lambda c: (c["dong"], c["name"]))
    if kakao_key or naver_keys:
        ct.geocode_complexes(clist, kakao_key, naver_keys)
    else:
        for c in clist:
            c["pos"] = None

    payload = {"complexes": clist}
    ct.compact_details(payload)  # 상세 항목 줄이기 + 중개사 지역표(agents)

    summary, details = [], []
    for i, c in enumerate(clist):
        binfo = bcache.get(f"{c['sggCode']}|{c['dong']}|{c['jibun']}")
        s = {k: c[k] for k in ("sido", "sgg", "sggCode", "dong", "jibun", "name", "buildYear", "pos")}
        s["id"] = i
        if binfo:
            s["info"] = binfo
        # 공동주택 공시가격 (official_price.py 결과): 올해 → 작년 순으로
        for y in (date.today().year, date.today().year - 1):
            o = ocache.get(f"{c['sggCode']}|{c['dong']}|{c['jibun']}|{y}")
            if o:
                s["o"] = o
                break
        # 지도·필터용: 유형·면적별 가장 최근 거래 1건만
        s["g"] = [[g["t"], g["a"], g["r"][0][0], g["r"][0][2], g["r"][0][3]] for g in c["groups"] if g["r"]]
        summary.append(s)
        details.append(c["groups"])

    pos = [c["pos"] for c in clist if c.get("pos")]
    bbox = ([min(p[0] for p in pos), min(p[1] for p in pos), max(p[0] for p in pos), max(p[1] for p in pos)]
            if pos else None)
    return summary, {"agents": payload["agents"], "groups": details}, bbox


def main():
    push = "--no-push" not in sys.argv
    (SITE / "regions").mkdir(parents=True, exist_ok=True)
    (SITE / "details").mkdir(parents=True, exist_ok=True)
    kakao_key = ct.read_first_line(ct.KAKAO_FILE)
    naver_keys = ct.read_naver_keys()
    bcache = json.loads(BCACHE.read_text(encoding="utf-8")) if BCACHE.exists() else {}
    ocache_file = HERE / "official_cache.json"
    ocache = json.loads(ocache_file.read_text(encoding="utf-8")) if ocache_file.exists() else {}
    today = date.today().isoformat()

    index = []
    for sgg in ct.load_sigungu():
        if sgg["code"] in EXCLUDE_SGG or not (RAW / f"{sgg['code']}_매매.done").exists():
            continue
        built = build_region(sgg, kakao_key, naver_keys, bcache, ocache)
        if not built:
            continue
        summary, details, bbox = built
        (SITE / "regions" / f"{sgg['code']}.json").write_text(
            json.dumps(summary, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        (SITE / "details" / f"{sgg['code']}.json").write_text(
            json.dumps(details, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        rent = (RAW / f"{sgg['code']}_전월세.done").exists()
        index.append({"code": sgg["code"], "sido": sgg["sido"], "name": sgg["name"],
                      "count": len(summary), "bbox": bbox, "rent": rent})
        print(f"{sgg['sido']} {sgg['name']}: 단지 {len(summary)}개{'' if rent else ' (전월세 수집 전)'}")

    (SITE / "index.json").write_text(json.dumps(
        {"updated": today, "period": "최근 3년", "regions": index}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    total = sum(r["count"] for r in index)
    print(f"\n지역 {len(index)}곳, 단지 {total:,}개 -> {SITE}")

    if push:
        def git(*a):
            return subprocess.run(["git", *a], cwd=SITE, capture_output=True, text=True, encoding="utf-8")
        git("add", "-A")
        r = git("commit", "-q", "-m", f"데이터 갱신 {today} (지역 {len(index)}곳, 단지 {total:,}개)")
        if "nothing to commit" in (r.stdout + r.stderr):
            print("바뀐 내용이 없어 올리지 않았습니다.")
            return
        r = git("push", "-q")
        print("GitHub 에 올림 완료" if r.returncode == 0 else f"[오류] 올리기 실패: {r.stderr[:300]}")


if __name__ == "__main__":
    main()
