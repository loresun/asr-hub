"""任务管线：状态机、幂等、续跑、失败回流、自愈。"""
import sqlite3

import config
import db
from services import pipeline, sinks, worker


class _FakeASR:
    def __init__(self, text="转写出来的文字"):
        self.text = text
        self.calls = 0

    async def __call__(self, path, **kwargs):
        self.calls += 1
        return {"text": self.text, "provider": "coli", "raw": {}}


async def _job(**fields):
    fields.setdefault("source_kind", "path")
    fields.setdefault("source_ref", "/tmp/whatever.mp3")
    return await db.create_job(**fields)


def _consumer_row(path, rid=1):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM episodes WHERE id = ?", (rid,)).fetchone())
    conn.close()
    return row


async def _patch_happy_path(monkeypatch, tmp_path, text="转写出来的文字"):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"fake-audio")

    async def fake_resolve(job):
        return str(audio)

    fake_asr = _FakeASR(text)

    async def fake_polish(raw, **kwargs):
        return raw + "（已润色）"

    monkeypatch.setattr(pipeline.fetcher, "resolve", fake_resolve)
    monkeypatch.setattr(pipeline.asr_backend, "transcribe", fake_asr)
    monkeypatch.setattr(pipeline.polish_client, "polish", fake_polish)
    return fake_asr


async def test_transcribe_releases_slot_before_polish(fresh_db, monkeypatch, tmp_path):
    """转写完立刻落 raw + polish_pending，不在 ASR 泳道里等润色。"""
    await _patch_happy_path(monkeypatch, tmp_path)
    job_id = await _job(title="t")

    result = await pipeline.process_job(job_id)

    assert result["status"] == "polish_pending"
    job = await db.get_job(job_id)
    assert job["status"] == "polish_pending"
    assert job["raw_text"] == "转写出来的文字"
    assert job["polished_text"] is None


async def test_polish_lane_finishes_the_job(fresh_db, monkeypatch, tmp_path):
    await _patch_happy_path(monkeypatch, tmp_path)
    job_id = await _job(title="t")
    await pipeline.process_job(job_id)

    result = await pipeline.process_job(job_id)      # 第二遍走润色续跑

    assert result["status"] == "done"
    job = await db.get_job(job_id)
    assert job["polished_text"] == "转写出来的文字（已润色）"
    assert job["polished_chars"] == len(job["polished_text"])


async def test_resume_skips_fetch_and_asr(fresh_db, monkeypatch, tmp_path):
    """已有 raw 的任务重跑时不该再下载、再转写。"""
    await _patch_happy_path(monkeypatch, tmp_path)
    job_id = await _job(title="t")
    await pipeline.process_job(job_id)

    async def boom(*args, **kwargs):
        raise AssertionError("不该再取音频 / 再转写")

    monkeypatch.setattr(pipeline.fetcher, "resolve", boom)
    monkeypatch.setattr(pipeline.asr_backend, "transcribe", boom)

    assert (await pipeline.process_job(job_id))["status"] == "done"


async def test_polish_failure_keeps_raw(fresh_db, monkeypatch, tmp_path):
    """润色/入库炸了回到 polish_pending 等下一轮，绝不丢转写结果。"""
    await _patch_happy_path(monkeypatch, tmp_path)
    job_id = await _job(title="t")
    await pipeline.process_job(job_id)

    async def failing_save(*args, **kwargs):
        raise RuntimeError("写库炸了")

    monkeypatch.setattr(pipeline.db, "save_result", failing_save)

    result = await pipeline.process_job(job_id)

    assert result["status"] == "polish_pending"
    job = await db.get_job(job_id)
    assert job["raw_text"] == "转写出来的文字"


async def test_empty_transcript_is_skipped(fresh_db, monkeypatch, tmp_path):
    await _patch_happy_path(monkeypatch, tmp_path, text="   ")
    job_id = await _job(title="纯音乐")

    result = await pipeline.process_job(job_id)

    assert result["status"] == "skipped"
    assert (await db.get_job(job_id))["status"] == "skipped"


async def test_max_attempts_stops_retry_loop(fresh_db, monkeypatch, tmp_path):
    async def always_fail(job):
        raise RuntimeError("下载失败")

    monkeypatch.setattr(pipeline.fetcher, "resolve", always_fail)
    job_id = await _job(title="t")

    for _ in range(config.MAX_ATTEMPTS):
        await pipeline.process_job(job_id)
    result = await pipeline.process_job(job_id)

    assert result["reason"] == "max_attempts"
    assert (await db.get_job(job_id))["status"] == "failed"


# ==================== 回流 ====================

async def test_result_lands_in_consumer_db(fresh_db, monkeypatch, tmp_path,
                                           target_payload, consumer_db):
    """端到端：任务跑完，结果落进调用方项目的那一行。"""
    await _patch_happy_path(monkeypatch, tmp_path)
    await db.upsert_target(**sinks.validate_target(target_payload))
    job_id = await _job(title="t", sink_kind="sqlite", target_name="consumer",
                        target_key="1")

    await pipeline.process_job(job_id)      # 转写
    await pipeline.process_job(job_id)      # 润色 + 回流

    row = _consumer_row(consumer_db)
    assert row["raw_transcript"] == "转写出来的文字"
    assert row["polished_text"] == "转写出来的文字（已润色）"
    assert row["asr_status"] == "done"
    assert row["asr_provider"] == "coli"
    assert (await db.get_job(job_id))["sink_error"] is None


async def test_failure_is_reported_back(fresh_db, monkeypatch, target_payload,
                                        consumer_db):
    """任务失败也要回一笔，免得调用方那行永远悬在处理中。"""
    async def always_fail(job):
        raise RuntimeError("音频 404")

    monkeypatch.setattr(pipeline.fetcher, "resolve", always_fail)
    await db.upsert_target(**sinks.validate_target(target_payload))
    job_id = await _job(sink_kind="sqlite", target_name="consumer", target_key="2")

    await pipeline.process_job(job_id)

    row = _consumer_row(consumer_db, 2)
    assert row["asr_status"] == "failed"
    assert "404" in (row["asr_error"] or "")


async def test_bad_target_key_is_surfaced(fresh_db, monkeypatch, tmp_path,
                                          target_payload):
    """主键没命中不能静默成功 —— 要在任务上留下 sink_error。"""
    await _patch_happy_path(monkeypatch, tmp_path)
    await db.upsert_target(**sinks.validate_target(target_payload))
    job_id = await _job(sink_kind="sqlite", target_name="consumer", target_key="999")

    await pipeline.process_job(job_id)
    await pipeline.process_job(job_id)

    job = await db.get_job(job_id)
    assert job["status"] == "done"            # 转写本身是成功的
    assert "没有命中" in (job["sink_error"] or "")


async def test_disabled_target_is_not_written(fresh_db, monkeypatch, tmp_path,
                                              target_payload, consumer_db):
    await _patch_happy_path(monkeypatch, tmp_path)
    target = sinks.validate_target(target_payload)
    target["enabled"] = 0
    await db.upsert_target(**target)
    job_id = await _job(sink_kind="sqlite", target_name="consumer", target_key="1")

    await pipeline.process_job(job_id)
    await pipeline.process_job(job_id)

    assert _consumer_row(consumer_db)["raw_transcript"] is None
    assert "停用" in ((await db.get_job(job_id))["sink_error"] or "")


# ==================== 队列 ====================

async def test_external_id_dedupes_active_jobs(fresh_db):
    first = await _job(external_id="ep-1")
    found = await db.find_active_by_external_id("ep-1")
    assert found and int(found["id"]) == first

    # 结束之后就不再算"活着的"，可以再提一次
    await db.update_job(first, status="done")
    assert await db.find_active_by_external_id("ep-1") is None


async def test_asr_lane_skips_jobs_awaiting_polish_only(fresh_db):
    """转写泳道只拉真欠转写的；有 raw 的交给润色泳道，免得慢润色饿死转写。"""
    needs_asr = await _job(title="欠转写")
    has_raw = await _job(title="只欠润色")
    await db.execute("UPDATE asr_jobs SET raw_text = 'x' WHERE id = ?", (has_raw,))

    batch = await db.claim_batch("queued", 50, exclude_with_raw=True)

    assert [int(r["id"]) for r in batch] == [needs_asr]


async def test_priority_wins_then_fifo(fresh_db):
    low = await _job(title="普通")
    high = await _job(title="加急", priority=10)
    low2 = await _job(title="普通2")

    batch = await db.claim_batch("queued", 50)

    assert [int(r["id"]) for r in batch] == [high, low, low2]


async def test_reaper_reclaims_stuck_jobs(fresh_db):
    job_id = await _job(title="卡住的")
    await db.update_job(job_id, status="transcribing")
    await db.execute(
        "UPDATE asr_jobs SET updated_at = datetime('now','localtime','-3 hours') "
        "WHERE id = ?", (job_id,))

    result = await worker.reap_once()

    assert result["reclaimed"] == 1
    assert (await db.get_job(job_id))["status"] == "queued"
