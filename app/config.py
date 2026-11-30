"""服务配置：全部来自环境变量，或运行目录下的 .env 文件（环境变量优先）。

变量名不区分大小写，例如字段 max_workers 对应环境变量 MAX_WORKERS。
MinerU 与 DeepSeek 的变量名与原 WenhengReview 项目一致，原 .env 可以直接复用。
"""
from pathlib import Path
from typing import Optional

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # extra='ignore'：.env 里与本服务无关的变量（如原项目的 MYSQL_*）直接忽略。
    model_config = SettingsConfigDict(env_file='.env', extra='ignore')

    # ==================== 服务与数据 ====================
    port: int = 8080  # 监听端口
    # 数据目录：数据库、论文 PDF、MinerU 结果（Markdown）与模型原始输出都在这里；Docker 中应挂载持久卷。
    data_dir: Path = Path('/app/data')
    # 数据库文件路径，留空时为 data_dir/api.sqlite3。
    # 只读取 API_DATABASE_PATH，故意不用 DATABASE_PATH，避免误用原 Node 项目 .env 中的同名配置。
    database_path: Optional[Path] = Field(None, validation_alias=AliasChoices('API_DATABASE_PATH'))
    # 接口鉴权密钥；设置后所有接口必须带请求头 X-API-Key，留空则不鉴权。
    api_key: str = ''

    # ==================== 并发与队列 ====================
    # 同时执行的评审任务数（固定的 Worker 线程数）。请求再多也只会排队，任何时刻最多这么多个任务在跑。
    max_workers: int = 4
    # 排队中任务的上限，超过后新建接口返回 503。
    max_queue_size: int = 10000
    # 运行中任务每隔多少秒写一次心跳。
    heartbeat_seconds: int = 30
    # 心跳超过多少秒没有更新就认为执行者已失联（进程崩溃等），任务自动放回队列。
    stale_task_seconds: int = 180
    # 下载、MinerU、DeepSeek 遇到临时故障时的自动重试次数。
    transient_retries: int = 2

    # ==================== 论文下载 ====================
    max_download_bytes: int = 200 * 1024 * 1024  # 论文 PDF 大小上限（200 MB）
    download_timeout_seconds: int = 120
    # 是否允许下载内网 / 本机地址的论文。默认禁止，防止接口被利用去访问内网服务（SSRF）；论文放在内网存储时设为 true。
    allow_private_urls: bool = False
    # 论文来源域名白名单（逗号分隔，含子域名）；留空表示不限制。
    paper_url_allowed_hosts: str = ''

    # ==================== MinerU ====================
    mineru_token: str = ''
    mineru_api_base: str = 'https://mineru.net/api/v4'
    mineru_model_version: str = 'vlm'
    mineru_poll_seconds: float = 2.0     # 查询解析进度的间隔
    mineru_timeout_seconds: int = 600    # 单篇论文解析的最长等待时间

    # ==================== 评审模型（DeepSeek）====================
    # 请求未指定 model 时使用的模型：deepseek-flash 或 deepseek-v4-pro。
    review_model: str = 'deepseek-flash'
    model_timeout_seconds: int = 1800    # 单次模型调用的超时时间（秒）
    deepseek_api_key: str = ''
    deepseek_base_url: str = 'https://api.deepseek.com'
    # 两个可选模型实际调用的模型名。
    deepseek_flash_model: str = 'deepseek-flash'
    deepseek_pro_model: str = 'deepseek-v4-pro'
    # 上下文窗口：论文过长、超出窗口时直接报错，不截断原文。
    deepseek_context_tokens: int = 1000000
    # 输出上限。两个模型都是推理模型，思考过程的 token 也计入此上限，设得太小会导致输出被截断、任务失败。
    deepseek_output_tokens: int = 384000

    # ==================== 图文混排评审（原 PDF 整图裁切直传）====================
    # 启用后，当所选模型支持原生视觉（如 deepseek-flash）时，把原 PDF 按排版合并裁切出的完整图表插在对应文本块下方一并评审；
    # 纯文本模型（如 deepseek-v4-pro）自动降级回纯文本评审。
    review_enable_images: bool = True
    review_figure_dpi: int = 130          # 原 PDF 整图裁切清晰度（DPI）
    review_max_images: int = 180          # 单篇送入模型的整图数量上限（DeepSeek Flash 上限 600）
    review_max_images_mb: float = 30.0    # 单次请求内联图片 Base64 总大小上限（留余量低于 48 MiB）
    review_image_detail: str = ''         # 可选 low / high / 留空（自动）

    # ==================== 事实核验 Agent（出报告前原 PDF 整页截图复核）====================
    # 启用后，在生成综合评议与 PDF 报告前，逐条把带定位的负面意见及对应原 PDF 整页截图发给 deepseek-flash 复核，
    # 发现明确事实/解析误判则直接丢弃，无误则保留。
    review_enable_verifier: bool = True
    verifier_dpi: int = 140               # 核验用原 PDF 整页截图清晰度（DPI）
    verifier_concurrency: int = 4         # 单篇论文内并发核验的意见条数上限
    verifier_max_pages_per_issue: int = 4 # 单条意见最多附带的定位页/相邻页截图数

    # ==================== 视觉模型（可选，兼容 OpenAI 接口）====================
    # 默认指向阿里云百炼 Qwen3-VL-Plus；留空 vlm_api_key 表示暂不启用图片理解/复核。
    vlm_api_key: str = ''
    vlm_base_url: str = 'https://dashscope.aliyuncs.com/compatible-mode/v1'
    vlm_model: str = 'qwen3-vl-plus'
    vlm_timeout_seconds: int = 120

    @property
    def db_path(self) -> Path:
        """实际使用的数据库路径。"""
        return self.database_path or self.data_dir / 'api.sqlite3'

    @property
    def allowed_hosts(self) -> list:
        """解析后的域名白名单（小写、去掉首尾空白和开头的点）。"""
        return [h.strip().lower().lstrip('.') for h in self.paper_url_allowed_hosts.split(',') if h.strip()]


# 全局配置对象，其他模块统一 from .config import settings 使用。
settings = Settings()
