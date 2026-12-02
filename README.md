# lwss-aireview-server · 论文 AI 评审服务

基于 FastAPI 构建的异步学位论文 AI 评审服务：提交论文 PDF 下载地址 → 安全下载 → MinerU 云端解析与本地文本块清洗 → 原版 PDF 文字层局部 Diff 校准与原排版整图裁切 → 多模态六维度初审 + 专项审查 + 程序确定性计分 → 出报告前原版 PDF 整页截图客观事实核验 → 综合评议与优先级修改清单 → 生成中文排版 PDF 报告。

评审标准、六维度细则、学位权重、默认维度提示词、专项审查与学科专业目录均自原 `WenhengReview` 项目导出至 `app/standard.json`，单元测试逐字核对提示词快照与计分规则。

---

## 系统全流程与源码文件对应图

下图将**从 HTTP 请求入队到最终输出 `report.pdf` 的每一步**直接映射到对应的代码文件：

```mermaid
flowchart TD
    subgraph S0["Stage 0 · 接口接单与后台队列调度 (main + runtime/)"]
        API["POST /api/reviews 请求入站<br/>app/main.py"]
        META["校验学位/学科/年月与模型配置<br/>app/review/standards.py + app/review/llm_client.py"]
        QUEUE["写入 SQLite queued 队列并返回 task_id<br/>app/runtime/store.py"]
        WORKER["固定线程池原子领单 + 启动异步心跳/围栏<br/>app/runtime/worker.py + app/runtime/task_runner.py"]
        PIPE["进入 7 步评审总控编排（支持断点续跑）<br/>app/pipeline.py"]
        API --> META --> QUEUE --> WORKER --> PIPE
    end

    subgraph S1["Step 1 · 安全下载论文 PDF (downloading)"]
        DL["白名单与 SSRF 内网拦截 → 流式下载 source.pdf + 计算 SHA-256<br/>app/parsing/downloader.py"]
    end

    subgraph S2["Step 2 · MinerU 云端解析与块清洗 (parsing 前半)"]
        LOCK["按 PDF SHA-256 加锁去重 / 命中缓存直接复用<br/>app/parsing/service.py"]
        MINERU["上传 PDF → 轮询页数进度 → 下载安全解压 mineru.zip<br/>app/parsing/mineru_client.py"]
        CLEAN["去页眉页脚 / 校正单栏纵向乱序 / 合并跨页表 / 合并同页子图并集框<br/>app/parsing/block_cleaner.py + app/parsing/constants.py"]
        LOCK --> MINERU --> CLEAN
    end

    subgraph S3["Step 3 · 原 PDF 文字校准与原排版整图裁切 (parsing 后半)"]
        IDX["提取原 PDF 每页原生文字索引 + 建立公式/HTML 保护掩码<br/>app/common/pdf_engine.py + app/parsing/page_text_index.py"]
        DIFF["k-gram 定位窗口 + SequenceMatcher 局部补洞与跨页双向续接<br/>app/parsing/diff_calibrator.py"]
        SYM["校准数字/缩写单字 OCR、千分位标点、希腊字母与表格单元格<br/>app/parsing/symbol_calibrator.py"]
        CROP["按并集 bbox 从原 PDF 裁切完整大图与内嵌图片表 → 落盘 blocks.json & figures/<br/>app/parsing/figure_cropper.py"]
        IDX --> DIFF --> SYM --> CROP
    end

    subgraph S4["Step 4 · 六维度图文混排初审与确定性计分 (reviewing)"]
        FIGURL["按张数与 MB 预算编码原排版整图 Data URL<br/>app/parsing/figure_cropper.py"]
        DPROMPT["组装六维度提示词（整图紧贴对应文本块 ID 下方穿插）<br/>app/review/prompts.py"]
        DLLM["检查 1M 上下文窗口 → 调用 DeepSeek 原生多模态模型<br/>app/review/llm_client.py"]
        DVAL["校验 JSON 结构与证据原文对齐 → 程序确定性算总分/等级/初始建议<br/>app/review/validator.py + app/review/standards.py"]
        FIGURL --> DPROMPT --> DLLM --> DVAL
    end

    subgraph S5["Step 5 · 出报告前原 PDF 整页截图事实核验 (verifying)"]
        VPAGE["筛选带定位的 major/minor 意见 → 选定位页及相邻页渲染 140DPI 整页图<br/>app/review/fact_verifier.py + app/common/pdf_engine.py"]
        VLLM["通用事实核验提示词 + 并发调用视觉模型判定 keep / drop<br/>app/review/prompts.py + app/review/llm_client.py"]
        VRECALC["剔除确凿事实/解析误判意见 → 重新计算答辩建议并落盘 verifier.json<br/>app/review/fact_verifier.py + app/review/standards.py"]
        VPAGE --> VLLM --> VRECALC
    end

    subgraph S6["Step 6 · 综合评议与修改清单生成 (synthesizing)"]
        SPROMPT["仅传入核验后保留意见与锁定分数建议，构建综合评议提示词<br/>app/review/prompts.py"]
        SLLM["调用模型生成总体评价、优缺点与优先级修改清单并校验全覆盖<br/>app/review/llm_client.py + app/review/validator.py"]
        SPROMPT --> SLLM
    end

    subgraph S7["Step 7 · 结果归档与 PDF 报告生成 (completed)"]
        REPORT["写入 result.json → ReportLab 渲染中文排版 report.pdf → 标记 100% 完成<br/>app/pipeline.py + app/reporting/pdf_report.py"]
    end

    PIPE --> DL --> LOCK
    CLEAN --> IDX
    CROP --> FIGURL
    DVAL --> VPAGE
    VRECALC --> SPROMPT
    SLLM --> REPORT
```

### 目录结构速览

```text
app/
├── __main__.py                  # 单进程启动入口（python -m app）
├── config.py                    # 全局环境变量与运行配置
├── main.py                      # FastAPI 3 个 HTTP 接口路由与请求/响应模型
├── pipeline.py                  # 7 步评审全流程总控编排（按步骤顺序调用下方子包）
├── standard.json                # 平台评审标准、细则、权重与学科目录数据快照
│
├── common/                      # 【公共无状态工具层】
│   ├── errors.py                # 临时故障重试判定（is_transient）与密钥脱敏（safe_error）
│   └── pdf_engine.py            # pypdfium2 进程锁（PDFIUM_LOCK）、原生文字提取与整页 PNG/JPEG 渲染
│
├── runtime/                     # 【队列、并发与容错底座】
│   ├── store.py                 # SQLite 任务状态机、原子领单、心跳围栏（Lost）与事件日志
│   ├── worker.py                # 固定大小后台 Worker 线程池与超时失联任务回收器
│   ├── task_runner.py           # 单任务执行上下文、异步心跳协程与退避重试执行器
│   └── progress.py              # 各阶段进度百分比区间映射、耗时平滑插值与 ETA 估算
│
├── parsing/                     # 【Step 1~3：论文获取、云端解析、清洗校准与整图裁切】
│   ├── constants.py             # 解析层共享标记常量与异常定义
│   ├── downloader.py            # Step 1：安全流式下载 PDF（白名单、防 SSRF、体积与文件头校验）
│   ├── mineru_client.py         # Step 2a：MinerU v4 批量 API 上传、页数进度轮询与安全解压
│   ├── block_cleaner.py         # Step 2b：去页眉页脚、单栏纵向乱序校正、跨页表合并、多子图并集框合并
│   ├── page_text_index.py       # Step 3a-1：原 PDF 每页紧凑文字索引与公式/HTML 保护掩码视图
│   ├── diff_calibrator.py       # Step 3a-2：k-gram 定位窗口、局部 Diff 安全补洞与跨页双向续接
│   ├── symbol_calibrator.py     # Step 3a-3：数字/缩写 OCR 单字校准、千分位标点、希腊字母与表格分派
│   ├── figure_cropper.py        # Step 3b：原排版整图与内嵌图片表裁切 + 多模态请求体积预算编码
│   └── service.py               # 解析门面服务（按 PDF SHA-256 去重加锁、缓存复用与本地重处理）
│
├── review/                      # 【Step 4~6：标准计分、图文初审、输出校验与事实核验】
│   ├── standards.py             # 论文元数据校验、六维度加权计分、等级与答辩建议确定性计算
│   ├── llm_client.py            # DeepSeek 模型目录、上下文窗口检查、图文消息编码与 HTTP 客户端
│   ├── prompts.py               # 集中管理全部提示词（初审纯文本/图文、纠错后缀、事实核验、综合评议）
│   ├── validator.py             # 六维度结构校验、证据原文对齐校验与综合评议全覆盖校验
│   └── fact_verifier.py         # Step 5：原 PDF 整页截图事实核验 Agent（剔除客观误判并重算建议）
│
└── reporting/                   # 【Step 7：报告生成】
    └── pdf_report.py            # ReportLab 中文排版 PDF 评审报告生成器
```

---

## 接口说明

服务提供三个业务接口，均返回 JSON。默认地址为 `http://127.0.0.1:8080`，远程调用时替换为实际部署地址。在线文档：`/docs`；接口定义：`/openapi.json`。

调用顺序：**提交论文 → 保存 `task_id` → 轮询状态 → 成功后读取 PDF 报告路径**。需要展示实时过程时调用日志接口。建议每 3–5 秒查询一次，`done=true` 时停止轮询，并根据 `status` 区分成功或失败。

公共请求头：

| 请求头 | 必填 | 含义 |
| --- | --- | --- |
| `Content-Type: application/json` | POST 请求需要 | 请求体使用 JSON |
| `X-API-Key` | 服务端配置了 `API_KEY` 时需要 | 值必须等于服务端配置的接口密钥；未配置鉴权时可省略 |

以下 curl 示例以未启用鉴权为例。启用后，三个请求均需添加 `-H 'X-API-Key: 你的接口密钥'`。

### 1. 新建评审 `POST /api/reviews`

接口只校验参数并将任务入队，不等待评审或 PDF 生成完成。每次提交都会创建新任务，重复提交也会重新评审；调用方应保存返回的 `task_id`，不要用重复提交代替查询。

请求参数位于 JSON 请求体，无路径参数和查询参数：

| 参数 | 类型 | 必填 | 含义与限制 |
| --- | --- | --- | --- |
| `paper_url` | string | 是 | 服务端可直接下载的 PDF HTTP/HTTPS 地址，不是本地文件路径或网页预览链接。默认文件上限 200 MiB（可由 `MAX_DOWNLOAD_BYTES` 调整）。内网/本机地址默认禁止，测试时需服务端设置 `ALLOW_PRIVATE_URLS=true` |
| `metadata` | object | 是 | 论文背景信息，决定学位要求、学科要求和评分权重，字段见下表 |
| `model` | string 或 null | 否 | `deepseek-flash`（默认，支持图文多模态）或 `deepseek-v4-pro`（纯文本）；省略、null 或空字符串时使用服务端 `REVIEW_MODEL` |

`metadata` 字段均为字符串：

| 参数 | 必填 | 含义与限制 |
| --- | --- | --- |
| `title` | 否 | 论文标题，最多 300 字符；省略或为空时使用 PDF 文件名（去掉 `.pdf` 后缀） |
| `degree_level` | 是 | 学位层次：`bachelor` 学士、`master` 硕士、`doctor` 博士 |
| `degree_category` | 是 | 学位类型：`academic` 学术学位、`professional` 专业学位 |
| `discipline_category` | 是 | 学科门类代码，例如 `"07"` 理学、`"08"` 工学、`"12"` 管理学。须使用字符串保留前导零，且与所选学位层次/类型匹配；完整可用组合见 `app/standard.json` 的 `catalog.tree` |
| `major` | 是 | 专业名称，最多 120 字符；例如“电子信息”。匹配目录时自动补充专业代码，目录外的名称也可以提交 |
| `completion_month` | 是 | 论文完成年月，格式 `YYYY-MM`，年份范围 1900–2099，且不能晚于北京时间当前月份 |

调用示例：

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

### 2. 查询状态与报告路径 `GET /api/reviews/{task_id}`

```bash
curl 'http://127.0.0.1:8080/api/reviews/c2a19028-c215-47d4-9326-a59fc195768b'
```

成功查询返回 **HTTP 200**，固定返回以下五个字段：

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

> `report_path` 是服务器/容器内部文件系统路径，不是 HTTP 下载链接；调用方需通过共享存储、挂载卷或自有文件分发服务读取。任务执行失败时查询接口仍返回 HTTP 200，此时 `status="failed"`、`error` 包含具体原因。

### 3. 查询进度与全部日志 `GET /api/reviews/{task_id}/logs`

```bash
curl 'http://127.0.0.1:8080/api/reviews/c2a19028-c215-47d4-9326-a59fc195768b/logs'
```

成功查询返回 **HTTP 200**：

| 返回字段 | 类型 | 含义 |
| --- | --- | --- |
| `task_id` | string | 任务 ID |
| `status` | string | 当前任务状态，取值同状态接口 |
| `stage` | string | 当前阶段：`queued` 排队、`downloading` 下载、`parsing` 解析与原稿校准、`reviewing` 六维度详细评审、`verifying` 原 PDF 截图事实核验、`synthesizing` 综合评议及生成 PDF、`completed` 完成；失败时保留失败所在阶段 |
| `message` | string | 当前处理说明 |
| `progress` | integer | 当前总进度 `0–100`；成功时为 `100` |
| `queue_position` | integer 或 null | 排队位置，`1` 表示下一个待领取；不在排队时为 null |
| `elapsed_seconds` | integer 或 null | 从首次开始执行起的累计秒数 |
| `eta_seconds` | integer 或 null | 预计剩余秒数（仅运行中提供参考） |
| `items` | array | 按日志 ID 升序排列的全部事件日志（含 `id`、`created_at`、`stage`、`level`、`progress`、`message`） |

### 接口错误处理

| HTTP 状态码 | 含义 |
| --- | --- |
| `400` | 新建参数业务校验失败（学位/学科组合无效、年月不合法、不支持的模型，或未配置 DeepSeek 密钥） |
| `401` | 已启用鉴权但 `X-API-Key` 缺失或错误 |
| `404` | 查询的任务不存在 |
| `422` | 请求参数结构或类型错误（如缺少 `paper_url`、URL 非 HTTP/HTTPS） |
| `503` | 任务队列已满，或服务端未配置 `MINERU_TOKEN` |

---

## 并发与容错机制

- **入队限流解耦**：`POST /api/reviews` 只做参数校验与 SQLite 入队；后台固定启动 `MAX_WORKERS` 个线程循环消费，任何时刻同时在跑的任务不超过 `MAX_WORKERS` 个。
- **原子领单与围栏**：领单采用 `BEGIN IMMEDIATE` 事务；状态更新携带 `worker_id` 乐观锁围栏，杜绝重复执行与双写冲突。
- **断点检查点续跑**：运行中的任务定期刷新心跳；容器崩溃或服务重启后，超时任务自动回队并跳过已完成的下载、解析、初审或事实核验阶段。
- **相同论文零重复解析**：按 PDF 内容 `SHA-256` 哈希加锁缓存，相同 PDF 仅调用一次 MinerU 与本地校准裁图。
- **必须单进程运行**：请使用 `python -m app` 启动，勿加 `uvicorn --workers N`。

---

## 数据目录结构

所有持久化数据位于 `DATA_DIR`（默认 `/app/data`），容器部署时必须挂载持久卷：

```text
/app/data/
├── api.sqlite3                   # 任务队列与进度事件日志库（WAL 模式）
├── tasks/<task_id>/
│   ├── source.pdf                # 下载的原版论文 PDF
│   ├── model/*.prompt.txt        # 每次大模型调用的可读提示词审计文本
│   ├── model/*.result.json       # 大模型原始 JSON 响应
│   ├── model/verifier.json       # 出报告前原 PDF 截图事实核验明细与丢弃记录
│   ├── report.pdf                # 最终交付的中文排版 PDF 评审报告
│   └── result.json               # 最终汇总的结构化评审结果
└── parses/<pdf_sha256>/
    ├── paper.md                  # MinerU 导出的论文 Markdown
    ├── blocks.json               # 经清洗、原 PDF 校准并关联整图路径的文本块
    ├── figures/*.jpg             # 从原版 PDF 按并集坐标裁切的原排版完整图表与图片表
    ├── mineru/                   # MinerU 原始解压目录
    └── mineru.zip                # MinerU 原始返回压缩包
```

---

## 本地运行与测试

本地启动：

```bash
uv sync
cp .env.example .env   # 填写 MINERU_TOKEN 与 DEEPSEEK_API_KEY
uv run python -m app   # 访问 http://localhost:8080/docs
```

运行全量单元测试（纯本地 Mock，不消耗真实 MinerU 或大模型额度）：

```bash
uv run pytest -v
```

Docker 部署：

```bash
docker build -t lwss-aireview-server .
docker run -d --name lwss-aireview-server --restart unless-stopped \
  -p 8080:8080 -v /data/aireview:/app/data --env-file .env lwss-aireview-server
```

> 部署至 Kubernetes 时请注意：`manifests/app.yaml` 默认探针路径为 `/actuator/health`，本服务严格只暴露三个评审接口，上线前请将探针改为 TCP `8080` 端口检查，挂载 `/app/data` 持久卷并保持 `replicas: 1`。

## 评审标准同步

当上游 `WenhengReview` 项目调整评审细则、默认提示词或学科专业目录时，执行导出脚本并回归测试：

```bash
node scripts/export_standard.mjs /path/to/WenhengReview
uv run pytest -v
```
