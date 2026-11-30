# lwss-aireview-server · 论文 AI 评审服务

FastAPI 服务：调用方提交论文 PDF 地址 → 下载 → MinerU 解析为 Markdown 与带页码的文本块 → DeepSeek 六维度评审 + 专项审查 → 程序计分 → 综合评议与修改清单。

评审口径与原 WenhengReview 项目完全一致：评审标准、六维度细则、学位权重、默认评审提示词、专项审查、学科专业目录都从原项目导出到 `app/standard.json`，测试会逐字比对提示词。与原项目的区别是：不接收提示词版本参数（固定使用系统默认提示词），论文通过地址提交而不是上传。

## 接口

服务提供三个业务接口，均返回 JSON。默认地址为 `http://127.0.0.1:8080`，远程调用时换成实际部署地址。在线文档：`/docs`；接口定义：`/openapi.json`。

调用顺序：**提交论文 → 保存 `task_id` → 轮询状态 → 成功后读取 PDF 报告路径**。需要展示过程时调用日志接口。建议每 3–5 秒查询一次，`done=true` 时停止轮询，并根据 `status` 区分成功或失败。

公共请求头：

| 请求头 | 必填 | 含义 |
| --- | --- | --- |
| `Content-Type: application/json` | POST 请求需要 | 请求体使用 JSON |
| `X-API-Key` | 服务端配置了 `API_KEY` 时需要 | 值必须等于服务端配置的接口密钥；未配置鉴权时可省略 |

以下 curl 示例以未启用鉴权为例。启用后，三个请求都添加 `-H 'X-API-Key: 你的接口密钥'`。

### 1. 新建评审 `POST /api/reviews`

接口只校验参数并将任务入队，不等待评审或 PDF 生成完成。每次提交都会创建新任务，重复提交也会重新评审；调用方应保存返回的 `task_id`，不要用重复提交代替查询。

请求参数位于 JSON 请求体，无路径参数和查询参数：

| 参数 | 类型 | 必填 | 含义与限制 |
| --- | --- | --- | --- |
| `paper_url` | string | 是 | 服务端可直接下载的 PDF HTTP/HTTPS 地址，不是本地文件路径或网页预览链接。默认文件上限 200 MiB（可由 `MAX_DOWNLOAD_BYTES` 调整）。内网/本机地址默认禁止，测试时需服务端设置 `ALLOW_PRIVATE_URLS=true` |
| `metadata` | object | 是 | 论文背景信息，决定学位要求、学科要求和评分权重，字段见下表 |
| `model` | string 或 null | 否 | `deepseek-flash` 或 `deepseek-v4-pro`；省略、null 或空字符串时使用服务端 `REVIEW_MODEL`，其默认值为 `deepseek-flash` |

`metadata` 字段均为字符串：

| 参数 | 必填 | 含义与限制 |
| --- | --- | --- |
| `title` | 否 | 论文标题，最多 300 字符；省略或为空时使用 PDF 文件名（去掉 `.pdf` 后缀） |
| `degree_level` | 是 | 学位层次：`bachelor` 学士、`master` 硕士、`doctor` 博士 |
| `degree_category` | 是 | 学位类型：`academic` 学术学位、`professional` 专业学位 |
| `discipline_category` | 是 | 学科门类代码，例如 `"07"` 理学、`"08"` 工学、`"12"` 管理学。须使用字符串保留前导零，且与所选学位层次/类型匹配；完整可用组合见 `app/standard.json` 的 `catalog.tree` |
| `major` | 是 | 专业名称，最多 120 字符；例如“电子信息”。匹配目录时自动补充专业代码，目录外的名称也可以提交 |
| `completion_month` | 是 | 论文完成年月，格式 `YYYY-MM`，年份范围 1900–2099，且不能晚于北京时间当前月份 |

调用示例（将论文地址替换为实际可下载地址）：

```bash
curl -X POST 'http://127.0.0.1:8080/api/reviews' \
  -H 'Content-Type: application/json' \
  -d '{
    "paper_url": "https://files.example.com/papers/123.pdf",
    "metadata": {
      "title": "论文标题",
      "degree_level": "master",
      "degree_category": "professional",
      "discipline_category": "08",
      "major": "电子信息",
      "completion_month": "2026-06"
    },
    "model": "deepseek-flash"
  }'
```

成功返回 **HTTP 202**，示例：

```json
{
  "task_id": "c2a19028-c215-47d4-9326-a59fc195768b",
  "status": "queued",
  "queue_position": 3
}
```

| 返回字段 | 类型 | 含义 |
| --- | --- | --- |
| `task_id` | string | 服务端生成的唯一任务 ID，用于后续状态和日志查询 |
| `status` | string | 返回时的任务状态，新任务通常为 `queued`（排队中） |
| `queue_position` | integer 或 null | 排队位置，1 表示下一个待领取；不在排队状态时为 null |

202 仅表示任务被接受。下载地址不可达、PDF 无效、解析失败、模型调用失败或报告生成失败等执行阶段错误，需通过状态接口查看。

### 2. 查询状态与报告路径 `GET /api/reviews/{task_id}`

| 参数 | 位置 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- | --- |
| `task_id` | URL 路径 | string | 是 | 新建接口返回的任务 ID |

无请求体、无查询参数。调用示例：

```bash
curl 'http://127.0.0.1:8080/api/reviews/c2a19028-c215-47d4-9326-a59fc195768b'
```

成功查询返回 **HTTP 200**，只返回以下五个字段。任务完成示例：

```json
{
  "task_id": "c2a19028-c215-47d4-9326-a59fc195768b",
  "status": "succeeded",
  "done": true,
  "report_path": "/app/data/tasks/c2a19028-c215-47d4-9326-a59fc195768b/report.pdf",
  "error": null
}
```

| 返回字段 | 类型 | 含义 |
| --- | --- | --- |
| `task_id` | string | 任务 ID |
| `status` | string | `queued` 排队中；`running` 执行中；`succeeded` 成功；`failed` 失败 |
| `done` | boolean | 成功和失败都为 true；不能仅凭此字段判断成功 |
| `report_path` | string 或 null | 成功且 PDF 文件存在时返回服务器绝对路径；尚未成功或文件不存在时为 null |
| `error` | string 或 null | 失败原因；正常情况下为 null |

普通调用方只需轮询本接口。进度、排队位置、耗时和预计剩余时间统一从接口3获取；本接口不返回论文背景、模型信息、创建时间或执行次数。

接口不返回完整评审 JSON 或 PDF 文件内容。`report_path` **是服务器/容器内部文件路径，不是 HTTP 下载链接**；调用方需通过共享存储、挂载卷或自己的文件分发服务读取它。目前没有报告下载接口。

任务失败时，本查询接口仍返回 HTTP 200，此时 `status="failed"`、`done=true`、`report_path=null`，具体原因在 `error` 中。请勿将“HTTP 200”当作“评审成功”。

### 3. 查询进度与全部日志 `GET /api/reviews/{task_id}/logs`

| 参数 | 位置 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- | --- |
| `task_id` | URL 路径 | string | 是 | 新建接口返回的任务 ID |

无请求体、无查询参数。每次返回该任务的全部日志，按日志 ID 升序排列；轮询展示时替换旧列表，或按 `id` 去重，避免重复追加。

```bash
curl 'http://127.0.0.1:8080/api/reviews/c2a19028-c215-47d4-9326-a59fc195768b/logs'
```

成功查询返回 **HTTP 200**，示例：

```json
{
  "task_id": "c2a19028-c215-47d4-9326-a59fc195768b",
  "status": "running",
  "stage": "parsing",
  "message": "MinerU 正在解析：已完成 12 / 40 页",
  "progress": 22,
  "queue_position": null,
  "elapsed_seconds": 60,
  "eta_seconds": 680,
  "items": [
    {
      "id": 1,
      "created_at": "2026-11-12T10:00:00.000+00:00",
      "stage": "queued",
      "level": "info",
      "progress": 0,
      "message": "已加入评审队列"
    },
    {
      "id": 5,
      "created_at": "2026-11-12T10:01:00.000+00:00",
      "stage": "parsing",
      "level": "info",
      "progress": 22,
      "message": "MinerU 正在解析：已完成 12 / 40 页"
    }
  ]
}
```

| 返回字段 | 类型 | 含义 |
| --- | --- | --- |
| `task_id` | string | 任务 ID |
| `status` | string | 当前任务状态，取值同状态接口 |
| `stage` | string | 当前阶段：`queued` 排队、`downloading` 下载、`parsing` 解析、`reviewing` 详细评审、`synthesizing` 综合评议及生成PDF、`completed` 完成；失败时保留失败所在阶段 |
| `message` | string | 当前处理说明，例如“正在生成 PDF 评审报告” |
| `progress` | integer | 当前总进度，0–100；成功时为100。模型阶段按耗时估算，不代表真实 Token 完成比例 |
| `queue_position` | integer 或 null | 排队位置，1表示下一个待领取；不在排队时为 null |
| `elapsed_seconds` | integer 或 null | 从首次开始执行起的耗时（秒），结束后固定；未开始为 null，不包含首次排队时间 |
| `eta_seconds` | integer 或 null | 预计剩余秒数，仅执行中可用；排队、结束或无法估算时为 null，不是完成时间保证 |
| `items` | array | 全部日志，无日志时为空数组 |
| `items[].id` | integer | 日志唯一 ID，可用于去重；不同任务共用自增序列，单个任务的 ID 不保证连续 |
| `items[].created_at` | string | 日志时间，带时区的 ISO 8601 格式 |
| `items[].stage` | string 或 null | 记录时的阶段；某些恢复日志可能为 null |
| `items[].level` | string | `info` 普通信息、`warning` 警告、`error` 错误、`success` 成功完成 |
| `items[].progress` | integer 或 null | 记录时的进度，部分日志为 null；与顶层实时进度可能不同 |
| `items[].message` | string | 日志内容，如下载进度、解析页数、重试原因或丢弃不合格意见的说明 |

`warning` 不代表整个任务失败，可能只是自动重试、模型纠错、丢弃单条意见或中断后重新排队。最终成败以状态接口的 `status` 为准。

### 接口错误处理

| HTTP 状态码 | 含义 |
| --- | --- |
| `400` | 新建参数业务校验失败，例如学位/学科组合无效、年月不合法、不支持的模型，或服务端未配置 DeepSeek 密钥 |
| `401` | 服务端已启用鉴权，但 `X-API-Key` 缺失或错误 |
| `404` | 查询的任务不存在 |
| `422` | 请求参数结构或类型错误，例如缺少 `paper_url`、URL 不是 HTTP/HTTPS |
| `503` | 新建任务时队列已满，或服务端未配置 MinerU Token |

普通错误响应示例：

```json
{"detail": "任务不存在"}
```

422 的 `detail` 为校验错误数组，包含字段位置和错误说明。以上 HTTP 错误与后台评审失败不同：任务已接受后的执行错误通过状态接口的 `error` 返回。

## 并发设计

```text
            POST /api/reviews（可同时来 1000 个）
                        │  只校验参数 + 插入一条 queued 记录，毫秒级返回
                        ▼
        ┌──────── SQLite tasks 表（任务队列）────────┐
        │  queued  queued  queued  queued  ……       │
        └───────────────────────────────────────────┘
             │ 按提交顺序领取（BEGIN IMMEDIATE 原子操作）
   ┌─────────┼─────────┬─────────┐
Worker-0  Worker-1  Worker-2  Worker-3      ← 固定 MAX_WORKERS 个线程
   │         │         │         │            每个线程同一时刻只跑一个任务：
   ▼         ▼         ▼         ▼            下载 → MinerU → DeepSeek 评审 → 综合评议
```

- **入队**：新建接口只做参数校验并插入一条 `queued` 记录，1000 个请求同时到达也只是 1000 条排队记录。
- **限流**：启动时创建 `MAX_WORKERS` 个固定线程（默认 4）。每个线程循环“领取一个任务 → 执行完 → 再领取下一个”，所以任何时刻最多 `MAX_WORKERS` 个任务在下载、解析或调用 DeepSeek，其余在数据库中按先后顺序排队。
- **不会重复领取**：领取任务的“查询 + 改为 running”在一个 `BEGIN IMMEDIATE` 事务里完成，多个线程同时领取也拿不到同一个任务。
- **队列上限**：排队数超过 `MAX_QUEUE_SIZE` 时返回 503。
- **中断恢复**：运行中的任务每 `HEARTBEAT_SECONDS` 写一次心跳；进程崩溃后，心跳超过 `STALE_TASK_SECONDS` 的任务自动重新排队，并从检查点继续（已下载、已解析、已完成的六维度评审都不会重做）。正常停止时立即放回队列。
- **相同 PDF 只解析一次**：按 SHA-256 识别，后续任务直接复用解析结果。
- **自动重试**：MinerU 或 DeepSeek 临时故障（429 / 5xx / 网络错误）退避重试；模型输出未通过结构校验时把错误回传给模型纠正一次。

**必须单进程运行**（`python -m app`，不要用 `uvicorn --workers N`，否则每个进程各有一组 Worker，并发会成倍增加）。`MAX_WORKERS` 按 DeepSeek 和 MinerU 的并发限额来定。

## 数据目录

所有数据在 `DATA_DIR`（默认 `/app/data`），部署时必须挂载持久卷：

```text
/app/data/
├── api.sqlite3                 任务表与进度日志
├── tasks/<task_id>/
│   ├── source.pdf              下载的论文
│   ├── model/*.prompt.txt      每次模型调用的完整提示词（审计用）
│   ├── model/*.result.json     模型原始输出
│   ├── report.pdf              PDF 评审报告
│   └── result.json             最终评审结果
└── parses/<pdf sha256>/
    ├── paper.md                MinerU 解析出的论文 Markdown
    ├── blocks.json             评审使用的文本块（id、页码、坐标）
    ├── mineru/                 MinerU 原始解压内容（含图片）
    └── mineru.zip
```

## 运行

本地：

```bash
uv sync
cp .env.example .env   # 至少填写 MINERU_TOKEN 和 DEEPSEEK_API_KEY
uv run python -m app   # http://localhost:8080/docs
```

测试（不会调用真实的 MinerU 或模型服务）：

```bash
uv run pytest
```

Docker：

```bash
docker build -t lwss-aireview-server .
docker run -d --name lwss-aireview-server --restart unless-stopped \
  -p 8080:8080 -v /data/aireview:/app/data --env-file .env lwss-aireview-server
```

部署到 K8s 时注意：`manifests/app.yaml` 的探针使用 `/actuator/health`，本服务目前没有健康检查接口，部署前需要把探针改为 TCP 检查（端口 8080），或加回健康检查接口；同时给 `/app/data` 挂载持久卷、保持 `replicas: 1`。

## 评审规则同步

评审标准、提示词或学科目录在原 WenhengReview 项目中修改后，重新导出并运行测试：

```bash
node scripts/export_standard.mjs /path/to/WenhengReview
uv run pytest
```

## 单条意见容错

单条意见未通过字段、证据或状态校验时，丢弃该条并继续评审；评分分项的无效/重复引用会被清理，分项评分保留。处理记录写入任务日志、结果 JSON 的 `validation_warnings` 和 PDF 报告。综合评议及修改清单只基于保留的意见生成。维度缺失、分数越界、专项审查错误等仍触发纠错/失败。
