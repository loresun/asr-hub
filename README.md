# asr-hub

**通用 ASR 任务服务**：丢一个音视频进来，它负责排队、下载、转写、润色，
然后把结果**写回你自己项目的 SQLite**（或回调你的 webhook，或你自己来取）。

底下的语音识别引擎它不管，交给一个可替换的 ASR 后端。asr-hub 干的是引擎不该干、
但每个项目都得重写一遍的那些活：队列、并发、重试、断点续跑、卡死自愈、长文润色、
结果回流。

```
你的项目 A ─┐                              ┌─▶ 写回 A 的 SQLite
你的项目 B ─┼─▶ asr-hub ─┬─▶ ASR 后端      ─┼─▶ 写回 B 的 SQLite
任意脚本   ─┘             └─▶ 润色服务(可选) └─▶ webhook / 自己 GET
```

## 快速开始

```bash
pip install -r requirements.txt && python3 run.py     # → http://127.0.0.1:8314
```

零配置：SQLite 库自建，不需要装数据库、不需要建表。

**唯一的真依赖是一个 ASR 后端**，默认指 `http://127.0.0.1:8011`
（[coli-asr-service](https://github.com/loresun/coli-asr-service) 的调度器，单机版是 `:8010`）。
任何提供下面这么一个接口的服务都能顶上：

```
POST /asr/batch    multipart: file=<音频>  →  {"text": "..."}
GET  /health       200 即视为可用
```

改地址：`ASR_BACKEND_URL=http://your-asr:9000`。路径也能改
（`ASR_HUB_ASR_ENDPOINT` / `ASR_HUB_ASR_HEALTH`）。

**润色是可选的**：`ASR_HUB_POLISH=0` 关掉，polished 就等于 raw。
要用的话指向任何「收 `{"text": ...}` 回 `{"result": ...}`」的服务即可
（`POLISH_URL`，默认是本机 ai-gateway）。

页面：`/` 任务看板 · `/job/{id}` 详情 · `/targets` 回写目标。API 文档：`/docs`。

## 三种给活的方式

```bash
# 1. 给直链，asr-hub 自己下（带 Chrome UA、断点续传）
curl -X POST localhost:8314/api/jobs -H 'Content-Type: application/json' \
  -d '{"audio_url":"https://cdn.example.com/ep.m4a","title":"第 12 期"}'

# 2. 文件已经在本机/共享盘上，免上传（大文件友好）
curl -X POST localhost:8314/api/jobs -H 'Content-Type: application/json' \
  -d '{"audio_path":"/data/audio/ep.m4a"}'

# 3. 直接传文件
curl -X POST localhost:8314/api/jobs/upload -F 'file=@ep.m4a' -F 'title=第 12 期'
```

拿结果：

```bash
curl localhost:8314/api/jobs/1/result
# {"job_status":"done","ready":true,"text":"润色后的正文…","raw_text":"原始转写…","chars":4505}
```

不想排队、就想马上要结果（小文件 / 调试）：

```bash
curl -X POST localhost:8314/api/transcribe -F 'file=@short.mp3' -F 'polish=false'
```

## 重点：把结果写回你自己的库

如果你的项目本来就是「一行记录等着被填转写」的结构（采集类项目基本都是），
可以让 asr-hub 直接把结果写进那一行，你连轮询都不用写。

**第一步，注册一次目标**（告诉它哪个库的哪张表、哪几列装什么）：

```bash
curl -X POST localhost:8314/api/targets -H 'Content-Type: application/json' -d '{
  "name": "my_project",
  "db_path": "/path/to/your/app.db",
  "table": "episodes",
  "key_column": "id",
  "raw_column": "raw_transcript",
  "polished_column": "polished_text",
  "chars_column": "transcript_chars",
  "status_column": "asr_status",
  "status_done": "done",
  "status_failed": "failed",
  "provider_column": "asr_provider",
  "error_column": "asr_error"
}'
```

除了 `name` / `db_path` / `table` / `key_column`，其余列都是可选的 —— 只写你声明了的，
没声明的列一个都不碰。注册时会**实测连一次库、校验表和列真的存在**，配错当场报错，
不会等到跑任务才炸。

**第二步，提交任务时带上目标和主键**：

```bash
curl -X POST localhost:8314/api/jobs -H 'Content-Type: application/json' -d '{
  "audio_url": "https://cdn.example.com/ep.m4a",
  "target": "my_project",
  "target_key": 42,
  "external_id": "ep-42"
}'
```

转写完，你的 `episodes` 表里 `id=42` 那行的 `raw_transcript` / `polished_text` /
`transcript_chars` / `asr_status` 就都填好了。**任务失败也会回写**（状态列置
`status_failed`、错误写进 `error_column`），免得你那行永远悬在"处理中"。

不想让它碰你的库？那就用 webhook（提交时给 `callback_url`），或者干脆什么都不配，
自己 `GET /api/jobs/{id}/result` 取。

### 关于安全

- 表名、列名**必须预先注册**，且只允许 `[A-Za-z_][A-Za-z0-9_]*`。
  它们要拼进 SQL 语句（SQL 不允许把标识符当参数传），所以卡死在白名单上。
  请求里能变的只有主键值，那是参数化绑定的。
- `db_path` 必须是**已存在**的文件 —— 不给建新库，配错路径立刻报错而不是默默建个空库。
- 只对声明过的列做单行 UPDATE，不 DELETE、不改表结构。
- 跨进程写别人的 SQLite 是安全的，前提是对方开了 WAL（多数 Python/Node 项目的默认建议配置）。
  这边用 `busy_timeout=10000`，撞锁会自动等。
- 服务本身**没有鉴权**，默认只监听给可信网络用（同 `redis` / `sqlite` 这类本地基础设施的定位）。
  要暴露到不可信网络请自己套一层反代 + 鉴权。

## 队列怎么跑的

```
queued ─▶ fetching ─▶ transcribing ─▶ polish_pending ─▶ polishing ─▶ done
                                  │                              │
                                  └──────────▶ failed ◀──────────┘
```

两条独立泳道，并发各配各的：

| 泳道 | 默认并发 | 为什么 |
|---|---|---|
| 下载 + 转写 | 2 | 机器瓶颈，压着跑 |
| 润色 | 6 | 纯网络等待，可以放开 |

**转写一完成就落 raw 并置 `polish_pending`，立刻把 ASR 机位还回去** —— 这是刻意的：
混在一条泳道里，几个慢润色就能把整个队列堵死。

其他几条也都是踩出来的：

- **续跑**：已有 raw 的任务重试时跳过下载和转写，直接从润色起，不白跑一遍 ASR。
- **润色失败不算任务失败**：降级用原文，宁可给粗转写也不丢数据。
  润色阶段崩了回 `polish_pending` 等下一轮，而不是 `failed`。
- **reaper**：卡在中间态超过 30 分钟的打回 `queued`（多是进程重启留下的孤儿）。
- **幂等**：带 `external_id` 提交，同一个 id 只会有一个活任务，重复提交返回已有的那个。
- **超长文件**：超过 2 小时先 ffmpeg 切 30min/段再逐段识别拼接
  （后端一把吃几小时的文件容易断连）。没装 ffmpeg 也能跑，只是不切。

## 主要接口

| 分组 | 端点 |
|---|---|
| 任务 | `POST /api/jobs` · `POST /api/jobs/upload` · `GET /api/jobs` · `GET /api/jobs/{id}` · `GET /api/jobs/{id}/result` · `POST /api/jobs/{id}/retry` · `POST /api/jobs/{id}/deliver`（重放回流）· `POST /api/jobs/{id}/cancel` |
| 队列 | `GET /api/queue/stats` · `POST /api/queue/run` · `POST /api/queue/reap` · `GET /api/queue/backend`（后端探活） |
| 回写目标 | `GET/POST /api/targets` · `GET/PATCH/DELETE /api/targets/{name}` · `POST /api/targets/{name}/test` |
| 同步转写 | `POST /api/transcribe`（不进队列，等结果） |
| 系统 | `GET /healthz` · `GET /api/system/status` |

提交任务的完整字段：

| 字段 | 说明 |
|---|---|
| `audio_url` / `audio_path` | 二选一 |
| `title` | 看板上好认，可省 |
| `language` | 默认 `zh` |
| `polish` | 默认 `true` |
| `polish_context` | 给润色模型的上下文（标题/简介），可省 |
| `platform` | 透传给 ASR 后端做平台加权（coli 调度器认这个），可省 |
| `target` + `target_key` | sqlite 回写 |
| `callback_url` | webhook 回写 |
| `external_id` | 你自己的幂等键 |
| `priority` | 数字大的先跑 |

## 配置

全部走环境变量，都有默认值，见 [.env.example](.env.example)。最常动的：

| 变量 | 默认 | 说明 |
|---|---|---|
| `ASR_HUB_PORT` | 8314 | 服务端口 |
| `ASR_BACKEND_URL` | `http://127.0.0.1:8011` | ASR 后端地址 |
| `ASR_HUB_POLISH` | `1` | 润色开关 |
| `POLISH_URL` | `http://127.0.0.1:8310/v1/polish` | 润色服务 |
| `ASR_HUB_ASR_CONCURRENCY` | 2 | 下载+转写并发 |
| `ASR_HUB_POLISH_CONCURRENCY` | 6 | 润色并发 |
| `ASR_HUB_KEEP_AUDIO` | `0` | 转写完是否留着下载的临时音频 |
| `ASR_HUB_DB_PATH` | `.data/asr.db` | 任务库 |

常驻用 pm2：`pm2 start ecosystem.config.js`

## 测试

```bash
python3 -m pytest
```

41 个用例，重点压在「往别人库里写东西」这件事上：标识符白名单挡住注入形状的表名列名、
配错列名要指名道姓、主键没命中不能静默成功、没声明的列一个都不许碰、
调用方用 `path` 指过来的文件绝不能被清理逻辑删掉。

## 搭配

**ASR 后端**用什么都行，只要满足上面那两个接口：

- [coli-asr-service](https://github.com/loresun/coli-asr-service) —— `npm install && npm start`
  就是一个本机 ASR 服务，模型常驻内存；多机时再起它的调度器，asr-hub 这边地址不用改。
- 或者自己用 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) / faster-whisper
  包一个 30 行的 FastAPI 壳子，也能顶。

**现成的调用方例子**：[podcast-hub](https://github.com/loresun/podcast-hub)
—— 播客采集项目，一行记录等着被填转写，正是 sqlite 回写这条路的典型用法。

## License

MIT
