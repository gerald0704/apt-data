"""
K-apt(공동주택관리정보시스템) 공공데이터로 단지의 주차대수를 가져옵니다.
건축물대장에 주차대수가 비어 있는 단지만 채우는 용도입니다.

쓰는 API (공공데이터포털에서 각각 활용신청 필요, 키는 공공데이터포털 인증키):
  - 국토교통부_공동주택 단지 목록제공 서비스   AptListService4/getLegaldongAptList4  (법정동 → 단지코드)
  - 국토교통부_공동주택 기본 정보제공 서비스   AptBasisInfoServiceV5/getAphusBassInfoV5 (단지 주소)
                                             AptBasisInfoServiceV5/getAphusDtlInfoV5  (주차대수)

시험:  python kapt_info.py 1168011000 486      (법정동코드 10자리, 지번)
       키는 환경변수 KAPT_KEY, 없으면 ../../data-collector/kapt_key.txt
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("KAPT_BASE", "https://apis.data.go.kr/1613000")  # 2026-12-17 시험: GitHub에서 http는 더 자주 끊겨 https 그대로
LIST_OP = "AptListService4/getLegaldongAptList4"
BASS_OP = "AptBasisInfoServiceV5/getAphusBassInfoV5"
DTL_OP = "AptBasisInfoServiceV5/getAphusDtlInfoV5"
# 공용관리비 (국토교통부_공동주택 공용관리비 정보제공 서비스): 항목마다 따로, 한 번에 한 단지·한 달치
FEE_SVC = "AptCmnuseManageCostServiceV3"
# 제사무비·교육훈련비는 주소를 찾지 못해 빠짐 (2026-12 기준, 보통 금액이 작음)
FEE_OPS = ["LaborCost", "Taxdue", "ClothingCost", "VhcleMntncCost", "EtcCost", "CleaningCost", "GuardCost",
           "DisinfectionCost", "ElevatorMntncCost", "HomeNetworkMntncCost", "RepairsCost", "FacilityMntncCost",
           "SafetyCheckUpCost", "DisasterPreventionCost", "ConsignManageFee"]


class KaptError(Exception):
    """kind: 'key' (키 미등록), 'quota' (하루 한도), 'other'"""
    def __init__(self, msg, kind="other"):
        super().__init__(msg)
        self.kind = kind


# 초당 요청 수 제한(429 Too Many Requests)에 걸리지 않게 요청 사이 간격 (여러 개를 동시에 보내도 함께 지킴)
# K-apt는 1초에 8개씩 몰아 조회하면 몇 분간 'HTTP_ERROR'(코드 04)로 막힘 (2026-12-05 확인) → 3개로
_gap = 1.0 / float(os.environ.get("KAPT_RPS", "3"))
_lock = threading.Lock()
_next = [0.0]


def _pace():
    with _lock:
        now = time.time()
        t = max(now, _next[0])
        _next[0] = t + _gap
    if t > now:
        time.sleep(t - now)


# 이 시각(time.time())이 지나면 더 기다리지 않고 바로 실패로 (작업이 시간 제한에 걸려 강제로 끊기면 받은 자료도 못 올림)
DEADLINE = [None]
NET_TRIES = int(os.environ.get("KAPT_NET_TRIES", "3"))      # 접속 끊김 때 시도 횟수
NET_TIMEOUT = int(os.environ.get("KAPT_TIMEOUT", "12"))      # 응답 기다리는 초


def call(op, key, params):
    if DEADLINE[0] and time.time() > DEADLINE[0]:
        raise KaptError("작업 시간 끝")
    k = key if "%" in key else urllib.parse.quote(key, safe="")
    url = f"{BASE}/{op}?serviceKey={k}&" + urllib.parse.urlencode({**params, "_type": "json"})
    text = ""
    for i in range(8):
        if i and DEADLINE[0] and time.time() > DEADLINE[0]:
            raise KaptError("작업 시간 끝")
        _pace()
        try:
            with urllib.request.urlopen(url, timeout=NET_TIMEOUT) as r:
                text = r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and "LIMITED_NUMBER" not in text and i < 7:  # 초당 한도 → 쉬었다 다시
                time.sleep(3 + i * 3)
                continue
            if e.code in (502, 503, 504) and i < 7:
                time.sleep(2 + i * 3)
                continue
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:  # 접속 지연·끊김 → 두 번만 다시
            # (2026-12-17: GitHub 서버에서는 K-apt 접속이 자주 끊겨, 오래 기다리며 다시 하면 1시간에 140곳밖에 못 했음
            #  → 빨리 포기하고 그 단지는 다음 실행에 다시. 다른 단지들은 그동안 계속 조회)
            text = f"NETWORK {e}"
            if i < NET_TRIES - 1:
                time.sleep(1 + i * 2)
                continue
            raise KaptError(f"접속 실패: {e}")
        if "PER_SECOND" in text and i < 7:
            time.sleep(1 + i)
            continue
        # K-apt 서버가 바쁠 때 오는 'HTTP_ERROR'(코드 04) 등 정상 응답이 아닌 것 → 쉬었다 다시
        # (이걸 '단지 없음'으로 받아들이면 빈 값이 저장돼 짝짓기를 놓침)
        if '"response"' not in text and "NOT_REGISTERED" not in text and "LIMITED_NUMBER" not in text \
                and "NO_OPENAPI_SERVICE" not in text and i < 7:
            time.sleep((5, 15, 30, 60, 60, 60, 60)[i])  # 막힘은 몇 분 가므로 길게 쉼 (최대 약 5분)
            continue
        break
    if "NOT_REGISTERED" in text:
        raise KaptError("인증키가 K-apt 서비스에 등록되지 않음", "key")
    if "LIMITED_NUMBER" in text:
        raise KaptError("하루 호출 한도 초과", "quota")
    if "NO_OPENAPI_SERVICE" in text:
        raise KaptError("API 주소가 없어짐(버전 변경?)", "key")
    try:
        data = json.loads(text)
    except ValueError:
        raise KaptError(f"K-apt 응답 이상: {text[:80]}")
    if "response" not in data:
        raise KaptError(f"K-apt 서버 오류: {str(data.get('errMsg') or data)[:80]}")
    return data["response"].get("body", {}) or {}


def items_of(body):
    """응답 모양이 버전마다 달라서 (items 가 목록 / {item: 목록} / {item: 하나} / item 하나) 모두 목록으로"""
    it = body.get("items", body.get("item"))
    if isinstance(it, dict):
        it = it.get("item", it)
    if it is None or it == "":
        return []
    return it if isinstance(it, list) else [it]


def complexes_in_dong(key, bjd_code):
    """법정동(10자리)의 단지 목록 [{kaptCode, kaptName}]"""
    out, page = [], 1
    while True:
        body = call(LIST_OP, key, {"bjdCode": bjd_code, "numOfRows": 100, "pageNo": page})
        rows = items_of(body)
        out += [{"kaptCode": r.get("kaptCode"), "kaptName": r.get("kaptName")} for r in rows if r.get("kaptCode")]
        total = int(body.get("totalCount") or 0)
        if not rows or len(out) >= total or page >= 20:
            return out
        page += 1


def jibun_of(addr, dong):
    """'서울특별시 강남구 압구정동 486 한양아파트' → '486' (동 이름 뒤의 첫 번지)"""
    if not addr:
        return None
    s = addr
    if dong and dong.split(" ")[-1] in s:
        s = s.split(dong.split(" ")[-1], 1)[1]
    m = re.search(r"(산\s*)?(\d+)(?:-(\d+))?", s)
    if not m:
        return None
    return f"{'산' if m.group(1) else ''}{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else "")


def basic(key, kapt_code):
    rows = items_of(call(BASS_OP, key, {"kaptCode": kapt_code}))
    return rows[0] if rows else {}


def parking(key, kapt_code):
    """주차대수 (지상 + 지하). 항목 이름: kaptdPcnt(지상), kaptdPcntu(지하)"""
    rows = items_of(call(DTL_OP, key, {"kaptCode": kapt_code}))
    if not rows:
        return None
    total = 0
    found = False
    for k, v in rows[0].items():
        if k.startswith("kaptdPcnt"):
            try:
                total += int(float(v))
                found = True
            except (TypeError, ValueError):
                pass
    return total if found and total > 0 else None


def fee_month(key, kapt_code, ym):
    """한 달 공용관리비 합계(원, 단지 전체). 자료가 없는 달은 None"""
    total, found = 0, False
    for i, op in enumerate(FEE_OPS):
        rows = items_of(call(f"{FEE_SVC}/getHsmp{op}InfoV3", key, {"kaptCode": kapt_code, "searchDate": ym}))
        if i == 0 and not rows:
            return None  # 첫 항목(인건비)부터 없으면 그 달 자료가 아직 안 올라온 것 → 나머지는 안 물어봄 (1번만 호출)
        for r in rows:
            for k, v in r.items():
                if k in ("kaptCode", "kaptName") or v is None:
                    continue
                try:
                    total += int(float(v))
                    found = True
                except (TypeError, ValueError):
                    pass
    return total if found else None


def basic_summary(b):
    """기본 정보에서 쓰는 항목만: 주소, 이름, 복도 유형, 난방 방식, 전용면적 합(관리비 ㎡당 계산용)"""
    def f(*names):
        for n in names:
            try:
                v = float(b.get(n))
                if v > 0:
                    return v
            except (TypeError, ValueError):
                pass
        return None
    hh = f("kaptdaCnt", "hoCnt")
    area = f("privArea")  # 단지 전체 세대 전용면적 합(㎡): 공용관리비 ㎡당 금액 계산용
    return {
        "area": round(area, 2) if area else None,
        "addr": b.get("kaptAddr"), "name": b.get("kaptName"),
        "hall": (b.get("codeHallNm") or "").strip() or None,     # 계단식 / 복도식 / 혼합식
        "heat": (b.get("codeHeatNm") or "").strip() or None,     # 개별난방 / 지역난방 / 중앙난방
        "hh": int(hh) if hh else None,                            # 세대수
        # 전용면적 구간별 세대수 (60㎡ 이하 / 60~85 / 85~135 / 135 초과)
        "bands": {k: int(float(v)) for k, v in b.items()
                  if k.startswith("kaptMparea") and str(v or "").replace(".", "", 1).isdigit() and float(v) > 0},
    }


if __name__ == "__main__":
    from pathlib import Path
    key = os.environ.get("KAPT_KEY") or (Path(__file__).resolve().parents[2] / "data-collector" / "kapt_key.txt").read_text(encoding="utf-8-sig").strip()
    bjd, jb = (sys.argv[1:3] + [None, None])[:2] if len(sys.argv) > 1 else ("1168011000", "486")
    for c in complexes_in_dong(key, bjd):
        b = basic(key, c["kaptCode"])
        j = jibun_of(b.get("kaptAddr"), "")
        mark = " <==" if jb and j and j.split("-")[0] == jb.split("-")[0] else ""
        print(c["kaptCode"], c["kaptName"], b.get("kaptAddr"), j, mark)
        if mark:
            print("   상세:", json.dumps(items_of(call(DTL_OP, key, {"kaptCode": c["kaptCode"]})), ensure_ascii=False)[:800])
            print("   주차대수:", parking(key, c["kaptCode"]))
            print("   기본 요약:", basic_summary(b))
            print("   2026년 9월 공용관리비 합계:", fee_month(key, c["kaptCode"], "202609"))
