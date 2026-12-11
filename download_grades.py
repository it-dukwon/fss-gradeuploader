"""
축산물원패스 등급판정결과 자동 다운로드 스크립트
- fastLogin.jsp 페이지에서 거래증명통합으로 로그인
- 돼지도체위임현황 메뉴에서 어제 날짜 등급판정결과 엑셀 다운로드
"""

import os
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("ekape_download.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# ===== 설정 =====
EKAPE_LOGIN_URL = "https://www.ekape.or.kr/kapecp/ui/kapecp/fastLogin.jsp"
EKAPE_MAIN_URL = "https://www.ekape.or.kr/kapecp/ui/kapecp/index.html"
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "./downloads")

# 다운로드 결과 상태 코드
STATUS_OK = "ok"                  # 정상 다운로드
STATUS_NO_DATA = "no_data"        # 조회 결과가 0건 (정상 케이스)
STATUS_CONFIG_MISSING = "config_missing"  # 계정정보 누락
STATUS_LOGIN_FAILED = "login_failed"      # 로그인 실패
STATUS_NAV_FAILED = "nav_failed"          # 메뉴 이동 실패
STATUS_SEARCH_FAILED = "search_failed"    # 조회 실패
STATUS_ERROR = "error"                    # 기타 예외

# Nexacro 요소 ID (끝 부분으로 매칭)
NEXACRO_ID_INPUT = 'input[id$="edtUserId:input"]'
NEXACRO_PW_INPUT = 'input[id$="edtPswrd:input"]'
NEXACRO_LOGIN_BTN = 'div[id$="btnLogin"]'
NEXACRO_TRADE_TAB = 'div[id$="btnLoginType01"]'


# 실행 환경이 UTC(컨테이너)여도 항상 KST 기준으로 대상일을 판단한다.
KST = timezone(timedelta(hours=9))

# 대상일 결정 컷오프(KST 시). 이 시각 '이전' 실행은 어제, '이후'는 오늘로 본다.
# 하루 3회(08/18/22 KST) 기준: 08시(새벽) → 어제 도축분, 18·22시(저녁) → 당일 도축분.
TARGET_DATE_CUTOFF_HOUR = int(os.getenv("TARGET_DATE_CUTOFF_HOUR", "12"))


def get_target_date_str():
    """대상 날짜를 반환.

    - TARGET_DATE 환경변수가 있으면 그대로 사용 (수동 백필).
    - 없으면 KST 현재 시각 기준으로 판단:
        컷오프 시각(기본 12시) 이전 실행 → 어제, 이후 → 오늘.
    """
    target = os.getenv("TARGET_DATE", "").strip()
    if target:
        logger.info(f"TARGET_DATE 환경변수 사용: {target}")
        return target
    now_kst = datetime.now(KST)
    if now_kst.hour < TARGET_DATE_CUTOFF_HOUR:
        d = now_kst - timedelta(days=1)
        when = "어제"
    else:
        d = now_kst
        when = "오늘"
    date_str = d.strftime("%Y-%m-%d")
    logger.info(f"대상일 산정: KST {now_kst:%Y-%m-%d %H:%M} "
                f"(컷오프 {TARGET_DATE_CUTOFF_HOUR}시) → {when}({date_str})")
    return date_str


def ensure_download_dir():
    """다운로드 폴더를 날짜별로 생성"""
    today_str = datetime.now().strftime("%Y%m%d")
    download_path = Path(DOWNLOAD_DIR) / today_str
    download_path.mkdir(parents=True, exist_ok=True)
    return str(download_path.resolve())


# Nexacro 모달 DOM 구조 (2026-12-11 CPHE103 로 실측):
#   div#nexacontainer.nexamodaloverlay (z-index 1000002, 전체화면)   ← 오버레이가 '부모'
#     └ div#mainframe.VFrameSet.frameTop.CPHE103.ChildFrame (z auto)  ← 모달 창은 그 '자식'
# 따라서 모달 창 = 보이는 .nexamodaloverlay 의 보이는 자식들.
# ※ 오버레이를 CSS 로 숨기면 모달 창도 같이 안 보이게 될 뿐 Nexacro 모달 상태는 그대로다 → 버튼을 실제로 눌러야 닫힌다.
_JS_MODAL_FRAMES = r"""
  const vis = el => { const s = getComputedStyle(el); const r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const frames = [...document.querySelectorAll('.nexamodaloverlay')].filter(vis)
    .flatMap(ov => [...ov.children].filter(vis));
"""

# 열린 Nexacro 모달 목록 (진단용)
_JS_DESCRIBE_MODALS = r"""() => {""" + _JS_MODAL_FRAMES + r"""
  return frames.slice(0, 5).map(el => ({
    id: el.id,
    text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 400),
  }));
}"""

# 모달 안에서만 누르는 버튼 문구 (우선순위 순: '오늘 하루 보지 않기' 체크 → 닫기/확인)
MODAL_BUTTON_LABELS = (
    "오늘 하루 보지 않기", "오늘하루 보지않기", "오늘 하루 열지 않기", "하루 동안 보지 않기",
    "다음에 변경하기", "닫기", "확인", "X", "×",
)

# 모달 폼 내부에서 문구가 정확히 일치하는 요소의 id 를 찾는다 (라벨 우선순위 순).
_JS_MODAL_BUTTON_IDS = r"""(labels) => {""" + _JS_MODAL_FRAMES + r"""
  const ids = [];
  for (const label of labels) {
    for (const m of frames) {
      for (const el of m.querySelectorAll('[id]')) {
        if (vis(el) && (el.innerText || '').trim() === label && !ids.includes(el.id)) { ids.push(el.id); break; }
      }
    }
  }
  return ids;
}"""


def describe_modals(page):
    """현재 떠 있는 Nexacro 모달 [{id, text}] (없으면 []). 실패해도 []."""
    try:
        return page.evaluate(_JS_DESCRIBE_MODALS) or []
    except Exception as e:
        logger.warning(f"모달 조회 실패: {str(e)[:120]}")
        return []


def _click_modal_buttons(page):
    """떠 있는 모달 안의 닫기/확인류 버튼을 실제 마우스 클릭으로 누른다. 누른 수 반환."""
    try:
        ids = page.evaluate(_JS_MODAL_BUTTON_IDS, list(MODAL_BUTTON_LABELS)) or []
    except Exception:
        return 0
    clicked = 0
    for el_id in ids:
        try:
            el = page.locator(f'[id="{el_id}"]').first
            label = (el.inner_text(timeout=1000) or "").strip()
            el.click(force=True, timeout=2000)
            logger.info(f"  모달 버튼 클릭: '{label}' ({el_id})")
            clicked += 1
            time.sleep(1)
        except Exception:
            pass
    return clicked


def _short_error(e):
    """Playwright 예외 메시지에서 핵심(첫 줄 + 가로채는 요소 줄)만 추린다."""
    lines = [ln.strip() for ln in str(e).splitlines() if ln.strip()]
    if not lines:
        return repr(e)
    picked = [lines[0]] + [ln for ln in lines[1:] if "intercepts pointer events" in ln][-1:]
    return " | ".join(picked)[:300]


def capture_diagnostics(page, tag):
    """실패 시점 스크린샷 + 모달/화면 텍스트를 운영 저장소(ADLS)에 남기고 요약 문자열을 반환.

    컨테이너 로컬 파일은 실행 종료와 함께 사라지므로 반드시 ops_storage 로 올린다.
    """
    import json
    import ops_storage

    ts = datetime.now(KST).strftime("%Y%m%d_%H%M%S")
    base = f"diagnostics/{ts}_{tag}"
    modals = describe_modals(page)
    logger.error(f"[diag] {tag} — 열린 모달 {len(modals)}개: {modals}")

    shot = None
    try:
        shot = ops_storage.write_bytes(base + ".png", page.screenshot())
    except Exception as e:
        logger.warning(f"[diag] 스크린샷 실패: {str(e)[:120]}")
    try:
        body = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        body = ""
    info = {"tag": tag, "url": page.url, "modals": modals, "body_text": body[:20000]}
    ops_storage.write_bytes(base + ".json", json.dumps(info, ensure_ascii=False, indent=2).encode("utf-8"))
    logger.error(f"[diag] 저장: {shot or '(스크린샷 없음)'} / {base}.json")

    modal_text = "; ".join(m.get("text", "")[:120] for m in modals) or "없음"
    return f"모달: {modal_text} / 진단: {base}.*"


def click_with_recovery(page, get_locator, name, attempts=3, timeout_ms=10000):
    """모달에 막혀도 견디는 클릭.

    매 시도 전 모달을 기록·정리하고, 짧은 타임아웃으로 일반 클릭(가로채기 감지)한다.
    마지막 시도는 force 클릭. 모두 실패하면 진단(스크린샷/모달 텍스트)을 남긴다.
    Returns: (ok, detail) — 실패 시 detail 에 원인/모달 문구/진단 경로.
    """
    last_err = None
    for i in range(attempts):
        modals = describe_modals(page)
        if modals:
            logger.warning(f"[{name}] 클릭 전 모달 감지 ({i + 1}/{attempts}): {modals}")
        dismiss_all_popups(page)
        force = (i == attempts - 1)
        try:
            get_locator().click(timeout=timeout_ms, force=force)
            logger.info(f"[{name}] 클릭 성공 ({i + 1}/{attempts}{', force' if force else ''})")
            return True, None
        except Exception as e:
            last_err = _short_error(e)
            logger.warning(f"[{name}] 클릭 실패 ({i + 1}/{attempts}): {last_err}")
            time.sleep(2)
    detail = capture_diagnostics(page, name)
    return False, f"{name} 클릭 실패: {last_err} / {detail}"


def dismiss_all_popups(page):
    """Nexacro 팝업/모달을 닫기 (DOM 삭제 없이 안전하게)"""
    logger.info("팝업 닫기 시도 중...")
    for attempt in range(3):
        # 모달 안의 닫기/확인/오늘 하루 보지 않기 등을 먼저 실제 클릭으로 처리
        _click_modal_buttons(page)
        try:
            close_btns = page.get_by_text("닫기").all()
            for btn in close_btns:
                try:
                    btn.click(force=True, timeout=2000)
                    logger.info("  '닫기' 버튼 클릭")
                    time.sleep(1)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            page.keyboard.press("Escape")
            time.sleep(1)
        except Exception:
            pass
        try:
            page.evaluate("""() => {
                document.querySelectorAll('.nexamodaloverlay').forEach(el => {
                    el.style.display = 'none';
                });
            }""")
        except Exception:
            pass
    time.sleep(1)


def auto_accept_dialog(dialog):
    """브라우저 네이티브 다이얼로그(alert/confirm) 자동 수락.

    비밀번호 90일 경과 안내가 JS alert로 뜨는 경우 OK를 눌러줘야 진행된다.
    이미 다른 핸들러가 처리한 다이얼로그를 다시 accept하면 예외가 나므로 무시한다.
    """
    try:
        logger.info(f"브라우저 다이얼로그 자동 수락: {dialog.message[:100]}")
        dialog.accept()
    except Exception:
        pass


# 비밀번호 90일 경과 시 로그인 직후 뜨는 비밀번호변경 모달(CPHE103).
# 흐름: 네이티브 alert(90일 안내, auto_accept_dialog가 수락) → CPHE103 모달 → btnCnclt('다음에 변경하기')
# ID에 점(.)이 있어 #id 셀렉터는 못 쓰지만 [id$="..."] 속성 매칭은 문제 없다.
NEXACRO_PW_CHANGE_POPUP = 'div[id*="CPHE103"]'
NEXACRO_PW_LATER_BTN = 'div[id$="CPHE103.form.btnCnclt"]'  # '다음에 변경하기'
# btnCnclt ID가 바뀌었을 때를 위한 문구 폴백
PW_CHANGE_LATER_LABELS = ("다음에 변경하기", "나중에 변경하기", "다음에 변경", "나중에 변경")


def handle_password_expiry_popups(page, first_wait_ms=1500):
    """비밀번호 90일 이상 미변경 시 로그인 직후 뜨는 팝업 처리.

    1단계 네이티브 alert는 login_ekape에서 등록한 auto_accept_dialog가 수락하고,
    여기서는 2단계 Nexacro 비밀번호변경 모달(CPHE103)을 '다음에 변경하기'로 닫는다.
    모달은 alert 수락 후 뒤늦게 렌더링되므로 is_visible(즉시 반환)이 아니라
    wait_for로 실제 대기해야 한다. first_wait_ms는 첫 탐색 대기시간(ms).
    팝업이 없으면 first_wait_ms만 기다리고 빠져나간다. 처리한 팝업 수를 반환.
    """
    handled = 0
    for i in range(3):
        # 1) 확정 셀렉터: CPHE103 모달의 '다음에 변경하기'(btnCnclt)
        try:
            btn = page.locator(NEXACRO_PW_LATER_BTN).first
            btn.wait_for(state="visible", timeout=first_wait_ms if i == 0 else 1500)
            btn.click(force=True, timeout=3000)
            logger.info("비밀번호 변경 모달(CPHE103) → '다음에 변경하기'(btnCnclt) 클릭")
            handled += 1
            time.sleep(2)
            continue
        except PlaywrightTimeout:
            pass  # 모달 없음 — 아래 폴백 확인으로
        except Exception as e:
            logger.warning(f"btnCnclt 클릭 실패: {str(e)[:100]}")

        # 2) 모달은 떠 있는데 btnCnclt를 못 잡은 경우 → 문구로 폴백
        popup_visible = False
        try:
            popup_visible = page.locator(NEXACRO_PW_CHANGE_POPUP).first.is_visible(timeout=700)
        except Exception:
            pass
        if popup_visible:
            clicked = False
            for label in PW_CHANGE_LATER_LABELS:
                try:
                    b = page.get_by_text(label).first
                    if b.is_visible(timeout=700):
                        b.click(force=True, timeout=3000)
                        logger.info(f"비밀번호 변경 모달 → '{label}' 클릭 (문구 폴백)")
                        handled += 1
                        clicked = True
                        time.sleep(2)
                        break
                except Exception:
                    pass
            if clicked:
                continue
            logger.warning("CPHE103 모달 감지했으나 버튼 미발견 — dismiss_all_popups로 정리 시도")
            dismiss_all_popups(page)
            handled += 1
            continue

        break  # 처리할 팝업 없음

    if handled:
        logger.info(f"비밀번호 만료 관련 팝업 {handled}건 처리 완료")
    return handled


def resolve_ekape_credentials():
    """축산물원패스 계정정보 조회.

    우선순위:
        1. KEY_VAULT_URL 설정 시 → Azure Key Vault에서 조회 (Managed Identity 인증)
        2. 그 외 → EKAPE_ID / EKAPE_PW 환경변수

    Returns:
        (ekape_id, ekape_pw, error_message)
    """
    # 1) 명시적 EKAPE_ID/EKAPE_PW 환경변수가 있으면 우선 사용 (로컬 개발/테스트).
    #    운영 컨테이너는 이 값을 안 넣으므로 아래 Key Vault 경로로 떨어진다(동작 불변).
    _eid = os.getenv("EKAPE_ID", "").strip()
    _epw = os.getenv("EKAPE_PW", "").strip()
    if _eid and _epw:
        logger.info("계정정보 로드: 환경변수 (EKAPE_ID/EKAPE_PW)")
        return _eid, _epw, None

    vault_url = os.getenv("KEY_VAULT_URL", "").strip()
    if vault_url:
        try:
            from azure.identity import DefaultAzureCredential
            from azure.keyvault.secrets import SecretClient

            id_secret = os.getenv("EKAPE_ID_SECRET_NAME", "EKAPE-ID")
            pw_secret = os.getenv("EKAPE_PW_SECRET_NAME", "EKAPE-PW")

            client = SecretClient(vault_url=vault_url, credential=DefaultAzureCredential())
            ekape_id = client.get_secret(id_secret).value
            ekape_pw = client.get_secret(pw_secret).value
            logger.info(f"계정정보 로드: Key Vault ({vault_url}, {id_secret}/{pw_secret})")
            return ekape_id, ekape_pw, None
        except Exception as e:
            err = f"Key Vault에서 계정정보 조회 실패: {e}"
            logger.error(err)
            return None, None, err

    ekape_id = os.getenv("EKAPE_ID", "").strip()
    ekape_pw = os.getenv("EKAPE_PW", "").strip()
    if ekape_id and ekape_pw:
        logger.info("계정정보 로드: 환경변수 (.env)")
        return ekape_id, ekape_pw, None

    return None, None, "EKAPE_ID/EKAPE_PW 환경변수가 없고 KEY_VAULT_URL도 설정되지 않았습니다."


def login_ekape(page, ekape_id, ekape_pw):
    """축산물원패스 로그인 (거래증명통합) - fastLogin.jsp 사용"""
    logger.info("축산물원패스 로그인 시작...")
    # 비밀번호 90일 경과 안내가 네이티브 alert로 뜰 수 있어 자동 수락 핸들러를 등록한다.
    page.on("dialog", auto_accept_dialog)
    # networkidle은 Nexacro의 keep-alive/백그라운드 요청 때문에 간헐적으로 60s 내 idle에
    # 도달하지 못해 goto 타임아웃이 났다(2026-05-30, 06-07 실패). 문서만 뜨면 충분하므로
    # domcontentloaded로 전환한다. 일시적 지연 대비 재시도는 main.py의 잡 단위(5분 간격)에서 처리.
    page.goto(EKAPE_LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    time.sleep(3)

    try:
        logout_btn = page.get_by_text("로그아웃")
        if logout_btn.is_visible(timeout=3000):
            logger.info("이미 로그인 되어 있습니다.")
            return True
    except Exception:
        pass

    try:
        trade_tab = page.locator(NEXACRO_TRADE_TAB).first
        if trade_tab.is_visible(timeout=3000):
            trade_tab.click()
            time.sleep(1)
            logger.info("거래증명통합 탭 선택")
    except Exception:
        logger.info("거래증명통합 탭이 이미 선택되어 있거나 찾을 수 없음")

    try:
        id_input = page.locator(NEXACRO_ID_INPUT)
        id_input.wait_for(state="visible", timeout=10000)
        id_input.click()
        id_input.fill(ekape_id)
        logger.info("아이디 입력 완료")
    except Exception as e:
        logger.error(f"아이디 입력 실패: {e}")
        return False

    try:
        pw_input = page.locator(NEXACRO_PW_INPUT)
        pw_input.wait_for(state="visible", timeout=5000)
        pw_input.click()
        pw_input.fill(ekape_pw)
        logger.info("비밀번호 입력 완료")
    except Exception as e:
        logger.error(f"비밀번호 입력 실패: {e}")
        return False

    time.sleep(1)

    try:
        login_btn = page.locator(NEXACRO_LOGIN_BTN).first
        login_btn.click()
        logger.info("로그인 버튼 클릭")
    except Exception as e:
        logger.error(f"로그인 버튼 클릭 실패: {e}")
        return False

    time.sleep(10)

    # 비밀번호 90일 경과 시: alert 수락 직후 CPHE103 모달이 뒤늦게 뜨므로 넉넉히 대기
    handle_password_expiry_popups(page, first_wait_ms=5000)

    logged_in = False
    for attempt in range(3):
        try:
            logout_btn = page.get_by_text("로그아웃")
            if logout_btn.is_visible(timeout=5000):
                logger.info("로그인 성공!")
                logged_in = True
                break
        except Exception:
            pass

        current_url = page.url
        if "index.html" in current_url and "fastLogin" not in current_url:
            logger.info(f"로그인 성공! (URL 확인)")
            logged_in = True
            break

        try:
            id_input = page.locator(NEXACRO_ID_INPUT)
            if not id_input.is_visible(timeout=2000):
                logger.info("로그인 성공! (로그인 폼 사라짐)")
                logged_in = True
                break
        except Exception:
            pass

        # 팝업이 늦게 떠서 로그인 확인을 가리는 경우 대비, 재시도 전에 한 번 더 처리
        handle_password_expiry_popups(page)

        logger.info(f"로그인 확인 대기 중... ({attempt + 1}/3)")
        time.sleep(5)

    if not logged_in and "fastLogin" not in page.url:
        logger.info("로그인 성공으로 간주 (로그인 페이지 아님)")
        logged_in = True

    if logged_in:
        # 성공 판정 이후에도 모달이 남아 있으면 메뉴 클릭을 막으므로 마지막으로 정리
        handle_password_expiry_popups(page)
        return True

    logger.error("로그인 실패!")
    return False


def navigate_to_pig_delegation(page):
    """돼지도체위임현황 메뉴로 이동.

    2026-12-04~10: 로그인 직후 정체불명 Nexacro 모달이 상단메뉴 클릭을 가로채 매 실행 nav_failed.
    → 클릭 전 모달 기록/정리 + 재시도, 최종 실패 시 스크린샷·모달 텍스트를 ADLS 에 남긴다.
    Returns: (ok, detail)
    """
    logger.info("돼지도체위임현황 메뉴로 이동 중...")

    ok, detail = click_with_recovery(
        page, lambda: page.get_by_text("등급판정결과", exact=True).first, "menu_등급판정결과")
    if not ok:
        logger.error(detail)
        return False, detail
    time.sleep(2)

    ok, detail = click_with_recovery(
        page, lambda: page.get_by_text("돼지도체위임현황", exact=True).first, "submenu_돼지도체위임현황")
    if not ok:
        logger.error(detail)
        return False, detail
    time.sleep(5)

    dismiss_all_popups(page)
    return True, None


def set_date_and_search(page, target_date):
    """판정기간을 어제 날짜로 설정하고 조회 (정확한 Nexacro 셀렉터 사용)"""
    logger.info(f"판정기간을 {target_date}로 설정 중...")

    dismiss_all_popups(page)
    time.sleep(1)

    date_selectors = [
        ('시작일', 'input[id*="divCalFromTo"][id*="calFrom"][id$=":input"]'),
        ('종료일', 'input[id*="divCalFromTo"][id*="calTo"][id$=":input"]'),
    ]

    for label, selector in date_selectors:
        try:
            inp = page.query_selector(selector)
            if not inp:
                logger.warning(f"  판정기간 {label} 필드를 찾을 수 없습니다: {selector}")
                continue

            old_val = inp.input_value()
            logger.info(f"  판정기간 {label} 현재값: {old_val}")

            inp.click(force=True)
            time.sleep(0.3)
            page.keyboard.press("Control+a")
            time.sleep(0.2)
            page.keyboard.type(target_date, delay=50)
            time.sleep(0.3)
            page.keyboard.press("Tab")
            time.sleep(0.5)

            new_val = inp.input_value()
            if new_val == target_date:
                logger.info(f"  판정기간 {label} 설정 완료: {old_val} -> {new_val}")
            else:
                logger.warning(f"  판정기간 {label} 값 불일치: 기대={target_date}, 실제={new_val}")
        except Exception as e:
            logger.warning(f"  판정기간 {label} 설정 실패: {e}")

    time.sleep(1)

    try:
        search_btn = page.query_selector('div[id*="tabFar"][id*="btnSearch"]')
        if not search_btn:
            search_btn = page.get_by_text("조회", exact=True).first
        search_btn.click(force=True)
        time.sleep(7)
        logger.info("조회 버튼 클릭, 결과 로딩 대기 중...")
    except Exception as e:
        logger.error(f"조회 버튼 클릭 실패: {e}")
        return False

    return True


def download_all_grade_results(page, download_path):
    """모든 행의 등급판정결과를 다운로드 (cell_X_12 = 등급판정결과, cell_X_13 = 기계판정)"""
    logger.info("등급판정결과 다운로드 시작...")

    dismiss_all_popups(page)

    downloaded_files = []

    grade_buttons = page.query_selector_all(
        'div[id*="grdMndtMngmCowList.body"][id$="_12.cellbutton"]'
    )
    logger.info(f"등급판정결과 다운로드 버튼(cell_X_12) {len(grade_buttons)}개 발견")

    visible_buttons = []
    for btn in grade_buttons:
        try:
            box = btn.bounding_box()
            if box and box["width"] > 0 and box["height"] > 0:
                visible_buttons.append(btn)
        except Exception:
            continue

    logger.info(f"보이는 등급판정결과 다운로드 버튼 {len(visible_buttons)}개")

    if len(visible_buttons) == 0:
        logger.warning("다운로드 버튼이 없습니다. 조회 결과를 확인하세요.")
        return []

    for idx, btn in enumerate(visible_buttons):
        try:
            logger.info(f"  [{idx + 1}/{len(visible_buttons)}] 다운로드 중...")

            btn.scroll_into_view_if_needed()
            time.sleep(0.5)

            with page.expect_download(timeout=30000) as download_info:
                btn.click(force=True)

            download = download_info.value
            filename = download.suggested_filename or f"grade_result_{idx + 1}.xls"
            save_path = os.path.join(download_path, filename)

            base, ext = os.path.splitext(save_path)
            counter = 1
            while os.path.exists(save_path):
                save_path = f"{base}_{counter}{ext}"
                counter += 1

            download.save_as(save_path)
            downloaded_files.append(save_path)
            logger.info(f"  -> 저장 완료: {save_path}")

            time.sleep(2)

        except PlaywrightTimeout:
            logger.warning(f"  [{idx + 1}] 다운로드 타임아웃 - 데이터가 없을 수 있습니다")
        except Exception as e:
            logger.error(f"  [{idx + 1}] 다운로드 실패: {e}")

    logger.info(f"총 {len(downloaded_files)}개 파일 다운로드 완료")
    return downloaded_files


def run_download():
    """메인 다운로드 실행 함수

    Returns:
        dict: {"files": [...], "status": STATUS_*, "error": str | None}
    """
    ekape_id, ekape_pw, cred_err = resolve_ekape_credentials()
    if cred_err:
        return {"files": [], "status": STATUS_CONFIG_MISSING, "error": cred_err}

    yesterday = get_target_date_str()
    download_path = ensure_download_dir()
    logger.info(f"=== 등급판정결과 다운로드 시작 (대상 날짜: {yesterday}) ===")
    logger.info(f"다운로드 경로: {download_path}")

    with sync_playwright() as p:
        # EKAPE 는 Nexacro 기반 — headless 크로미움에서는 조회 결과 그리드(다운로드 버튼)가
        # 렌더되지 않아 항상 0건으로 잡힌다(2026-06-14 Container Apps 이관 후 회귀, 06-13 까진 VM headed 정상).
        # 따라서 항상 headed 로 실행하고, 컨테이너에서는 Dockerfile 의 xvfb-run(가상 디스플레이)로 구동한다.
        # HEADLESS=true 를 명시한 경우에만 headless (로컬 디버깅용 탈출구).
        force_headless = os.getenv("HEADLESS", "false").lower() == "true"
        browser = p.chromium.launch(
            headless=force_headless,
            # 컨테이너(root)에서 headed 크로미움 기동 필수 플래그.
            # 미지정 시 sandbox 초기화/공유메모리(/dev/shm) 문제로 launch 단계에서 hang/크래시.
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--window-size=1920,1080",
                "--start-maximized",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1920, "height": 1080},
            accept_downloads=True,
        )
        page = context.new_page()

        try:
            if not login_ekape(page, ekape_id, ekape_pw):
                logger.error("로그인 실패! 프로세스를 종료합니다.")
                return {"files": [], "status": STATUS_LOGIN_FAILED, "error": "축산물원패스 로그인 실패"}

            nav_ok, nav_detail = navigate_to_pig_delegation(page)
            if not nav_ok:
                logger.error("메뉴 이동 실패! 프로세스를 종료합니다.")
                return {"files": [], "status": STATUS_NAV_FAILED,
                        "error": f"돼지도체위임현황 메뉴 이동 실패 — {nav_detail}"}

            if not set_date_and_search(page, yesterday):
                logger.error("조회 실패! 프로세스를 종료합니다.")
                return {"files": [], "status": STATUS_SEARCH_FAILED, "error": "판정기간 조회 실패"}

            downloaded = download_all_grade_results(page, download_path)
            status = STATUS_OK if downloaded else STATUS_NO_DATA
            return {"files": downloaded, "status": status, "error": None}

        except Exception as e:
            logger.error(f"예상치 못한 오류: {e}")
            detail = ""
            try:
                detail = " / " + capture_diagnostics(page, "ekape_error")
            except Exception:
                pass
            return {"files": [], "status": STATUS_ERROR, "error": f"{_short_error(e)}{detail}"}

        finally:
            browser.close()
            logger.info("브라우저 종료")


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()

    result = run_download()
    downloaded_files = result["files"]

    if downloaded_files:
        logger.info(f"\n=== 다운로드 완료 ===")
        for f in downloaded_files:
            logger.info(f"  - {f}")
    else:
        logger.warning(f"다운로드된 파일이 없습니다. (status={result['status']}, error={result['error']})")
