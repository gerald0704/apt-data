"""
앱이 받는 자료에 오류가 없는지 검사합니다 (매시간 자동 작업에서 실행).

  python scripts/health_check.py --fix    올리기 전 검사: 저장소 안 파일을 검사하고, 고칠 수 있는 건 고침
                                          (지역 목록에 있는데 파일이 없는 지역 → 목록에서 뺌)
  python scripts/health_check.py --live   실제 앱 주소(GitHub Pages)에서 앱이 받는 파일을 모두 받아 봄

오류가 남아 있으면 끝 코드 1 → GitHub 자동 작업이 '실패'로 표시되고 GitHub가 메일로 알려 줌.
"""
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = "https://gerald0704.github.io/apt-data/"
NEED_KEYS = ("name", "sggCode", "dong")          # 지도·필터에 꼭 필요한 항목
OTHER_JSON = ["app-version.json", "regulation.json", "glossary.json"]

problems = []


def bad(msg):
    problems.append(msg)
    print("  오류:", msg, flush=True)


def check_regions(index, read):
    """index 의 지역마다 regions/{코드}.json 을 읽어 모양을 확인. read(path) → 글 또는 None(없음)"""
    missing = []

    def one(r):
        path = f"regions/{r['code']}.json"
        try:
            text = read(path)
        except Exception as e:  # noqa: BLE001
            return r, f"{path}: 받기 실패 ({e})"
        if text is None:
            return r, "없음"
        try:
            items = json.loads(text)
        except ValueError as e:
            return r, f"{path}: JSON 깨짐 ({e})"
        if not isinstance(items, list):
            return r, f"{path}: 목록이 아님"
        for s in items[:50]:
            if not all(s.get(k) for k in NEED_KEYS):
                return r, f"{path}: 필수 항목({', '.join(NEED_KEYS)}) 빠진 단지 있음"
        return r, None

    with ThreadPoolExecutor(8) as ex:
        for r, err in ex.map(one, index["regions"]):
            if err == "없음":
                missing.append(r)
            elif err:
                bad(err)
    return missing


def load_index(text):
    try:
        index = json.loads(text)
    except ValueError as e:
        bad(f"index.json: JSON 깨짐 ({e})")
        return None
    if not isinstance(index.get("regions"), list) or not index["regions"]:
        bad("index.json: 지역 목록이 비어 있음")
        return None
    return index


def local(fix):
    print("[검사] 저장소 파일", flush=True)
    p = ROOT / "index.json"
    index = load_index(p.read_text(encoding="utf-8"))
    if index:
        def read(path):
            f = ROOT / path
            return f.read_text(encoding="utf-8") if f.exists() else None
        missing = check_regions(index, read)
        if missing and fix:
            codes = {r["code"] for r in missing}
            index["regions"] = [r for r in index["regions"] if r["code"] not in codes]
            p.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            print(f"  고침: 파일이 없는 지역 {sorted(codes)} 을 지역 목록에서 뺌", flush=True)
        elif missing:
            bad(f"지역 목록에 있는데 파일 없음: {[r['code'] for r in missing]}")
        for r in index["regions"]:
            if r.get("count") and not (ROOT / "details" / f"{r['code']}.json").exists():
                bad(f"details/{r['code']}.json 없음 (단지를 누르면 거래 내역이 안 뜸)")
    for name in OTHER_JSON + [f"buildings/{f.name}" for f in sorted((ROOT / "buildings").glob("*.json"))] \
            + [f"details/{f.name}" for f in sorted((ROOT / "details").glob("*.json"))]:
        f = ROOT / name
        if f.exists():
            try:
                json.loads(f.read_text(encoding="utf-8"))
            except ValueError as e:
                bad(f"{name}: JSON 깨짐 ({e})")
    if not (ROOT / "app" / "index.html").exists():
        bad("웹 앱(app/index.html) 없음")


def live():
    print("[검사] 실제 앱 주소", SITE, flush=True)

    def read(path):
        url = f"{SITE}{path}?t={int(time.time())}"
        for i in range(3):
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    return r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                err = e
            except Exception as e:  # noqa: BLE001
                err = e
            time.sleep(3)
        raise err

    try:
        text = read("index.json")
    except Exception as e:  # noqa: BLE001
        bad(f"index.json 받기 실패 ({e})")
        return
    if text is None:
        bad("index.json 없음 (404)")
        return
    index = load_index(text)
    if index:
        missing = check_regions(index, read)
        for r in missing:
            bad(f"regions/{r['code']}.json 없음 (404) → 앱 로딩이 멈춤")
        print(f"  지역 {len(index['regions'])}곳 확인 (자료 갱신 {index.get('updated')})", flush=True)
    for name in OTHER_JSON + ["app/"]:
        try:
            if read(name) is None:
                bad(f"{name} 없음 (404)")
        except Exception as e:  # noqa: BLE001
            bad(f"{name} 받기 실패 ({e})")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--live" in args:
        live()
    else:
        local("--fix" in args)
    print("[검사] 이상 없음" if not problems else f"[검사] 오류 {len(problems)}건", flush=True)
    sys.exit(1 if problems else 0)
