"""润色切段、后端返回形状兼容、扩展名推断、临时文件清理边界。"""
import os

import config
from services import asr_backend, fetcher, polish_client


def test_split_keeps_every_character():
    text = "。".join(f"第{i}句话" * 30 for i in range(20))
    chunks = polish_client.split_for_polish(text, 500)

    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
    assert "".join(chunks) == text          # 切了不能丢字


def test_split_hard_splits_a_long_sentence():
    text = "没有标点的超长一句" * 200
    chunks = polish_client.split_for_polish(text, 300)

    assert all(len(c) <= 300 for c in chunks)
    assert "".join(chunks) == text


def test_split_short_text_stays_whole():
    assert polish_client.split_for_polish("很短") == ["很短"]
    assert polish_client.split_for_polish("   ") == []


def test_extract_text_handles_backend_shapes():
    """不同 ASR 后端返回形状不一样，都要认。"""
    assert asr_backend._extract_text({"text": " 你好 "}) == "你好"
    assert asr_backend._extract_text(
        {"segments": [{"text": "你"}, {"text": "好"}]}) == "你好"
    assert asr_backend._extract_text({"text": "", "segments": []}) == ""
    assert asr_backend._extract_text({"unexpected": 1}) == ""
    assert asr_backend._extract_text(None) == ""


def test_guess_ext():
    assert fetcher.guess_ext("https://x/a.m4a?token=1") == ".m4a"
    assert fetcher.guess_ext("https://x/a", "audio/mpeg") == ".mp3"
    assert fetcher.guess_ext("https://x/a", "audio/x-m4a; charset=utf-8") == ".m4a"
    assert fetcher.guess_ext("https://x/nothing") == ".mp3"     # 兜底


def test_cleanup_never_touches_caller_files(tmp_path, monkeypatch):
    """调用方用 path 指过来的文件是别人的，绝不能删。"""
    monkeypatch.setattr(config, "MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(config, "KEEP_AUDIO", False)
    caller_file = tmp_path / "theirs.mp3"
    caller_file.write_bytes(b"x")

    fetcher.cleanup({"source_kind": "path"}, str(caller_file))

    assert caller_file.exists()


def test_cleanup_removes_our_downloads(tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(config, "MEDIA_DIR", media)
    monkeypatch.setattr(config, "KEEP_AUDIO", False)
    ours = media / "1.mp3"
    ours.write_bytes(b"x")

    fetcher.cleanup({"source_kind": "url"}, str(ours))

    assert not ours.exists()


def test_cleanup_respects_keep_audio(tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(config, "MEDIA_DIR", media)
    monkeypatch.setattr(config, "KEEP_AUDIO", True)
    ours = media / "1.mp3"
    ours.write_bytes(b"x")

    fetcher.cleanup({"source_kind": "url"}, str(ours))

    assert ours.exists()


def test_cleanup_wont_delete_outside_media_dir(tmp_path, monkeypatch):
    """双保险：即便状态标成 url，也只删 media 目录里的东西。"""
    monkeypatch.setattr(config, "MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(config, "KEEP_AUDIO", False)
    (tmp_path / "media").mkdir()
    outsider = tmp_path / "elsewhere.mp3"
    outsider.write_bytes(b"x")

    fetcher.cleanup({"source_kind": "url"}, str(outsider))

    assert outsider.exists()


def test_strip_chatter_removes_model_label():
    """模型爱在开头顶一行「# 润色后的文稿」，那不是内容。"""
    assert polish_client.strip_chatter("# 润色后的文稿\n\n正文开始") == "正文开始"
    assert polish_client.strip_chatter("## 整理后的稿件：\n正文") == "正文"
    assert polish_client.strip_chatter("  # 转写结果 \n\n第一句") == "第一句"


def test_strip_chatter_keeps_real_headings():
    """内容里正常的小标题不能误伤。"""
    assert polish_client.strip_chatter("# 第一章 开场\n\n正文") == "# 第一章 开场\n\n正文"
    assert polish_client.strip_chatter("正文没有标题") == "正文没有标题"
    assert polish_client.strip_chatter("") == ""
