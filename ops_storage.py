"""운영용 영속 저장소 (ADLS) — 실패 날짜 상태파일 + 진단 아티팩트(스크린샷/팝업 텍스트).

Container Apps Job 은 실행마다 파일시스템이 초기화되므로 로컬 state/ 에 둔 값은 다음 실행에 남지 않는다.
이미 쓰고 있는 AZURE_STORAGE_CONNECTION_STRING 계정에 운영 전용 파일시스템(OPS_CONTAINER)을 두고 저장한다.

- 업로드용 컨테이너(xls-uploader / mainfarm-uploader)와 반드시 분리한다: webapp 이 그 컨테이너의 파일을
  등급 엑셀로 처리하므로 png/json 을 섞으면 안 된다.
- 연결 문자열이 없으면(로컬 개발) 로컬 디렉터리(OPS_LOCAL_DIR, 기본 ./state)로 폴백한다.
- 모든 함수는 실패해도 예외를 올리지 않는다(메인 잡에 영향 없음). 성공 여부/경로만 돌려준다.
"""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

OPS_CONTAINER = os.getenv("OPS_CONTAINER", "fss-crawler-ops")
OPS_LOCAL_DIR = Path(os.getenv("OPS_LOCAL_DIR", "state"))

_fs_client = None


def _filesystem():
    """ADLS 파일시스템 클라이언트 (없으면 생성). 연결 문자열이 없으면 None."""
    global _fs_client
    if _fs_client is not None:
        return _fs_client
    conn = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "").strip()
    if not conn:
        return None
    from azure.storage.filedatalake import DataLakeServiceClient

    fs = DataLakeServiceClient.from_connection_string(conn).get_file_system_client(OPS_CONTAINER)
    if not fs.exists():
        fs.create_file_system()
        logger.info(f"[ops] 파일시스템 생성: {OPS_CONTAINER}")
    _fs_client = fs
    return fs


def _local(path):
    p = OPS_LOCAL_DIR / path
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def read_json(path, default=None):
    """path 의 JSON 을 읽는다. 없거나 읽기 실패면 default."""
    try:
        fs = _filesystem()
        if fs is None:
            p = _local(path)
            return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default
        fc = fs.get_file_client(path)
        if not fc.exists():
            return default
        return json.loads(fc.download_file().readall().decode("utf-8"))
    except Exception as e:
        logger.warning(f"[ops] {path} 읽기 실패 (기본값 사용): {e}")
        return default


def write_bytes(path, data):
    """path 에 바이트를 덮어쓴다. 저장 위치 문자열(실패 시 None)을 반환."""
    try:
        fs = _filesystem()
        if fs is None:
            p = _local(path)
            p.write_bytes(data)
            return str(p)
        fs.get_file_client(path).upload_data(data, overwrite=True)
        return f"{OPS_CONTAINER}/{path}"
    except Exception as e:
        logger.warning(f"[ops] {path} 저장 실패: {e}")
        return None


def write_json(path, obj):
    data = json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return write_bytes(path, data)
