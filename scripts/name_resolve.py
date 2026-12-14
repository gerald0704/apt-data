"""
건축물대장에서 못 찾은 단지의 실제 지번을 단지 이름으로 찾기
  실거래 신고 지번이 재개발 전 옛 지번이거나 동 이름이 실제와 다른 단지가 많음
  (예: 장위자이레디언트 신고 '장위동 62-1', 경희궁자이 2단지 신고 '교남동 199')
방법: 카카오 지도에서 단지 이름 검색 → 분류가 '아파트'이고 이름이 맞는 곳만 → 그 곳의 지번
  엉뚱한 가게(치킨집, 부동산, 충전소 등)가 잡히지 않게 이름이 맞는지 꼭 확인
"""
import json
import re
import urllib.parse
import urllib.request

_SKIP = ("관리사무소", "상가", "어린이집", "경로당", "주차장", "부동산", "공인중개", "노인정", "독서실",
         "충전소", "놀이터", "정문", "후문", "입구", "커뮤니티", "피트니스", "도서관", "유치원", "동 ")


def norm(name):
    """비교용 이름: 괄호·공백·'아파트' 등 빼기. 예: '경희궁자이(2단지)' → '경희궁자이2단지'"""
    s = re.sub(r"\(([^)]*)\)", lambda m: m.group(1) if re.search(r"\d+단지|^\d+$", m.group(1)) else "", name or "")
    s = re.sub(r"\s+|아파트|APT|apt|주상복합", "", s)
    return s.lower()


def same_name(a, b):
    """단지 이름이 같은지: 한쪽이 다른 쪽을 포함(2글자 이상) + 단지 번호가 있으면 같아야 함"""
    x, y = norm(a), norm(b)
    if len(x) < 2 or len(y) < 2:
        return False
    dx, dy = re.findall(r"(\d+)단지", x), re.findall(r"(\d+)단지", y)
    if dx and dy and dx != dy:
        return False
    bx, by = re.sub(r"\d+단지", "", x), re.sub(r"\d+단지", "", y)
    if len(bx) < 2 or len(by) < 2:
        return False
    return bx in by or by in bx


def _addr(addr):
    """'서울 성북구 장위동 1-5' → ('장위동', '1-5'), 리 단위면 ('○○읍 ○○리', 지번)"""
    m = re.match(r"^\S+\s+(?:\S+[시군구]\s+)*((?:\S+[읍면]\s+)?\S+[동가로리])\s+(산\s*)?(\d+(?:-\d+)?)$", (addr or "").strip())
    if not m:
        return None
    return m.group(1), ("산 " if m.group(2) else "") + m.group(3)


def kakao_places(key, query, lat, lng, radius=1000):
    url = "https://dapi.kakao.com/v2/local/search/keyword.json?" + urllib.parse.urlencode(
        {"query": query, "x": lng, "y": lat, "radius": radius, "sort": "accuracy", "size": 15})
    req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {key}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8")).get("documents", [])


def candidates(key, c):
    """이 단지의 실제 지번 후보 [(동, 지번, 카카오 이름)] (가까운 순, 중복 없음)"""
    pos = c.get("pos")
    if not key or not pos:
        return []
    names = [c.get("mapName"), c["name"]]
    out, seen = [], set()
    for nm in [n for n in names if n]:
        q = re.sub(r"\([^)]*\)", "", nm).strip() or nm
        # 거리순으로 찾으면 단지 안 가게들에 묻힘 → 정확도순, '아파트'를 붙여서
        for query in (f"{q} 아파트", q):
            try:
                # '현대', '강남'처럼 흔한 짧은 이름은 가까운 곳(400m)만
                docs = kakao_places(key, query, pos[0], pos[1], 400 if len(norm(q)) <= 3 else 1000)
            except Exception:
                continue
            for d in docs:
                pn = d.get("place_name", "")
                if "아파트" not in d.get("category_name", "") or any(w in pn for w in _SKIP):
                    continue
                if not (same_name(pn, nm) or same_name(pn, c["name"])):
                    continue
                a = _addr(d.get("address_name"))
                if a and a not in seen and a != (c["dong"], c.get("jibun", "")):
                    seen.add(a)
                    out.append((a[0], a[1], pn))
            if out:
                return out
    return out


def plausible(info, c, place_name):
    """찾은 건축물대장이 이 단지가 맞는지: 대장 건물 이름이 있으면 이름이 맞아야 함"""
    if not info:
        return False
    # 준공년도가 실거래 신고의 건축년도와 2년 넘게 다르면 다른 건물 (2026-12-14)
    # (예: 천호동 다성이즈빌(437-22) 2004년 건물에 같은 이름 다른 건물인 121-32의 2017년 대장이 붙었음)
    ua, by = (info.get("useApr") or "")[:4], c.get("buildYear")
    if ua.isdigit() and by and abs(int(ua) - int(by)) > 2:
        return False
    full = info.get("fullName")
    if full and not (same_name(full, c["name"]) or same_name(full, place_name) or same_name(full, c.get("mapName") or "")):
        return False
    return True
