"""论文 AI 评审服务（lwss-aireview-server）主包。

整体分层结构（自顶向下单向依赖）：
- `app/main.py`        HTTP 接口层（严格提供新建评审、查状态、查进度日志 3 个接口）
- `app/pipeline.py`    评审全流程总控编排（串联 Step 1 下载 ～ Step 7 生成 PDF 报告）
- `app/runtime/`       运行底座（SQLite 队列存储、固定大小 Worker 线程池、心跳与断点任务上下文、进度与 ETA 换算）
- `app/parsing/`       原稿处理层（安全下载、MinerU 云端解析、文本块清洗、原 PDF 文字层校准、原排版整图裁切）
- `app/review/`        智能评审层（平台标准与确定性计分、DeepSeek 多模态客户端、集中提示词、结构校验、原 PDF 截图事实核验）
- `app/reporting/`     报告输出层（基于 ReportLab 生成中文排版 PDF 报告）
- `app/common/`        公共无状态工具层（底层 pypdfium2 线程锁与页面渲染引擎、临时故障重试判定与敏感信息脱敏）
- `app/config.py`      全局环境变量与运行配置
"""
