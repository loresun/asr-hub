---
title: asr-hub — 通用 ASR 任务服务 设计
date: 2026-07-29
port: 8314
status: implemented
tags: [ASR, 队列, SQLite, 回写, 润色]
---

# asr-hub（:8314）设计

一个**谁都能直接拿去用**的 ASR 任务服务：丢一个音视频进来，它负责排队、下载、转写、
润色，然后把结果**写回你自己项目的 SQLite**（或回调你的 webhook，或你自己来取）。

- 服务地址：`http://127.0.0.1:8314`
- pm2 进程名：**`asr-hub`**
- 存储：SQLite（`.data/asr.db`，首次启动自建）+ 临时音频目录（`media/`，用完即删）

## 1. 要解决的问题

手上已经有好几个采集项目（podcast-hub :8309、xhs-hub :8307、…），每个都自己写了一遍
**一模一样的东西**：下载音频 → 调 coli 转写 → 调 gateway 润色 → 双泳道排空 →
落回自己的表 → 失败重试 → 卡死自愈。加一个新采集项目，就要再抄一遍。

而底下的 `coli-asr-service` 只管「一个文件进、一段文本出」，它不该也不想知道
队列、润色、重试、你的表长什么样。

**asr-hub 就是中间缺的那一层**：

```
采集项目 A ─┐                                  ┌─▶ 写回 A 的 SQLite
采集项目 B ─┼─▶ asr-hub :8314 ─┬─▶ coli :8011 ─┼─▶ 写回 B 的 SQLite
任意脚本   ─┘   (队列/重试/     │   (纯转写)     └─▶ webhook / 自己来取
                 润色/回写)     └─▶ gateway :8310 (润色，可关)
```

对外部使用者来说，它是一个**自带队列和网页看板的 ASR 服务**，`pip install` 之后
指一下 coli 地址就能用，不需要懂上面那堆项目。

## 2. 关键设计：结果怎么回到调用方

三种 sink，一个任务可以只挑一种：

| sink | 用途 | 怎么配 |
|---|---|---|
| `none`（默认） | 自己轮询 `GET /api/jobs/{id}` 拿结果 | 不用配 |
| `webhook` | 转写完 POST 一份 JSON 给你 | 提交任务时带 `callback_url` |
| `sqlite` | **直接把 raw / polished 写进你项目的表** | 先注册一个 target，提交时带 `target` + `target_key` |

`sqlite` 这条是重点，因为几个采集项目本来就是「一行记录等着被填转写」的结构。

### target 是预先注册的，不是请求里现给的

一个 target 描述「哪个库的哪张表、哪几列装什么」：

```json
{
  "name": "podcast-hub",
  "db_path": "/path/to/podcast-hub/.data/podcast.db",
  "table": "podcast_episodes",
  "key_column": "id",
  "raw_column": "raw_transcript",
  "polished_column": "polished_text",
  "chars_column": "transcript_chars",
  "status_column": "asr_status",
  "status_done": "done",
  "status_failed": "failed",
  "provider_column": "asr_provider",
  "error_column": "asr_error"
}
```

提交任务时只给 `target: "podcast-hub"` + `target_key: 32384`。

**为什么要预注册**：表名、列名没法用 SQL 参数占位，只能拼进语句。如果允许每次请求
现给表名列名，等于开了一个 SQL 注入口子。预注册把它变成一次性的管理动作，
并且所有标识符按 `^[A-Za-z_][A-Za-z0-9_]*$` 校验、`db_path` 必须是已存在的文件
（不给建新库）。请求里能变的只有 `target_key`，它是参数化绑定的。

### 跨进程写别人的 SQLite 安全吗

安全，前提是对方开了 WAL —— podcast-hub 和 xhs-hub 都开了（`journal_mode=WAL` +
`busy_timeout`）。asr-hub 这边同样开 WAL + `busy_timeout=10000`，写的是单行 UPDATE，
毫秒级，撞锁会自动等。注册 target 时会**实测一次连接 + 校验表和列都存在**，
连不上就不让存，不会等到跑任务才炸。

只写声明过的那几列，不 DELETE、不改结构。

## 3. 任务状态机

```
queued ─▶ fetching ─▶ transcribing ─▶ polish_pending ─▶ polishing ─▶ done
                                  │                              │
                                  └──────────▶ failed ◀──────────┘
                                       skipped（转写为空 / 纯音乐）
```

和 podcast-hub 同一套取舍，原因也一样：

- **转写完立刻落 raw 并置 `polish_pending`，把 ASR 机位还回去。** 下载/转写是机器瓶颈，
  润色是网络等待，混一条泳道会被几个慢润色堵死。
- **润色失败不丢 raw**：回到 `polish_pending` 等下一轮，而不是 `failed`。
- **续跑**：已经有 raw 的任务重跑时跳过下载和转写，直接从润色起。
- **reaper**：卡在中间态超过 N 分钟（默认 30）的打回 `queued`，多为进程重启留下的孤儿。

两条泳道各自的并发独立配（默认 ASR 2 / 润色 6），各自单飞锁。

## 4. 输入的三种给法

| 给法 | 场景 |
|---|---|
| `POST /api/jobs` + `audio_url` | 最常用：给个直链，asr-hub 自己下（带 Chrome UA、断点续传） |
| `POST /api/jobs` + `audio_path` | 文件已经在本机/共享盘上，免上传，大文件友好 |
| `POST /api/jobs/upload`（multipart） | 直接传文件 |

`audio_url` 下载来的临时文件默认转写完即删（`ASR_KEEP_AUDIO=0`）——
asr-hub 是干活的，不是存音频的，音频归调用方管。

## 5. HTTP 接口

| 分组 | 端点 |
|---|---|
| 任务 | `POST /api/jobs`（提交）· `POST /api/jobs/upload`(multipart) · `GET /api/jobs`（列表/筛选）· `GET /api/jobs/{id}` · `GET /api/jobs/{id}/result` · `POST /api/jobs/{id}/retry` · `POST /api/jobs/{id}/cancel` |
| 队列 | `GET /api/queue/stats` · `POST /api/queue/run`（踢一次排空）· `POST /api/queue/reap`（自愈） |
| 回写目标 | `GET/POST /api/targets` · `GET/PATCH/DELETE /api/targets/{name}` · `POST /api/targets/{name}/test`（连通性 + 列存在性自检） |
| 同步转写 | `POST /api/transcribe`（不进队列，等结果，给小文件/调试用） |
| 系统 | `GET /healthz` · `GET /api/system/status` |
| 页面 | `/` 任务看板 · `/job/{id}` 详情 · `/targets` 回写目标 |

提交任务的完整 body：

```json
{
  "audio_url": "https://cdn.example.com/ep.m4a",
  "title": "第 12 期",              // 只为看板好认，可省
  "language": "zh",
  "polish": true,
  "polish_context": "这期聊了播客",  // 给润色模型的上下文，可省
  "platform": "podcast",            // 透传给 coli 分发器做平台加权，可省
  "target": "podcast-hub",          // sqlite sink
  "target_key": 32384,
  "callback_url": "http://127.0.0.1:8309/api/hooks/asr",   // webhook sink
  "external_id": "ep-32384",        // 你自己的幂等键：同一个 external_id 只会有一个活任务
  "priority": 0
}
```

## 6. 外部使用者视角

零配置能跑起来是硬要求：

```bash
pip install -r requirements.txt && python3 run.py
```

- SQLite 自建，不用装数据库。
- **只有一个真依赖：一个 ASR 后端。** 默认指 `http://127.0.0.1:8011`
  （coli-asr-service 的调度器），`ASR_BACKEND_URL` 可改成单机 coli `:8010`，
  或任何提供 `POST /asr/batch`（multipart `file`，返回 `{text}`）的服务。
- 润色是**可选**的：`ASR_POLISH=0` 关掉，或把 `POLISH_URL` 指到任何接受
  `{"text": ...}` 返回 `{"result": ...}` 的服务。关掉之后 polished 就等于 raw。
- 回写目标是**可选**的：不注册就当普通任务队列用，自己 `GET` 取结果。

## 7. 验收

1. 零配置起得来，`/healthz` 说清哪个依赖不通。
2. 给一个 URL 提交任务 → 队列跑完 → `GET /api/jobs/{id}/result` 拿到 raw + polished。
3. 注册 podcast-hub 为 target → 提交带 `target_key` 的任务 → **对方 SQLite 那一行的
   `raw_transcript` / `polished_text` / `asr_status` 被正确填上**。
4. 注册时给错表名/列名 → 立刻拒绝并说清哪一列不存在。
5. 同一个 `external_id` 重复提交 → 返回已有任务，不重复跑。
6. 润色关掉后整条链照样跑通。
7. `pytest` 全绿。
