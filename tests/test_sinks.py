"""回写：校验、自检、写成功/失败、主键没命中。

这几条是这个项目最该被测住的地方 —— 它要往别人的库里写东西。
"""
import sqlite3

import pytest

from services import sinks


def _row(path, rid=1):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM episodes WHERE id = ?", (rid,)).fetchone())
    conn.close()
    return row


# ==================== 校验 ====================

def test_validate_accepts_normal_config(target_payload):
    target = sinks.validate_target(target_payload)
    assert target["table"] == "episodes"
    assert target["raw_column"] == "raw_transcript"
    assert target["enabled"] == 1


@pytest.mark.parametrize("field,bad", [
    ("table", "episodes; DROP TABLE episodes"),
    ("table", "episodes--"),
    ("key_column", "id) OR 1=1 --"),
    ("raw_column", "raw transcript"),
    ("polished_column", "1bad"),
])
def test_validate_rejects_sql_injection_shapes(target_payload, field, bad):
    """表名列名要拼进 SQL，必须卡死在标识符白名单上。"""
    target_payload[field] = bad
    with pytest.raises(sinks.TargetError):
        sinks.validate_target(target_payload)


def test_validate_rejects_missing_db_file(target_payload):
    target_payload["db_path"] = "/tmp/definitely-not-here-12345.db"
    with pytest.raises(sinks.TargetError, match="不存在"):
        sinks.validate_target(target_payload)


def test_validate_requires_somewhere_to_write(target_payload):
    target_payload["raw_column"] = ""
    target_payload["polished_column"] = ""
    with pytest.raises(sinks.TargetError, match="至少要给一个"):
        sinks.validate_target(target_payload)


def test_validate_rejects_bad_name(target_payload):
    target_payload["name"] = "有中文的名字"
    with pytest.raises(sinks.TargetError):
        sinks.validate_target(target_payload)


# ==================== 自检 ====================

async def test_probe_reports_table_and_columns(target_payload):
    probe = await sinks.probe_target(sinks.validate_target(target_payload))
    assert probe["ok"] is True
    assert probe["rows"] == 2
    assert "raw_transcript" in probe["writable_columns"]


async def test_probe_rejects_missing_table(target_payload):
    target = sinks.validate_target(target_payload)
    target["table"] = "not_there"
    with pytest.raises(sinks.TargetError, match="表不存在"):
        await sinks.probe_target(target)


async def test_probe_names_the_missing_column(target_payload):
    """配错列名要当场说清是哪一列，别等跑任务才炸。"""
    target = sinks.validate_target(target_payload)
    target["polished_column"] = "no_such_column"
    with pytest.raises(sinks.TargetError, match="no_such_column"):
        await sinks.probe_target(target)


# ==================== 真写 ====================

async def test_write_success_fills_the_row(target_payload, consumer_db):
    target = sinks.validate_target(target_payload)

    rows = await sinks.write_success(target, 1, raw_text="原始稿",
                                     polished_text="润色稿", provider="coli")

    assert rows == 1
    row = _row(consumer_db)
    assert row["raw_transcript"] == "原始稿"
    assert row["polished_text"] == "润色稿"
    assert row["transcript_chars"] == len("润色稿")
    assert row["asr_status"] == "done"
    assert row["asr_provider"] == "coli"
    assert row["asr_error"] is None
    # 只动声明过的列，别的行不受影响
    assert row["title"] == "第一集"
    assert _row(consumer_db, 2)["asr_status"] == "pending"


async def test_write_failure_marks_the_row(target_payload, consumer_db):
    target = sinks.validate_target(target_payload)

    rows = await sinks.write_failure(target, 2, "音频下载 404")

    assert rows == 1
    row = _row(consumer_db, 2)
    assert row["asr_status"] == "failed"
    assert row["asr_error"] == "音频下载 404"
    assert row["raw_transcript"] is None      # 失败不该往正文列里写东西


async def test_write_missing_key_touches_nothing(target_payload, consumer_db):
    """主键给错了要能看出来（返回 0 行），不能静默成功。"""
    target = sinks.validate_target(target_payload)

    rows = await sinks.write_success(target, 999, raw_text="x", polished_text="y")

    assert rows == 0
    assert _row(consumer_db)["raw_transcript"] is None


async def test_write_only_declared_columns(target_payload, consumer_db):
    """没声明的列一个都不碰。"""
    target = sinks.validate_target({**target_payload, "status_column": "",
                                    "provider_column": "", "chars_column": ""})

    await sinks.write_success(target, 1, raw_text="a", polished_text="b",
                              provider="coli")

    row = _row(consumer_db)
    assert row["polished_text"] == "b"
    assert row["asr_status"] == "pending"     # 没声明状态列 → 保持原样
    assert row["asr_provider"] is None
    assert row["transcript_chars"] == 0
