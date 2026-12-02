"""全局服务配置模块：集中读取环境变量与运行目录下的 `.env` 文件（环境变量优先级更高）。

定位与使用方式：
- 本模块处于依赖图最底层，不依赖项目内任何其他业务模块；
- 变量名不区分大小写（例如字段 `max_workers` 对应环境变量 `MAX_WORKERS`）；
- MinerU 与 DeepSeek 的核心配置名与原 WenhengReview 项目保持兼容，旧 `.env` 可直接平滑复用；
- 其他模块统一通过 `from app.config import settings` 读取配置。
"""
from pathlib import Path
from typing import List, Optional

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """服务运行期配置项定义。"""

    # extra='ignore'：自动忽略 .env 中与本服务无关的外部变量（例如旧项目的 MYSQL_* 或历史预留变量）。
    model_config = SettingsConfigDict(env_file='.env', extra='ignore')

    # ==================== 1. 服务监听与持久化存储 ====================
    port: int = 8080  # HTTP 服务监听端口
    # 数据根目录：SQLite 数据库、下载的原版 PDF、MinerU 解析缓存、模型调用审计文件与最终报告均存于此；容器部署时必须挂载持久卷。
    data_dir: Path = Path('/app/data')
    # SQLite 数据库文件路径，留空时默认为 data_dir/api.sqlite3。
    # 注意：仅读取 API_DATABASE_PATH，刻意不读 DATABASE_PATH，防止误连原 Node 项目 .env 中的同名数据库配置。
    database_path: Optional[Path] = Field(None, validation_alias=AliasChoices('API_DATABASE_PATH'))
    # 可选接口鉴权密钥：非空时所有 /api/* 请求必须携带匹配的请求头 X-API-Key；留空表示不启用鉴权。
    api_key: str = ''

    # ==================== 2. 并发队列与故障恢复 ====================
    # 后台固定 Worker 线程数（即同一时刻最多同时执行多少篇论文评审，其余请求在 SQLite 队列中排队）。
    max_workers: int = 4
    # 队列中处于 queued 状态的任务数上限，超出后新建接口返回 HTTP 503 保护服务。
    max_queue_size: int = 10000
    # 执行中任务刷新数据库心跳的时间间隔（秒）。
    heartbeat_seconds: int = 30
    # 心跳超时阈值（秒）：超过该时长未更新心跳视为原执行者失联（如容器重启），由回收线程放回队列从检查点续跑。
    stale_task_seconds: int = 180
    # 网络抖动、HTTP 429 限流或 5xx 临时故障时的最大自动退避重试次数。
    transient_retries: int = 2

    # ==================== 3. 论文 PDF 下载安全 ====================
    max_download_bytes: int = 200 * 1024 * 1024  # 单篇论文 PDF 体积上限（默认 200 MiB）
    download_timeout_seconds: int = 120          # 下载单次请求超时时间（秒）
    # 是否允许访问内网/环回地址下载论文：默认禁止以防 SSRF 攻击；若论文存于内网 OSS / 文件服务可设为 True。
    allow_private_urls: bool = False
    # 允许下载的论文来源域名白名单（逗号分隔，自动匹配子域名）；留空表示不限制公网域名。
    paper_url_allowed_hosts: str = ''

    # ==================== 4. MinerU 云端解析 ====================
    mineru_token: str = ''
    mineru_api_base: str = 'https://mineru.net/api/v4'
    mineru_model_version: str = 'vlm'
    mineru_poll_seconds: float = 2.0             # 轮询云端解析进度的时间间隔（秒）
    mineru_timeout_seconds: int = 600            # 单篇论文云端解析最长等待时间（秒）

    # ==================== 5. DeepSeek 评审大模型 ====================
    # 请求未显式指定 model 时使用的默认模型 ID：deepseek-flash（支持原生视觉）或 deepseek-v4-pro（纯文本）。
    review_model: str = 'deepseek-flash'
    model_timeout_seconds: int = 1800            # 单次模型推理 HTTP 超时时间（秒，长论文深度思考耗时会较长）
    deepseek_api_key: str = ''
    deepseek_base_url: str = 'https://api.deepseek.com'
    deepseek_flash_model: str = 'deepseek-flash'
    deepseek_pro_model: str = 'deepseek-v4-pro'
    # 模型总上下文窗口预算（tokens）：整篇论文超过窗口时直接报错拒绝，绝不静默截断原文。
    deepseek_context_tokens: int = 1000000
    # 单次模型输出上限（tokens）：推理模型的思维链 token 同样计入该上限，过小会导致输出截断。
    deepseek_output_tokens: int = 384000

    # ==================== 6. 原排版整图多模态初审 ====================
    # 启用后，当所选评审模型支持原生视觉（如 deepseek-flash）时，自动从原 PDF 按排版裁切完整图表附在对应文本块下方送审；
    # 若选用不支持视觉的模型（如 deepseek-v4-pro），会自动平滑回退为纯文本评审。
    review_enable_images: bool = True
    review_figure_dpi: int = 130                 # 从原 PDF 裁切整图与图片表格时的渲染清晰度（DPI）
    review_max_images: int = 180                 # 单篇论文送入初审模型的整图数量上限
    review_max_images_mb: float = 30.0           # 单次请求内联图片 Base64 总体积上限（MiB，低于接口硬上限留足余量）
    review_image_detail: str = ''                # 图片分辨率档位：可选 low / high / 留空（由模型自动决定）

    # ==================== 7. 出报告前原 PDF 整页截图事实核验 Agent ====================
    # 启用后，在六维度初审完成、生成综合评议与 PDF 报告前，提取所有带定位的负面意见（major / minor），
    # 渲染原版 PDF 对应整页截图并发交由视觉模型复核客观事实：确属事实/解析误判则剔除并重算建议，无误则保留。
    review_enable_verifier: bool = True
    verifier_dpi: int = 140                      # 事实核验渲染原 PDF 整页截图的清晰度（DPI）
    verifier_concurrency: int = 4                # 单篇论文内并发核验意见的最大协程数
    verifier_max_pages_per_issue: int = 4        # 单条意见最多附带的定位页及跨页相邻页截图张数

    @property
    def db_path(self) -> Path:
        """实际生效的 SQLite 数据库文件路径。"""
        return self.database_path or self.data_dir / 'api.sqlite3'

    @property
    def allowed_hosts(self) -> List[str]:
        """规范化后的论文下载域名白名单列表（统一小写并去除首尾空白与前导点号）。"""
        return [h.strip().lower().lstrip('.') for h in self.paper_url_allowed_hosts.split(',') if h.strip()]


# 进程级单例配置对象
settings = Settings()
