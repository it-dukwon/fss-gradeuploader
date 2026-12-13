"""
축평원 본장(등급판정결과 → 돼지도체) 과거 데이터 범위 소급.

평상 크롤(download_mainfarm.py)의 범위 백필과 같은 화면을 쓰지만, 과거 전체를 다시 받을 때 문제가 되는
부분을 고쳤다.

- 조회 후 고정 8초 대기 → 조회 요청이 끝날 때까지 기다린다 (긴 기간은 응답이 늦어 이전 결과를 읽는다).
- 행 찾기를 (작업장+판정일자) 포함 여부가 아니라 '그 행의 모든 칸 글자가 같은 줄'로 한다
  (같은 날·같은 작업장 행이 둘 이상이면 앞의 것만 두 번 받게 된다).
- 받은 파일의 머리글(작업장명·판정일자)이 그 행과 같은지 확인하고, 다르면 올리지 않는다.
- 행마다 결과를 연도별 기록 파일(backfill/mainfarm_manifest_YYYY.json)에 남겨 이어받는다.
- 평상 컨테이너(mainfarm-uploader)가 아니라 소급 전용 컨테이너에 올린다 (webapp ETL·발송 hook 방지).

env:
  MAINFARM_BACKFILL_START_DATE / MAINFARM_BACKFILL_END_DATE   소급 범위 (YYYY-MM-DD). 둘 다 있어야 동작.
  MAINFARM_BACKFILL_CHUNK_MONTHS      한 번에 조회할 개월 수 (기본 1)
  MAINFARM_BACKFILL_DRY_RUN=true      조회만 하고 화면 구조·행 목록을 로그로 남긴다
  MAINFARM_BACKFILL_CONTAINER         업로드 컨테이너 (기본 mainfarm-backfill)
  MAINFARM_BACKFILL_DOWNLOAD_TIMEOUT  행 1건 다운로드 대기(초, 기본 90)
  MAINFARM_BACKFILL_SEARCH_TIMEOUT    조회 응답 대기(초, 기본 180)
  MAINFARM_BACKFILL_REDO=true         이미 받은 행도 다시 받는다
"""

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

import ops_storage
import backfill_ekape as _be
from backfill_ekape import _Uploader, _flag, split_chunks
from download_grades import (
    KST,
    auto_accept_dialog,
    capture_diagnostics,
    describe_modals,
    dismiss_all_popups,
    login_ekape,
    resolve_ekape_credentials,
)
from download_mainfarm import (
    _close_detail_popup,
    _wait_popup_gone,
    navigate_to_mainfarm,
    search_main_grid,
)

logger = logging.getLogger(__name__)

GRID = "grdGradeJudgeRst"
WIN = "winSN00030200"  # 돼지도체 창
CLICK_CELL = 3  # 작업장 칸 — 누르면 상세 팝업이 열린다
LIVE_CONTAINERS = ("xls-uploader", "mainfarm-uploader")

CHUNK_MONTHS = int(os.getenv("MAINFARM_BACKFILL_CHUNK_MONTHS", "1"))
DOWNLOAD_TIMEOUT = int(os.getenv("MAINFARM_BACKFILL_DOWNLOAD_TIMEOUT", "90"))
SEARCH_TIMEOUT = int(os.getenv("MAINFARM_BACKFILL_SEARCH_TIMEOUT", "180"))
BACKFILL_CONTAINER = os.getenv("MAINFARM_BACKFILL_CONTAINER", "mainfarm-backfill").strip()
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "./downloads")
BTN_EXCEL = 'div[id$="CPCA201.form.btnExcel"], div[id$="CPCA202.form.btnExcel"]'


def _js(src):
    """위임현황 소급의 그리드 접근 JS 를 본장 그리드용으로 바꾼다 (버튼 칸 제외 없음)."""
    # 같은 이름의 그리드가 소도체 창(winSN00030100)에도 있다 → 돼지도체 창(winSN00030200)으로 한정
    out = src.replace(_be.GRID, GRID).replace(json.dumps(list(_be.SKIP_CELLS)), "[]")
    out = out.replace("'[id$=\".%s\"]'" % GRID, "'[id*=\"%s\"][id$=\".%s\"]'" % (WIN, GRID))
    out = out.replace("'[id*=\".%s.body.gridrow_\"]'" % GRID, "'[id*=\"%s\"][id*=\".%s.body.gridrow_\"]'" % (WIN, GRID))
    out = out.replace("'[id$=\"' + suffix", "'[id*=\"%s\"][id$=\"' + suffix" % WIN)
    return out


_JS_ROW_COUNT = _js(_be._JS_ROW_COUNT)
_JS_DESCRIBE = _js(_be._JS_DESCRIBE)
_JS_ROWS = _js(_be._JS_ROWS)
_JS_SCROLL_TO = _js(_be._JS_SCROLL_TO)
_JS_FIND_BAND = _js(_be._JS_FIND_BAND)


def manifest_path(year):
    return f"backfill/mainfarm_manifest_{year}.json"


def search_and_wait(page, start_date, end_date):
    """조회 후 서버 요청(.do)이 모두 끝날 때까지 기다린다. Returns (ok, detail, urls)."""
    inflight = set()
    finished = []

    def on_req(r):
        if ".do" in r.url:
            inflight.add(r)

    def on_done(r):
        if r in inflight:
            inflight.discard(r)
            finished.append(r.url.split("?")[0].rsplit("/", 1)[-1])

    page.on("request", on_req)
    page.on("requestfinished", on_done)
    page.on("requestfailed", on_done)
    try:
        res = search_main_grid(page, start_date, end_date)  # 값 입력 + 조회 클릭 (+8초)
        if res != "ok":
            return False, f"search:{res}", finished
        end = time.time() + SEARCH_TIMEOUT
        quiet_since = None
        while time.time() < end:
            if finished and not inflight:
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since >= 2:
                    return True, None, finished
            else:
                quiet_since = None
            page.wait_for_timeout(300)
        return False, f"조회 응답 대기 초과({SEARCH_TIMEOUT}s, 진행 중 {len(inflight)}건, 완료 {finished})", finished
    finally:
        page.remove_listener("request", on_req)
        page.remove_listener("requestfinished", on_done)
        page.remove_listener("requestfailed", on_done)


def wait_rows_stable(page, max_wait=20):
    last = None
    stable_since = time.time()
    end = time.time() + max_wait
    while time.time() < end:
        res = page.evaluate(_JS_ROW_COUNT)
        n = res.get("rows", -1) if isinstance(res, dict) else -1
        if n != last:
            last = n
            stable_since = time.time()
        elif time.time() - stable_since >= 2:
            break
        time.sleep(0.5)
    return last if last is not None else -1


def xls_summary(path):
    """본장 파일 머리글(작업장명, 판정일자)과 데이터 행 수."""
    try:
        import xlrd
        sh = xlrd.open_workbook(path).sheet_by_index(0)
        info = {"nrows": sh.nrows, "ncols": sh.ncols}
        for r in range(min(5, sh.nrows)):
            for c in range(sh.ncols):
                v = str(sh.cell_value(r, c)).strip()
                if v.startswith("출하자명"):
                    info["shipper"] = v.split(":", 1)[-1].strip()
                elif v.startswith("작업장명"):
                    info["house"] = v.split(":", 1)[-1].strip()
                elif v.startswith("판정일자"):
                    info["date"] = v.split(":", 1)[-1].strip()
        data = 0
        for r in range(5, sh.nrows):
            seq = str(sh.cell_value(r, 0)).strip()
            mmdd = str(sh.cell_value(r, 2)).strip().split(".")[0]
            if seq and mmdd.isdigit():
                data += 1
        info["data_rows"] = data
        return info
    except Exception as e:
        return {"error": str(e)[:200], "size": os.path.getsize(path) if os.path.exists(path) else None}


def _digits(s):
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def _download_row(page, row_idx, save_dir):
    """row_idx 행의 상세 팝업을 열어 '등급판정결과 내역 저장'으로 파일을 받는다.

    Returns: (status, path|None, detail)  status = ok | no_band | no_cell | no_popup | no_file | error
    """
    res = page.evaluate(_JS_SCROLL_TO, row_idx)
    if not isinstance(res, dict) or not res.get("ok"):
        return "error", None, f"scroll:{res}"

    band = -1
    info = {}
    for _ in range(10):
        time.sleep(0.45)  # 스크롤 정착 대기
        info = page.evaluate(_JS_FIND_BAND, row_idx) or {}
        band = info.get("band", -1)
        if isinstance(band, int) and band >= 0:
            break
    if band < 0:
        return "no_band", None, f"{info}"

    cell = page.query_selector(f'div[id*="{WIN}"][id*="{GRID}.body"][id$="gridrow_{band}.cell_{band}_{CLICK_CELL}"]')
    if not cell:
        return "no_cell", None, f"band={band}"
    try:
        cell.scroll_into_view_if_needed(timeout=1500)
    except Exception:
        pass
    try:
        cell.click(timeout=4000)
    except Exception as e:
        return "no_cell", None, f"band={band} 클릭 실패: {str(e)[:100]}"

    save_btn = None
    for _ in range(60):  # ~12초
        cand = page.query_selector(BTN_EXCEL)
        if cand:
            try:
                box = cand.bounding_box()
                if box and box["width"] > 0 and box["height"] > 0:
                    save_btn = cand
                    break
            except Exception:
                pass
        time.sleep(0.2)
    try:
        if save_btn is None:
            return "no_popup", None, f"band={band} 저장 버튼 없음"
        try:
            with page.expect_download(timeout=DOWNLOAD_TIMEOUT * 1000) as dl_info:
                try:
                    save_btn.click(timeout=5000)
                except Exception:
                    save_btn.click(force=True, timeout=5000)
            dl = dl_info.value
            path = os.path.join(save_dir, f"row{row_idx:04d}_{dl.suggested_filename or 'grade.xls'}")
            dl.save_as(path)
            return "ok", path, f"band={band}"
        except Exception as e:
            return "no_file", None, f"band={band} {str(e)[:160]}"
    finally:
        _close_detail_popup(page)
        if not _wait_popup_gone(page, timeout_s=6):
            _close_detail_popup(page, force=True)
            _wait_popup_gone(page, timeout_s=4)
        time.sleep(0.5)


def run_backfill(remaining_sec=None):
    start_s = os.getenv("MAINFARM_BACKFILL_START_DATE", "").strip()
    end_s = os.getenv("MAINFARM_BACKFILL_END_DATE", "").strip()
    dry_run = _flag("MAINFARM_BACKFILL_DRY_RUN")
    redo = _flag("MAINFARM_BACKFILL_REDO")
    chunks = split_chunks(start_s, end_s, CHUNK_MONTHS)
    logger.info(f"=== 본장 소급 시작: {start_s} ~ {end_s}, 구간 {len(chunks)}개"
                f"{' (dry-run)' if dry_run else ''} → 컨테이너 {BACKFILL_CONTAINER} ===")
    summary = {"status": "ok", "chunks_done": 0, "downloaded": 0, "uploaded": 0, "failed": 0,
               "skipped": 0, "pending": 0}

    if not dry_run and BACKFILL_CONTAINER in LIVE_CONTAINERS:
        summary["status"] = "refused"
        logger.error(f"소급 파일을 평상 컨테이너({BACKFILL_CONTAINER})에 올릴 수 없다.")
        return summary

    ekape_id, ekape_pw, cred_err = resolve_ekape_credentials()
    if cred_err:
        summary["status"] = "config_missing"
        logger.error(cred_err)
        return summary

    manifests = {}

    def manifest_of(year):
        if year not in manifests:
            manifests[year] = ops_storage.read_json(manifest_path(year), default={}) or {}
        return manifests[year]

    uploader = None if dry_run else _Uploader(BACKFILL_CONTAINER)
    base_dir = Path(DOWNLOAD_DIR) / "backfill_mainfarm"
    base_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=os.getenv("HEADLESS", "false").lower() == "true",
            args=["--no-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1080", "--start-maximized"],
        )
        context = browser.new_context(viewport={"width": 1920, "height": 1080}, accept_downloads=True)
        page = context.new_page()
        try:
            if not login_ekape(page, ekape_id, ekape_pw):
                summary["status"] = "login_failed"
                return summary
            nav_ok, nav_detail = navigate_to_mainfarm(page)
            if not nav_ok:
                summary["status"] = "nav_failed"
                logger.error(nav_detail)
                return summary
            page.on("dialog", auto_accept_dialog)

            described = False
            for (cs, ce) in chunks:
                key = f"{cs}~{ce}"
                year = cs[:4]
                manifest = manifest_of(year)
                entry = manifest.setdefault(key, {"rows": {}})
                if entry.get("complete") and not redo and not dry_run:
                    summary["chunks_done"] += 1
                    continue
                if remaining_sec and remaining_sec() < 150:
                    summary["pending"] += 1
                    continue

                ok, detail, urls = search_and_wait(page, cs, ce)
                if not ok:
                    summary["failed"] += 1
                    summary["status"] = "partial"
                    logger.error(f"[{key}] 조회 실패: {detail} / " + capture_diagnostics(page, f"mfbackfill_search_{cs}"))
                    continue
                row_count = wait_rows_stable(page)
                modals = describe_modals(page)
                if modals:
                    dismiss_all_popups(page)
                logger.info(f"[{key}] 조회 결과 {row_count}행 (요청 {urls}, 모달={modals})")
                if row_count is None or row_count < 0:
                    summary["failed"] += 1
                    summary["status"] = "partial"
                    logger.error(f"[{key}] 그리드 못 찾음 / " + capture_diagnostics(page, f"mfbackfill_grid_{cs}"))
                    continue
                entry.update({"row_count": row_count, "searched_at": datetime.now(KST).isoformat()})

                if dry_run and not described:
                    described = True
                    desc = page.evaluate(_JS_DESCRIBE)
                    if isinstance(desc, dict):
                        desc.pop("comps", None)
                    logger.info(f"[화면] {json.dumps(desc, ensure_ascii=False)}")

                listing = page.evaluate(_JS_ROWS, [0, row_count]) if row_count else {"rows": []}
                rows = listing.get("rows", []) if isinstance(listing, dict) else []
                if dry_run:
                    for i, r in enumerate(rows):
                        logger.info(f"[{key}] 행{i}: {json.dumps(r, ensure_ascii=False)}")
                    summary["chunks_done"] += 1
                    continue

                chunk_dir = base_dir / key.replace("~", "_")
                chunk_dir.mkdir(parents=True, exist_ok=True)
                seen = {}
                n_ok = n_fail = n_skip = 0
                stopped = False
                for i, r in enumerate(rows):
                    raw = r.get("raw") or {}
                    sig = "|".join(t or "" for t in r.get("texts", []))
                    seen[sig] = seen.get(sig, 0) + 1
                    if seen[sig] > 1:
                        sig = f"{sig}#{seen[sig]}"
                    done = entry["rows"].get(sig)
                    if done and done.get("status") == "ok" and not redo:
                        n_skip += 1
                        continue
                    if remaining_sec and remaining_sec() < DOWNLOAD_TIMEOUT + 45:
                        stopped = True
                        break

                    status, path, detail = "error", None, ""
                    for attempt in (1, 2):  # 실패하면 한 번 더
                        status, path, detail = _download_row(page, i, str(chunk_dir))
                        if status == "ok":
                            break
                        logger.warning(f"[{key}] 행{i} 시도{attempt} {status}: {detail}")
                        dismiss_all_popups(page)
                    rec = {"status": status, "row": i, "raw": raw, "texts": r.get("texts"), "detail": detail,
                           "at": datetime.now(KST).isoformat()}
                    if status == "ok":
                        summary["downloaded"] += 1
                        xs = xls_summary(path)
                        rec["xls"] = xs
                        try:
                            # 화면 전체두수와 파일 행 수 대조 (다르면 기록만 — 병합 단계에서 다시 본다)
                            rec["count_match"] = int(float(str(raw.get("totalCnt", "")).replace(",", ""))) == xs.get("data_rows")
                        except Exception:
                            rec["count_match"] = None
                        row_text = " ".join(t or "" for t in r.get("texts", []))
                        row_digits = _digits(row_text)
                        house = xs.get("house") or ""
                        d8 = _digits(xs.get("date"))[:8]
                        # 다른 행의 파일을 받았는지 확인: 파일의 작업장명·판정일자가 이 행에 있어야 한다
                        if xs.get("error") or not house or house not in row_text or not d8 or d8 not in row_digits:
                            rec["status"] = status = "mismatch"
                            logger.error(f"[{key}] 행{i} 파일 머리글({house}, {xs.get('date')})이 행과 다름 — 업로드 안 함")
                        else:
                            name = f"mf{d8}_{i:04d}_{datetime.now(KST):%Y%m%d%H%M%S}.xls"
                            try:
                                rec["size"] = uploader.upload(path, name)
                                rec["file"] = name
                                summary["uploaded"] += 1
                            except Exception as e:
                                rec["status"] = status = "upload_failed"
                                rec["detail"] = str(e)[:200]
                        try:
                            os.remove(path)
                        except Exception:
                            pass
                    if status == "ok":
                        n_ok += 1
                        logger.info(f"[{key}] 행{i}/{row_count} OK {rec.get('file')} {json.dumps(rec.get('xls'), ensure_ascii=False)}")
                    else:
                        n_fail += 1
                        summary["failed"] += 1
                        summary["status"] = "partial"
                        logger.warning(f"[{key}] 행{i}/{row_count} {status}: {detail} / {r.get('texts')}")
                    entry["rows"][sig] = rec
                    if (n_ok + n_fail) % 10 == 0:
                        ops_storage.write_json(manifest_path(year), manifest)

                summary["skipped"] += n_skip
                if stopped:
                    summary["pending"] += 1
                    logger.warning(f"[{key}] 실행 예산 부족 — 남은 행은 다음 실행으로")
                else:
                    oks = sum(1 for v in entry["rows"].values() if v.get("status") == "ok")
                    entry["complete"] = (oks >= row_count)
                    summary["chunks_done"] += 1
                ops_storage.write_json(manifest_path(year), manifest)
                logger.info(f"[{key}] 구간 {'중단' if stopped else '완료'}: 행 {row_count}, 받음 {n_ok}, 건너뜀 {n_skip}, 실패 {n_fail}")
        except Exception as e:
            summary["status"] = "error"
            logger.error(f"본장 소급 중 예외: {str(e)[:300]}")
            try:
                logger.error(capture_diagnostics(page, "mfbackfill_error"))
            except Exception:
                pass
        finally:
            for year, m in manifests.items():
                try:
                    if not dry_run:
                        ops_storage.write_json(manifest_path(year), m)
                except Exception:
                    pass
            try:
                context.close()
                browser.close()
            except Exception:
                pass

    if summary["pending"] and summary["status"] == "ok":
        summary["status"] = "incomplete"
    logger.info(f"=== 본장 소급 종료: {json.dumps(summary, ensure_ascii=False)} ===")
    return summary
