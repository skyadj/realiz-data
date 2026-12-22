#!/usr/bin/env python3
"""
국토부 아파트 실거래(매매·전월세)를 받아 RealiZ 앱이 읽는 스냅샷 파일을 만든다.

- 앱 사용자가 몇 명이든 국토부 API 호출은 이 스크립트가 하루 한 번만 한다.
- 월별 파일(trade_YYYYMM.tsv.gz, rent_YYYYMM.tsv.gz)과 manifest.json 을 --out 폴더에 쓴다.
- 이전 결과(--prev)가 있으면 오래된 달은 다시 받지 않고, 일부 지역이 실패해도 이전 값을 이어서 쓴다.
- 인증키는 환경변수 MOLIT_KEY 로만 받는다. 로그에는 키가 들어간 주소를 남기지 않는다.
"""
import argparse
import gzip
import hashlib
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

BASE_URL = {
    "trade": os.environ.get("MOLIT_BASE_TRADE",
        "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"),
    "rent": os.environ.get("MOLIT_BASE_RENT",
        "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"),
}

# 앱(AptTradeRepository.targetSggCodes)과 같은 17개 지역 — 바꾸려면 앱의 목록도 함께 바꿔야 한다
DISTRICTS = [
    "11680",  # 서울 강남구
    "11650",  # 서울 서초구
    "11710",  # 서울 송파구
    "11170",  # 서울 용산구
    "11200",  # 서울 성동구
    "11440",  # 서울 마포구
    "11350",  # 서울 노원구
    "11500",  # 서울 강서구
    "41135",  # 경기 성남시 분당구
    "41590",  # 경기 화성시
    "41117",  # 경기 수원시 영통구
    "41465",  # 경기 용인시 수지구
    "41285",  # 경기 고양시 일산동구
    "28185",  # 인천 연수구
    "26350",  # 부산 해운대구
    "27260",  # 대구 수성구
    "30200",  # 대전 유성구
]

# (종류, 몇 달 전) → 다시 받기까지의 간격(시간). 이번 달·지난달 매매는 매번 갱신한다.
TRADE_OFFSETS = range(0, 7)     # 이번 달 ~ 6개월 전
RENT_OFFSETS = (1, 2)           # 지난달, 전전달
MAX_AGE_HOURS = {
    ("trade", 0): 0, ("trade", 1): 18, ("trade", 2): 6 * 24,
    ("trade", 3): 25 * 24, ("trade", 4): 25 * 24, ("trade", 5): 25 * 24, ("trade", 6): 25 * 24,
    ("rent", 1): 3 * 24, ("rent", 2): 20 * 24,
}

PAGE_SIZE = 1000
MAX_PAGES = 10
FIELDS = ["aptNm", "umdNm", "sggCd", "dealAmount", "excluUseAr", "buildYear",
          "dealYear", "dealMonth", "dealDay", "floor"]


class QuotaError(Exception):
    pass


class ApiError(Exception):
    pass


def log(msg):
    print(msg, flush=True)


def ym_offset(today, off):
    y, m = today.year, today.month - off
    while m <= 0:
        m += 12
        y -= 1
    return f"{y:04d}{m:02d}"


def service_key():
    key = os.environ.get("MOLIT_KEY", "").strip()
    if not key:
        log("환경변수 MOLIT_KEY 가 없습니다 (GitHub 저장소 Settings > Secrets 에 등록하세요)")
        sys.exit(2)
    # 포털의 'Encoding' 키(%가 들어 있음)는 그대로, 'Decoding' 키는 한 번 인코딩해서 보낸다
    return key if "%" in key else urllib.parse.quote(key, safe="")


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "realiz-snapshot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def check_body(body):
    if "LIMITED_NUMBER_OF_SERVICE_REQUESTS" in body or re.search(r"<returnReasonCode>\s*22\s*</returnReasonCode>", body):
        raise QuotaError("하루 호출 한도 초과")
    if "<OpenAPI_ServiceResponse>" in body:
        reason = re.search(r"<returnAuthMsg>([^<]*)</returnAuthMsg>", body)
        raise ApiError("API 오류: " + (reason.group(1) if reason else "알 수 없음"))
    code = re.search(r"<resultCode>\s*([^<\s]*)\s*</resultCode>", body)
    if code and code.group(1) not in ("00", "000"):
        raise ApiError("resultCode=" + code.group(1))


def tag(el, name):
    child = el.find(name)
    return (child.text or "").strip() if child is not None and child.text else ""


def parse_items(kind, body):
    rows = []
    root = ET.fromstring(body)
    raw = 0
    for it in root.iter("item"):
        raw += 1
        if kind == "trade":
            if tag(it, "cdealType") == "O":      # 계약 해제
                continue
            amount = tag(it, "dealAmount")
        else:
            try:
                monthly = int(tag(it, "monthlyRent").replace(",", "") or 0)
            except ValueError:
                monthly = 0
            if monthly > 0:                      # 월세 제외 — 전세(보증금만)만
                continue
            amount = tag(it, "deposit")
        row = [tag(it, "aptNm"), tag(it, "umdNm"), tag(it, "sggCd"), amount,
               tag(it, "excluUseAr"), tag(it, "buildYear"), tag(it, "dealYear"),
               tag(it, "dealMonth"), tag(it, "dealDay"), tag(it, "floor")]
        if row[0] and row[3]:
            rows.append([c.replace("\t", " ").replace("\r", " ").replace("\n", " ") for c in row])
    return rows, raw


def fetch_district(kind, sgg, ym, key):
    """한 (종류, 지역, 월)의 모든 페이지를 받는다. 실패하면 예외."""
    rows = []
    total = None
    page_size = PAGE_SIZE
    for page in range(1, MAX_PAGES + 1):
        url = (f"{BASE_URL[kind]}?serviceKey={key}&LAWD_CD={sgg}&DEAL_YMD={ym}"
               f"&numOfRows={PAGE_SIZE}&pageNo={page}")
        last = None
        for attempt in range(3):
            try:
                body = http_get(url)
                check_body(body)
                parsed, raw = parse_items(kind, body)
                break
            except QuotaError:
                raise
            except (urllib.error.URLError, TimeoutError, ET.ParseError, ApiError, OSError) as e:
                last = e
                time.sleep(2 + attempt * 3)
        else:
            raise ApiError(f"{kind} {sgg} {ym} p{page} 실패: {type(last).__name__}")
        if page == 1:
            m = re.search(r"<totalCount>\s*(\d+)\s*</totalCount>", body)
            total = int(m.group(1)) if m else raw
            n = re.search(r"<numOfRows>\s*(\d+)\s*</numOfRows>", body)
            if n and int(n.group(1)) > 0:
                page_size = int(n.group(1))
        rows.extend(parsed)
        if total is None or page >= math.ceil(total / page_size) or raw == 0:
            break
    return rows


# ── 이전 결과 읽기 / 새 결과 쓰기 ─────────────────────────────

def read_part_file(path):
    by = {}
    if not os.path.exists(path):
        return by
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) < 11:
                continue
            by.setdefault(p[0], []).append(p[1:11])
    return by


def load_prev(prev_dir):
    parts = {}
    mf = os.path.join(prev_dir, "manifest.json") if prev_dir else None
    if not mf or not os.path.exists(mf):
        return parts
    try:
        data = json.load(open(mf, encoding="utf-8"))
        for p in data.get("parts", []):
            rows = read_part_file(os.path.join(prev_dir, p["file"]))
            parts[(p["kind"], p["ym"])] = {
                "rows": rows,
                "fetchedAt": p.get("fetchedAt", ""),
                "missing": set(p.get("missing", [])),
                "stale": set(p.get("stale", [])),
            }
    except Exception as e:      # 이전 결과가 깨졌다면 처음부터 다시 받는다
        log(f"이전 결과를 읽지 못해 처음부터 받습니다: {type(e).__name__}")
        return {}
    return parts


def write_part(out_dir, kind, ym, by_district):
    name = f"{kind}_{ym}.tsv.gz"
    buf = io.BytesIO()
    n = 0
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=9) as gz:
        for sgg in DISTRICTS:
            for row in by_district.get(sgg, []):
                gz.write((sgg + "\t" + "\t".join(row) + "\n").encode("utf-8"))
                n += 1
    data = buf.getvalue()
    with open(os.path.join(out_dir, name), "wb") as f:
        f.write(data)
    return name, hashlib.sha256(data).hexdigest()[:16], n, len(data)


def parse_iso(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out")
    ap.add_argument("--prev", default=None, help="이전 스냅샷 폴더(없으면 처음부터)")
    ap.add_argument("--force", action="store_true", help="이전 결과를 무시하고 전부 다시 받는다")
    ap.add_argument("--today", default=None, help="테스트용 기준일 YYYYMMDD")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    key = service_key()
    now = datetime.now(KST)
    today = datetime.strptime(args.today, "%Y%m%d").replace(tzinfo=KST) if args.today else now
    os.makedirs(args.out, exist_ok=True)
    prev = {} if args.force else load_prev(args.prev)

    wanted = [("trade", o) for o in TRADE_OFFSETS] + [("rent", o) for o in RENT_OFFSETS]
    calls_before = 0
    quota_hit = False
    result_parts = []
    severe = False

    for kind, off in wanted:
        ym = ym_offset(today, off)
        p = prev.get((kind, ym))
        age_ok = False
        if p:
            t = parse_iso(p["fetchedAt"])
            if t is not None:
                age_h = (now - t).total_seconds() / 3600.0
                age_ok = age_h < MAX_AGE_HOURS[(kind, off)] and MAX_AGE_HOURS[(kind, off)] > 0
        if p and age_ok:
            targets = sorted((p["stale"] | p["missing"]) & set(DISTRICTS))
        else:
            targets = list(DISTRICTS)
        rows = {sgg: list(v) for sgg, v in (p["rows"].items() if p else [])}
        missing = set(p["missing"]) if p else set()
        stale = set(p["stale"]) if p else set()
        fetched_at = p["fetchedAt"] if (p and age_ok) else now.isoformat(timespec="seconds")

        if targets and not quota_hit:
            log(f"[{kind} {ym}] {len(targets)}개 지역 조회")

            def work(sgg):
                if quota_hit:
                    raise QuotaError("건너뜀")
                return sgg, fetch_district(kind, sgg, ym, key)

            with ThreadPoolExecutor(max_workers=args.workers) as ex:
                futures = {sgg: ex.submit(work, sgg) for sgg in targets}
                for sgg, fut in futures.items():
                    try:
                        _, got = fut.result()
                        rows[sgg] = got
                        missing.discard(sgg)
                        stale.discard(sgg)
                    except QuotaError:
                        quota_hit = True
                        if sgg in rows:
                            stale.add(sgg)
                        else:
                            missing.add(sgg)
                    except Exception as e:
                        log(f"  실패 {sgg}: {e}")
                        if sgg in rows:
                            stale.add(sgg)
                            missing.discard(sgg)
                        else:
                            missing.add(sgg)
        elif targets and quota_hit:
            for sgg in targets:
                if sgg in rows:
                    stale.add(sgg)
                else:
                    missing.add(sgg)
        else:
            log(f"[{kind} {ym}] 최신 — 건너뜀")

        missing -= set(rows.keys())
        name, sha, n, size = write_part(args.out, kind, ym, rows)
        if len(missing) * 10 > len(DISTRICTS) * 3:
            severe = True
        result_parts.append({
            "kind": kind, "ym": ym, "file": name, "sha": sha, "rows": n, "bytes": size,
            "fetchedAt": fetched_at, "missing": sorted(missing), "stale": sorted(stale),
        })

    # 더 이상 쓰지 않는 달의 파일은 지운다
    keep = {p["file"] for p in result_parts} | {"manifest.json"}
    for f in os.listdir(args.out):
        if f not in keep and (f.startswith("trade_") or f.startswith("rent_")):
            os.remove(os.path.join(args.out, f))

    manifest = (
        "{\n"
        f'"version":1,\n"generatedAt":"{now.isoformat(timespec="seconds")}",\n'
        f'"districts":{json.dumps(DISTRICTS)},\n"parts":[\n'
        + ",\n".join(json.dumps(p, ensure_ascii=False, separators=(",", ":")) for p in result_parts)
        + "\n]\n}\n"
    )
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as f:
        f.write(manifest)

    total_rows = sum(p["rows"] for p in result_parts)
    total_bytes = sum(p["bytes"] for p in result_parts)
    log(f"완료: 파일 {len(result_parts)}개, {total_rows:,}건, {total_bytes/1024:.0f}KB"
        f"{' (한도 초과로 일부 이전 값 유지)' if quota_hit else ''}")
    if severe:
        log("오류: 지역의 30% 이상이 비어 있는 달이 있어 게시하지 않습니다")
        sys.exit(1)


if __name__ == "__main__":
    main()
