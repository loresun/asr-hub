import sys
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "src"))

import config  # noqa: E402
import db      # noqa: E402


@pytest.fixture
async def fresh_db(tmp_path, monkeypatch):
    """每个用例一份独立的任务库 + 独立的临时音频目录，跑完即弃。"""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "asr.db")
    monkeypatch.setattr(config, "MEDIA_DIR", tmp_path / "media")
    await db.close_pool()
    await db.init_pool()
    await db.init_db()
    try:
        yield db
    finally:
        await db.close_pool()


@pytest.fixture
def consumer_db(tmp_path):
    """造一个"调用方项目"的 SQLite —— 结构照着 podcast-hub / xhs-hub 的样子来。"""
    import sqlite3

    path = tmp_path / "consumer.db"
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE episodes (
            id INTEGER PRIMARY KEY,
            title TEXT,
            raw_transcript TEXT,
            polished_text TEXT,
            transcript_chars INTEGER DEFAULT 0,
            asr_status TEXT DEFAULT 'pending',
            asr_provider TEXT,
            asr_error TEXT
        )
    """)
    conn.executemany("INSERT INTO episodes (id, title) VALUES (?, ?)",
                     [(1, "第一集"), (2, "第二集")])
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def target_payload(consumer_db):
    return {
        "name": "consumer",
        "db_path": str(consumer_db),
        "table": "episodes",
        "key_column": "id",
        "raw_column": "raw_transcript",
        "polished_column": "polished_text",
        "chars_column": "transcript_chars",
        "status_column": "asr_status",
        "status_done": "done",
        "status_failed": "failed",
        "provider_column": "asr_provider",
        "error_column": "asr_error",
    }
