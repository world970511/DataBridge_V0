"""
DataBridge worker 진입점 — 파일 감시와 배치 스케줄러를 실행하는 상주 프로세스.

Streamlit은 브라우저가 처음 접속할 때에야 스크립트를 실행하므로, 접속 여부와 무관하게
동작해야 하는 작업을 UI와 분리하여 이 프로세스에서 실행합니다.

실행 순서:
1. PostgreSQL, ChromaDB 연결 확인 → 실패 시 종료 (Docker가 재시작)
2. 배치 스케줄러 시작
3. 파일 감시 시작 후 기존 파일 스캔
4. SIGTERM/SIGINT를 받을 때까지 대기

실행:
    python -m app.main
"""

import logging
import signal
import sys
import threading

from config.settings import get_settings
from db.connection import check_connection as check_db
from db.runtime_schema import ensure_runtime_schema
from jobs import scheduler
from privacy.store import sync_all
from rag.embedder import check_chroma_connection
from watcher.file_watcher import start_watcher
from watcher.initial_scan import initial_scan

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("databridge.worker")


def startup_checks():
    """
    필수 서비스 연결을 확인하고 누락된 테이블을 생성.

    PostgreSQL 또는 ChromaDB 연결 실패 시 sys.exit(1)로 종료합니다.
    Ollama는 카탈로그 설명 보강에만 쓰이므로 확인하느라 스케줄러 시작을 늦추지 않습니다.
    """
    if not check_db():
        logger.error("PostgreSQL connection failed!")
        sys.exit(1)
    ensure_runtime_schema()
    sync_all()  # 기존 테이블의 개인정보 검사 및 조회 권한 부여

    if not check_chroma_connection():
        logger.error("ChromaDB connection failed!")
        sys.exit(1)


def main():
    """worker를 기동하고 종료 신호를 받을 때까지 대기."""
    shutdown = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: shutdown.set())

    logger.info("=== DataBridge worker startup ===")
    startup_checks()

    watch_dir = get_settings().watcher.watch_dir
    scheduler.start()
    observer = start_watcher(watch_dir=watch_dir, blocking=False)
    # 파일이 많으면 스캔이 오래 걸리므로 종료 신호를 받을 수 있도록 별도 스레드에서 실행
    threading.Thread(
        target=initial_scan, args=(watch_dir,), name="initial-scan", daemon=True
    ).start()

    logger.info("=== DataBridge worker is running ===")
    shutdown.wait()

    logger.info("Shutting down...")
    observer.stop()
    scheduler.stop()


if __name__ == "__main__":
    main()
