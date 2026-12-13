"""
축평원 위탁(돼지도체위임현황) 과거 데이터 범위 소급 — 연도별 분할.

평상 크롤(download_grades.py)은 판정기간을 하루로 잡지만, 이 화면은 농가(위임)별 1행이고
'등급판정결과' 버튼이 조회 기간 전체를 한 파일로 내려준다. 그래서 기간을 넓게 잡아 농가별 파일을 받는다.

- 파일 안 날짜는 MMDD 뿐이고 연도는 머리글 '판정일자 : YYYY-…' 의 시작일에서 온다(webapp 파서).
  → 한 조회 구간이 해를 넘기면 안 된다. 구간은 항상 같은 해 안에서 자른다.
- 결과 그리드는 가상 스크롤일 수 있어 DOM 에 보이는 버튼만 누르면 뒤쪽 행을 놓친다.
  → 데이터셋 행 수 기준으로 한 행씩 화면에 올린 뒤, 그 행과 내용이 같은 줄의 버튼을 누른다.
- 업로드는 평상 컨테이너(xls-uploader)가 아니라 소급 전용 컨테이너로 한다.
  xls-uploader 에 올리면 webapp 이 파일마다 즉시 ETL + 출하리포트 발송 hook 을 돌린다.
- 진행 상황은 운영 저장소(backfill/ekape_manifest.json)에 남겨, 잡이 시간 초과로 끊겨도 이어서 받는다.

env:
  EKAPE_START_DATE / EKAPE_END_DATE   소급 범위 (YYYY-MM-DD). 둘 다 있어야 동작.
  EKAPE_BACKFILL_CHUNK_MONTHS         한 구간의 개월 수 (기본 12 = 연 단위). 사이트가 기간을 제한하면 줄인다.
  EKAPE_BACKFILL_DRY_RUN=true         조회만 하고 화면 구조·행 목록을 로그로 남긴다 (다운로드/업로드 없음).
  EKAPE_BACKFILL_CONTAINER            업로드 컨테이너 (기본 xls-backfill).
  EKAPE_BACKFILL_DOWNLOAD_TIMEOUT     행 1건 다운로드 대기(초, 기본 300).
  EKAPE_BACKFILL_REDO=true            이미 받은 행도 다시 받는다.
"""

import json
import logging
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

import ops_storage
from download_grades import (
    KST,
    capture_diagnostics,
    describe_modals,
    dismiss_all_popups,
    login_ekape,
    navigate_to_pig_delegation,
    resolve_ekape_credentials,
)

logger = logging.getLogger(__name__)

GRID = "grdMndtMngmCowList"
BTN_CELL = 12          # 등급판정결과 버튼
SKIP_CELLS = (12, 13)  # 13 = 기계판정 버튼
MANIFEST_PATH = "backfill/ekape_manifest.json"
LIVE_CONTAINERS = ("xls-uploader", "mainfarm-uploader")

CHUNK_MONTHS = int(os.getenv("EKAPE_BACKFILL_CHUNK_MONTHS", "12"))
DOWNLOAD_TIMEOUT = int(os.getenv("EKAPE_BACKFILL_DOWNLOAD_TIMEOUT", "300"))
SEARCH_TIMEOUT = int(os.getenv("EKAPE_BACKFILL_SEARCH_TIMEOUT", "240"))
SEARCH_URL_PART = "selectMndtMngmPig.do"
BACKFILL_CONTAINER = os.getenv("EKAPE_BACKFILL_CONTAINER", "xls-backfill").strip()
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "./downloads")


def _flag(name):
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def split_chunks(start_s, end_s, months=12):
    """[start, end] 를 해를 넘기지 않는 구간들로 자른다. months 개월 단위(달력 기준)."""
    start = date.fromisoformat(start_s)
    end = date.fromisoformat(end_s)
    if start > end:
        raise ValueError(f"시작일이 종료일보다 늦음: {start_s} > {end_s}")
    months = max(1, min(12, months))
    chunks = []
    cur = start
    while cur <= end:
        # 구간 끝 = cur 가 속한 months 블록의 마지막 날 (1~12월을 months 개씩 묶음)
        block_last_month = ((cur.month - 1) // months + 1) * months
        block_last_month = min(block_last_month, 12)
        if block_last_month == 12:
            last = date(cur.year, 12, 31)
        else:
            last = date(cur.year, block_last_month + 1, 1) - timedelta(days=1)
        last = min(last, end)
        chunks.append((cur.isoformat(), last.isoformat()))
        cur = last + timedelta(days=1)
    return chunks


# ─────────────────────────────────────────────────────────────
# Nexacro 접근 JS. 화살표함수 본문 안에 삽입해서 쓴다.
# DOM id 가 컴포넌트 경로(mainframe.….form.grdMndtMngmCowList)라 그 경로를 따라가 컴포넌트를 얻는다.
# ─────────────────────────────────────────────────────────────
_JS_CTX = r"""
function resolvePath(domId) {
    if (typeof nexacro === 'undefined' || !nexacro.getApplication) return null;
    const segs = domId.split('.');
    let o = nexacro.getApplication().mainframe;
    for (let i = 1; i < segs.length; i++) {
        const k = segs[i];
        let n = null;
        try { n = o[k]; } catch (e) {}
        if (!n) { try { n = o.form && o.form[k]; } catch (e) {} }
        if (!n) { try { n = o.frame && o.frame[k]; } catch (e) {} }
        if (!n) return null;
        o = n;
    }
    return o;
}
function gridEl() {
    const els = [...document.querySelectorAll('[id$=".GRIDNAME"]')];
    const vis = els.filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
    return vis[0] || els[0] || null;
}
function getCtx() {
    const el = gridEl();
    if (!el) return {err: 'no-grid-dom'};
    const grd = resolvePath(el.id);
    if (!grd || !grd.getBindDataset) return {err: 'no-grid-comp', id: el.id};
    const ds = grd.getBindDataset();
    if (!ds) return {err: 'no-dataset', id: el.id};
    return {grd, ds, id: el.id};
}
function norm(s) { return String(s == null ? '' : s).replace(/\s+/g, ' ').trim(); }
function rowTexts(grd, r) {
    const n = grd.getCellCount('body');
    const out = [];
    for (let c = 0; c < n; c++) {
        if (SKIPCELLS.includes(c)) { out.push(null); continue; }
        let t = '';
        try { t = grd.getCellText(r, c); } catch (e) {}
        out.push(norm(t));
    }
    return out;
}
""".replace("GRIDNAME", GRID).replace("SKIPCELLS", json.dumps(list(SKIP_CELLS)))

_JS_ROW_COUNT = "() => {" + _JS_CTX + """
    const c = getCtx(); if (c.err) return {err: c.err};
    return {rows: c.ds.getRowCount()};
}"""

# 화면 구조 조사 (dry-run): 그리드 머리글/바인딩, 데이터셋 컬럼, 조회 폼의 컴포넌트와 현재 값
_JS_DESCRIBE = "() => {" + _JS_CTX + """
    const c = getCtx(); if (c.err) return c;
    const {grd, ds, id} = c;
    const out = {gridId: id, dataset: ds.name || ds.id, rows: ds.getRowCount(), cols: [], head: [], body: []};
    for (let i = 0; i < ds.getColCount(); i++) out.cols.push(ds.getColID(i));
    const nh = grd.getCellCount('head'), nb = grd.getCellCount('body');
    for (let i = 0; i < nh; i++) out.head.push(norm(grd.getCellProperty('head', i, 'text')));
    for (let i = 0; i < nb; i++) out.body.push(
        norm(grd.getCellProperty('body', i, 'text')) + ' [' + norm(grd.getCellProperty('body', i, 'displaytype')) + ']');
    const bands = new Set();
    document.querySelectorAll('[id*=".GRIDNAME.body.gridrow_"]').forEach(e => {
        const m = e.id.match(/gridrow_(\\d+)/); if (m) bands.add(m[1]); });
    out.renderedBands = bands.size;

    // 조회 폼: 그리드 경로에서 가장 바깥 win…form 을 찾아 컴포넌트를 훑는다
    const segs = id.split('.');
    let formPath = null;
    for (let i = 0; i < segs.length; i++) {
        if (/^win/i.test(segs[i]) && segs[i + 1] === 'form') { formPath = segs.slice(0, i + 2).join('.'); break; }
    }
    const comps = [];
    function dump(form, prefix, depth) {
        if (!form || !form.components || depth > 5 || comps.length > 400) return;
        const n = form.components.length;
        for (let i = 0; i < n; i++) {
            const cp = form.components[i]; if (!cp) continue;
            const nm = prefix + (cp.name || cp.id);
            const type = cp._type_name || '';
            if (!/Grid/i.test(type)) {
                let v = '', t = '';
                try { if (cp.value !== undefined && cp.value !== null) v = String(cp.value); } catch (e) {}
                try { if (cp.text !== undefined && cp.text !== null) t = norm(cp.text); } catch (e) {}
                if (/Static|Button|Combo|Calendar|Edit|Radio|CheckBox|Tab|Div/i.test(type))
                    comps.push(nm + ' <' + type + '>' + (v ? ' value=' + v.slice(0, 40) : '') + (t ? ' text=' + t.slice(0, 40) : ''));
            }
            if (/Tab$/i.test(type) && cp.tabpages) {
                for (let j = 0; j < cp.tabpages.length; j++) {
                    const tp = cp.tabpages[j];
                    comps.push(nm + '.' + (tp.name || tp.id) + ' <Tabpage> text=' + norm(tp.text) + (cp.tabindex === j ? ' (선택됨)' : ''));
                    dump(tp.form, nm + '.' + (tp.name || tp.id) + '.', depth + 1);
                }
            } else if (cp.form && cp.form.components) {
                dump(cp.form, nm + '.', depth + 1);
            }
        }
    }
    try { if (formPath) dump(resolvePath(formPath), '', 0); } catch (e) { out.compsErr = String(e && e.message); }
    out.formPath = formPath;
    out.comps = comps;
    return out;
}""".replace("GRIDNAME", GRID)

# 행 목록 (dry-run / 대조용): 화면에 보이는 글자 + 데이터셋 원본 값
_JS_ROWS = "([from, to]) => {" + _JS_CTX + """
    const c = getCtx(); if (c.err) return {err: c.err};
    const {grd, ds} = c;
    const rows = [];
    const n = Math.min(ds.getRowCount(), to);
    for (let r = from; r < n; r++) {
        const raw = {};
        for (let i = 0; i < ds.getColCount(); i++) {
            const k = ds.getColID(i); const v = ds.getColumn(r, k);
            if (v !== undefined && v !== null && String(v) !== '') raw[k] = String(v).slice(0, 60);
        }
        rows.push({texts: rowTexts(grd, r), raw});
    }
    return {rows};
}"""

_JS_SCROLL_TO = "(r) => {" + _JS_CTX + """
    const c = getCtx(); if (c.err) return {err: c.err};
    if (r >= c.ds.getRowCount()) return {err: 'row-oob'};
    c.ds.set_rowposition(r);
    return {ok: true, texts: rowTexts(c.grd, r)};
}"""

# 화면에 그려진 줄(band) 중 r 번째 데이터 행과 모든 칸 글자가 같은 줄을 찾는다
_JS_FIND_BAND = "(r) => {" + _JS_CTX + """
    const c = getCtx(); if (c.err) return {band: -1, err: c.err};
    const want = rowTexts(c.grd, r);
    const bands = new Set();
    document.querySelectorAll('[id*=".GRIDNAME.body.gridrow_"]').forEach(e => {
        const m = e.id.match(/\\.gridrow_(\\d+)/); if (m) bands.add(parseInt(m[1])); });
    function cellText(b, ci) {
        const suffix = '.GRIDNAME.body.gridrow_' + b + '.cell_' + b + '_' + ci;
        const el = document.querySelector('[id$="' + suffix + '"]');
        return el ? norm(el.textContent) : null;
    }
    let best = {band: -1, same: -1, total: 0};
    for (const b of [...bands].sort((x, y) => x - y)) {
        let same = 0, total = 0, missing = 0;
        for (let ci = 0; ci < want.length; ci++) {
            if (want[ci] === null) continue;
            const t = cellText(b, ci);
            if (t === null) { missing++; continue; }
            total++;
            if (t === want[ci]) same++;
        }
        if (total > 0 && same === total && missing === 0) return {band: b, same, total, exact: true};
        if (same > best.same) best = {band: b, same, total, missing};
    }
    return {band: -1, best, bands: bands.size};
}""".replace("GRIDNAME", GRID)


def set_range_and_search(page, start_date, end_date):
    """판정기간 시작/종료일을 넣고 조회. 입력값이 그대로 들어갔는지 확인한다."""
    dismiss_all_popups(page)
    ok = True
    for label, selector, val in (
        ("시작일", 'input[id*="divCalFromTo"][id*="calFrom"][id$=":input"]', start_date),
        ("종료일", 'input[id*="divCalFromTo"][id*="calTo"][id$=":input"]', end_date),
    ):
        try:
            inp = None
            for cand in page.query_selector_all(selector):
                box = cand.bounding_box()
                if box and box["width"] > 0 and box["height"] > 0:
                    inp = cand
                    break
            if not inp:
                logger.error(f"  판정기간 {label} 입력칸 없음")
                return False
            inp.click(force=True)
            time.sleep(0.3)
            page.keyboard.press("Control+a")
            time.sleep(0.2)
            page.keyboard.type(val, delay=50)
            time.sleep(0.3)
            page.keyboard.press("Tab")
            time.sleep(0.6)
            now = inp.input_value()
            if now != val:
                logger.error(f"  판정기간 {label} 값 불일치: 기대={val}, 실제={now}")
                ok = False
            else:
                logger.info(f"  판정기간 {label} = {now}")
        except Exception as e:
            logger.error(f"  판정기간 {label} 설정 실패: {str(e)[:200]}")
            ok = False
    if not ok:
        return False

    try:
        btn = None
        for cand in page.query_selector_all('div[id*="tabFar"][id*="btnSearch"]'):
            box = cand.bounding_box()
            if box and box["width"] > 0 and box["height"] > 0:
                btn = cand
                break
        if btn is None:
            btn = page.get_by_text("조회", exact=True).first
        # 연 단위 조회는 서버 응답이 14~85초 걸린다(2026-12-12 실측). 정해진 시간만 기다리면 이전 조회 결과를
        # 읽게 되므로, 조회 요청(selectMndtMngmPig.do)의 응답이 올 때까지 기다린다.
        with page.expect_response(lambda r: SEARCH_URL_PART in r.url, timeout=SEARCH_TIMEOUT * 1000) as resp_info:
            btn.click(force=True)
        logger.info(f"  조회 응답 HTTP {resp_info.value.status}")
    except Exception as e:
        logger.error(f"조회 실패(응답 없음): {str(e)[:200]}")
        return False
    return True


def wait_rows_stable(page, min_wait=2, max_wait=30):
    """조회 후 행 수가 3초 동안 변하지 않을 때까지 기다린다. 행 수(-1=그리드 못 찾음)."""
    time.sleep(min_wait)
    last = None
    stable_since = time.time()
    end = time.time() + max_wait
    while time.time() < end:
        res = page.evaluate(_JS_ROW_COUNT)
        n = res.get("rows", -1) if isinstance(res, dict) else -1
        if n != last:
            last = n
            stable_since = time.time()
        elif time.time() - stable_since >= 3:
            break
        time.sleep(1)
    return last if last is not None else -1


def xls_summary(path):
    """받은 파일의 출하자명·판정일자 머리글과 월별 행 수. 읽지 못하면 {'error': …}."""
    try:
        import xlrd
        sh = xlrd.open_workbook(path).sheet_by_index(0)
        info = {"nrows": sh.nrows}
        for r in range(min(6, sh.nrows)):
            for c in range(sh.ncols):
                v = str(sh.cell_value(r, c)).strip()
                if v.startswith("출하자명"):
                    info["shipper"] = v.split(":", 1)[-1].strip()
                elif v.startswith("판정일자 :") or v.startswith("판정일자:"):
                    info["period"] = v.split(":", 1)[-1].strip()
        months = {}
        data = 0
        for r in range(6, sh.nrows):
            seq = str(sh.cell_value(r, 0)).strip()
            mmdd = str(sh.cell_value(r, 2)).strip().split(".")[0].zfill(4)
            if not seq or not mmdd.isdigit():
                continue
            data += 1
            months[mmdd[:2]] = months.get(mmdd[:2], 0) + 1
        info["data_rows"] = data
        info["months"] = dict(sorted(months.items()))
        return info
    except Exception as e:
        return {"error": str(e)[:200], "size": os.path.getsize(path) if os.path.exists(path) else None}


class _Uploader:
    """소급 전용 컨테이너 업로드 (없으면 만든다)."""

    def __init__(self, container):
        from azure.storage.filedatalake import DataLakeServiceClient
        conn = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "").strip()
        if not conn:
            raise RuntimeError("AZURE_STORAGE_CONNECTION_STRING 미설정")
        self.fs = DataLakeServiceClient.from_connection_string(conn).get_file_system_client(container)
        if not self.fs.exists():
            self.fs.create_file_system()
            logger.info(f"[backfill] 컨테이너 생성: {container}")

    def upload(self, local_path, name):
        with open(local_path, "rb") as f:
            data = f.read()
        self.fs.get_file_client(name).upload_data(data, overwrite=True)
        return len(data)


def _download_row(page, row_idx, save_dir, dialogs):
    """row_idx 행을 화면에 올리고 등급판정결과 버튼을 눌러 파일을 받는다.

    Returns: (status, path|None, detail)  status = ok | no_button | no_band | no_file | error
    """
    res = page.evaluate(_JS_SCROLL_TO, row_idx)
    if not isinstance(res, dict) or not res.get("ok"):
        return "error", None, f"scroll:{res}"

    band = -1
    info = {}
    for _ in range(8):
        time.sleep(0.5)  # 스크롤 정착 대기
        info = page.evaluate(_JS_FIND_BAND, row_idx) or {}
        band = info.get("band", -1)
        if isinstance(band, int) and band >= 0:
            break
    if band < 0:
        return "no_band", None, f"{info}"

    btn = page.query_selector(
        f'div[id*="{GRID}.body"][id$="gridrow_{band}.cell_{band}_{BTN_CELL}.cellbutton"]')
    if not btn:
        return "no_button", None, f"band={band}"
    try:
        btn.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    box = btn.bounding_box()
    if not box or box["width"] <= 0 or box["height"] <= 0:
        return "no_button", None, f"band={band} 버튼 안 보임"

    got = []
    handler = lambda d: got.append(d)  # noqa: E731
    page.on("download", handler)
    n_dialogs = len(dialogs)
    try:
        btn.click(force=True)
        end = time.time() + DOWNLOAD_TIMEOUT
        while time.time() < end and not got:
            # 자료가 없으면 파일 대신 안내창이 뜬다 → 더 기다리지 않는다
            if len(dialogs) > n_dialogs:
                time.sleep(1.5)
                if not got:
                    return "no_file", None, f"안내창: {dialogs[-1][:120]}"
            page.wait_for_timeout(500)
        if not got:
            modals = describe_modals(page)
            if modals:
                dismiss_all_popups(page)
            return "no_file", None, f"{DOWNLOAD_TIMEOUT}초 내 파일 없음, 모달={modals}"
        dl = got[0]
        path = os.path.join(save_dir, f"row{row_idx:04d}_{dl.suggested_filename or 'grade.xls'}")
        dl.save_as(path)
        return "ok", path, f"band={band}"
    except Exception as e:
        return "error", None, str(e)[:200]
    finally:
        page.remove_listener("download", handler)


def run_backfill(remaining_sec=None):
    """소급 실행. remaining_sec: 남은 실행 예산(초)을 돌려주는 함수 (없으면 제한 없음).

    Returns dict: {status, chunks: [...], downloaded, uploaded, failed, pending}
    """
    start_s = os.getenv("EKAPE_START_DATE", "").strip()
    end_s = os.getenv("EKAPE_END_DATE", "").strip()
    dry_run = _flag("EKAPE_BACKFILL_DRY_RUN")
    redo = _flag("EKAPE_BACKFILL_REDO")
    chunks = split_chunks(start_s, end_s, CHUNK_MONTHS)
    logger.info(f"=== 위임현황 소급 시작: {start_s} ~ {end_s}, 구간 {len(chunks)}개"
                f"{' (dry-run)' if dry_run else ''} → 컨테이너 {BACKFILL_CONTAINER} ===")

    summary = {"status": "ok", "chunks": [], "downloaded": 0, "uploaded": 0, "failed": 0, "pending": 0}

    if not dry_run and BACKFILL_CONTAINER in LIVE_CONTAINERS and not _flag("EKAPE_BACKFILL_ALLOW_LIVE"):
        summary["status"] = "refused"
        logger.error(f"소급 파일을 평상 컨테이너({BACKFILL_CONTAINER})에 올리면 webapp 이 파일마다 즉시 ETL·발송 hook 을 "
                     "돌린다. EKAPE_BACKFILL_CONTAINER 를 바꾸거나 EKAPE_BACKFILL_ALLOW_LIVE=true 로 명시할 것.")
        return summary

    ekape_id, ekape_pw, cred_err = resolve_ekape_credentials()
    if cred_err:
        summary["status"] = "config_missing"
        logger.error(cred_err)
        return summary

    manifest = ops_storage.read_json(MANIFEST_PATH, default={}) or {}
    uploader = None if dry_run else _Uploader(BACKFILL_CONTAINER)
    base_dir = Path(DOWNLOAD_DIR) / "backfill"
    base_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=os.getenv("HEADLESS", "false").lower() == "true",
            args=["--no-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1080", "--start-maximized"],
        )
        context = browser.new_context(viewport={"width": 1920, "height": 1080}, accept_downloads=True)
        page = context.new_page()
        dialogs = []
        page.on("dialog", lambda d: dialogs.append(d.message or ""))
        try:
            if not login_ekape(page, ekape_id, ekape_pw):
                summary["status"] = "login_failed"
                return summary
            nav_ok, nav_detail = navigate_to_pig_delegation(page)
            if not nav_ok:
                summary["status"] = "nav_failed"
                logger.error(nav_detail)
                return summary

            described = False
            for (cs, ce) in chunks:
                key = f"{cs}~{ce}"
                entry = manifest.setdefault(key, {"rows": {}})
                if remaining_sec and remaining_sec() < 240:
                    logger.warning(f"[{key}] 실행 예산 부족 — 다음 실행으로")
                    summary["pending"] += 1
                    continue

                logger.info(f"[{key}] 조회")
                n_dialogs = len(dialogs)
                if not set_range_and_search(page, cs, ce):
                    summary["failed"] += 1
                    summary["status"] = "partial"
                    logger.error(f"[{key}] 조회 실패 / " + capture_diagnostics(page, f"backfill_search_{cs}"))
                    continue
                row_count = wait_rows_stable(page)
                new_dialogs = dialogs[n_dialogs:]
                modals = describe_modals(page)
                logger.info(f"[{key}] 조회 결과 {row_count}행, 안내창={new_dialogs}, 모달={modals}")
                if modals:
                    dismiss_all_popups(page)
                entry.update({"row_count": row_count, "dialogs": new_dialogs,
                              "searched_at": datetime.now(KST).isoformat()})

                if dry_run and not described:
                    described = True
                    desc = page.evaluate(_JS_DESCRIBE)
                    comps = desc.pop("comps", []) if isinstance(desc, dict) else []
                    logger.info(f"[화면] {json.dumps(desc, ensure_ascii=False)}")
                    for line in comps:
                        logger.info(f"[화면] comp {line}")

                if row_count is None or row_count < 0:
                    summary["failed"] += 1
                    summary["status"] = "partial"
                    logger.error(f"[{key}] 그리드 못 찾음 / " + capture_diagnostics(page, f"backfill_grid_{cs}"))
                    continue

                listing = page.evaluate(_JS_ROWS, [0, row_count]) if row_count else {"rows": []}
                rows = listing.get("rows", []) if isinstance(listing, dict) else []
                chunk_info = {"chunk": key, "rows": row_count, "ok": 0, "skipped": 0, "failed": 0}

                if dry_run:
                    for i, r in enumerate(rows):
                        logger.info(f"[{key}] 행{i}: {json.dumps(r, ensure_ascii=False)}")
                    summary["chunks"].append(chunk_info)
                    continue

                chunk_dir = base_dir / key.replace("~", "_")
                chunk_dir.mkdir(parents=True, exist_ok=True)
                seen = {}
                got_farms = {}  # (위임자, 농가일련번호, 집계 두수) → 받은 행 번호
                for i, r in enumerate(rows):
                    raw = r.get("raw") or {}
                    # 집계 두수까지 같아야 같은 파일로 본다 (같은 위임자라도 두수가 다르면 내용이 다르다)
                    farm_key = (raw.get("korName"), raw.get("addressNo"), raw.get("totCnt"))
                    # 이어받기 키 = 위임번호. 화면 글자 전체를 쓰면 안 된다 — 파일을 받으면 조회수 칸이 바뀐다.
                    sig = raw.get("attorneyNo") or "|".join(t or "" for t in r.get("texts", []))
                    seen[sig] = seen.get(sig, 0) + 1
                    if seen[sig] > 1:
                        sig = f"{sig}#{seen[sig]}"  # 같은 내용의 행이 둘 이상이면 구분
                    done = entry["rows"].get(sig)
                    if done and done.get("status") in ("ok", "duplicate") and not redo:
                        chunk_info["skipped"] += 1
                        if done.get("status") == "ok":
                            got_farms[farm_key] = done.get("row", i)
                        continue
                    if farm_key in got_farms and all(farm_key):
                        # 한 위임자에 위임이 여러 건이면 행마다 같은 파일이 내려온다 → 한 번만 받는다
                        entry["rows"][sig] = {"status": "duplicate", "row": i, "raw": raw,
                                              "detail": f"행{got_farms[farm_key]}와 같은 위임자·농가"}
                        chunk_info["skipped"] += 1
                        logger.info(f"[{key}] 행{i} 건너뜀: 행{got_farms[farm_key]}와 같은 위임자·농가")
                        continue
                    if remaining_sec and remaining_sec() < DOWNLOAD_TIMEOUT + 60:
                        logger.warning(f"[{key}] 실행 예산 부족 — 행 {i}부터 다음 실행으로")
                        summary["pending"] += 1
                        break

                    status, path, detail = _download_row(page, i, str(chunk_dir), dialogs)
                    rec = {"status": status, "row": i, "raw": r.get("raw"), "detail": detail,
                           "at": datetime.now(KST).isoformat()}
                    if status == "ok":
                        xs = xls_summary(path)
                        rec["xls"] = xs
                        shipper = xs.get("shipper")
                        # 다른 행의 파일을 받았는지 확인: 파일의 출하자명이 이 행 글자 안에 있어야 한다
                        if shipper and not any(shipper in (t or "") for t in r.get("texts", [])):
                            rec["status"] = status = "mismatch"
                            logger.error(f"[{key}] 행{i} 파일 출하자({shipper})가 행 내용과 다름 — 업로드 안 함")
                        else:
                            name = (f"bf{cs.replace('-', '')}-{ce.replace('-', '')}_{i:04d}_"
                                    f"{datetime.now(KST):%Y%m%d%H%M%S}.xls")
                            try:
                                rec["size"] = uploader.upload(path, name)
                                rec["file"] = name
                                summary["uploaded"] += 1
                            except Exception as e:
                                rec["status"] = status = "upload_failed"
                                rec["detail"] = str(e)[:200]
                        summary["downloaded"] += 1
                    if status == "ok":
                        got_farms[farm_key] = i
                        chunk_info["ok"] += 1
                        logger.info(f"[{key}] 행{i}/{row_count} OK {rec.get('file')} "
                                    f"({rec.get('size')}B, {json.dumps(rec.get('xls'), ensure_ascii=False)})")
                    else:
                        chunk_info["failed"] += 1
                        summary["failed"] += 1
                        summary["status"] = "partial"
                        logger.warning(f"[{key}] 행{i}/{row_count} {status}: {detail} / {r.get('texts')}")
                    entry["rows"][sig] = rec
                    ops_storage.write_json(MANIFEST_PATH, manifest)

                ops_storage.write_json(MANIFEST_PATH, manifest)
                logger.info(f"[{key}] 구간 완료: {chunk_info}")
                summary["chunks"].append(chunk_info)
        except Exception as e:
            summary["status"] = "error"
            logger.error(f"소급 중 예외: {str(e)[:300]}")
            try:
                logger.error(capture_diagnostics(page, "backfill_error"))
            except Exception:
                pass
        finally:
            try:
                context.close()
                browser.close()
            except Exception:
                pass

    if summary["pending"] and summary["status"] == "ok":
        summary["status"] = "incomplete"
    logger.info(f"=== 위임현황 소급 종료: {json.dumps(summary, ensure_ascii=False)} ===")
    return summary
