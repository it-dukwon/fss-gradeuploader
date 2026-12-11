"""실패한 대상일 추적 — 다음 실행 때 자동 소급 재시도용.

저장 위치: ops_storage(ADLS 운영 컨테이너, 로컬은 ./state) 의 state/failed_dates_<kind>.json
  - kind: "ekape"(위탁) / "mainfarm"(본장). 두 잡이 같은 시각에 돌기 때문에 파일을 분리해 쓰기 경합을 피한다.
  - Container Apps Job 은 실행마다 파일시스템이 초기화되므로 반드시 영속 저장소에 둔다.
형식:
    {
      "YYYY-MM-DD": {
        "first_failed_at": ISO8601,
        "last_attempted_at": ISO8601,
        "attempts": int,
        "last_error": str
      }
    }

포기 룰: first_failed_at 기준 GIVE_UP_AFTER_DAYS(기본 14일) 경과 시 목록에서 제거 + 경고.
(2026-12 장애처럼 원인이 6일 넘게 지속돼도 회복 후 소급되도록 7일 → 14일로 늘림)
"""

import logging
import os
from datetime import datetime, timezone, timedelta

import ops_storage

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
GIVE_UP_AFTER_DAYS = int(os.getenv("FAILED_DATES_GIVE_UP_DAYS", "14"))


def _path(kind):
    return f"state/failed_dates_{kind}.json"


def _load(kind):
    data = ops_storage.read_json(_path(kind), default={})
    return data if isinstance(data, dict) else {}


def _save(kind, data):
    ops_storage.write_json(_path(kind), data)


def record(kind, target_date, error_message):
    """실패 날짜 추가/업데이트."""
    data = _load(kind)
    now = datetime.now(KST).isoformat()
    entry = data.get(target_date) or {"first_failed_at": now, "attempts": 0}
    entry["last_attempted_at"] = now
    entry["attempts"] = entry.get("attempts", 0) + 1
    entry["last_error"] = (str(error_message)[:500] if error_message else "")
    data[target_date] = entry
    _save(kind, data)
    logger.info(f"[failed_dates:{kind}] 기록: {target_date} (attempts={entry['attempts']})")


def clear(kind, target_date):
    """성공한 날짜를 목록에서 제거."""
    data = _load(kind)
    if target_date in data:
        del data[target_date]
        _save(kind, data)
        logger.info(f"[failed_dates:{kind}] 성공으로 제거: {target_date}")


def pending_for_retry(kind, exclude_date):
    """소급 재시도 대상 (오래된 날짜부터 정렬). 포기 기한 경과분은 제거."""
    data = _load(kind)
    now = datetime.now(KST)
    cutoff = now - timedelta(days=GIVE_UP_AFTER_DAYS)

    eligible = []
    expired = []
    for date_str, info in list(data.items()):
        if date_str == exclude_date:
            continue
        try:
            first = datetime.fromisoformat(info.get("first_failed_at", ""))
        except ValueError:
            first = now
        if first < cutoff:
            expired.append(date_str)
        else:
            eligible.append(date_str)

    if expired:
        for d in expired:
            logger.warning(
                f"[failed_dates:{kind}] {GIVE_UP_AFTER_DAYS}일 경과 포기: {d} (info={data[d]})"
            )
            del data[d]
        _save(kind, data)

    return sorted(eligible)
