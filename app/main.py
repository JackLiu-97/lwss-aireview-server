"""FastAPI HTTP 接口入口模块。

严格只对外提供以下三个接口（接口路径、参数结构与响应字段保持稳定契约）：
1. `POST /api/reviews`                新建评审任务：同步校验论文背景参数与模型配置，写入 SQLite 队列后毫秒级返回 `202`；
2. `GET  /api/reviews/{task_id}`      查询任务状态：返回排队/运行/成功/失败状态，成功后返回服务端 `report.pdf` 绝对路径；
3. `GET  /api/reviews/{task_id}/logs` 查询实时进度与全部事件日志：返回当前阶段、平滑插值总进度、排队位次、已耗时与预计剩余秒数。

实际耗时的下载、解析、大模型评审与报告生成均由 `runtime.worker.WorkerPool` 后台固定线程池异步执行。
"""
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, HttpUrl

from .config import settings
from .parsing.downloader import filename_from_url
from .pipeline import execute
from .review.llm_client import ModelError, model_config
from .review.standards import (
    COMPLIANCE_VERSION,
    PROMPT_TEMPLATE_VERSION,
    STANDARD,
    MetadataError,
    validate_metadata,
)
from .runtime.progress import live
from .runtime.store import Store
from .runtime.worker import WorkerPool

# 统一日志输出至标准输出流，方便容器编排平台采集。
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')

# 进程级全局唯一的 SQLite 存储对象与后台固定大小 Worker 线程池。
store = Store(settings.db_path)
pool = WorkerPool(store, settings.max_workers, execute)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """应用生命周期钩子：启动时拉起后台 Worker 线程；停机时优雅释放本进程正在执行的任务回队列。"""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    pool.start()
    yield
    pool.stop()
    store.release(pool.instance)


app = FastAPI(
    title='论文 AI 评审服务',
    version='1.0.0',
    lifespan=lifespan,
    description='提交论文 PDF 地址 → MinerU 解析与原 PDF 校准 → 多模态六维度评审 + 事实核验 + 综合评议 → 生成 PDF 报告。任务异步排队执行。',
)


def require_key(x_api_key: Optional[str] = Header(None)) -> None:
    """可选 API Key 鉴权依赖：配置了 `API_KEY` 时强制核对请求头 `X-API-Key`；未配置时放行。"""
    if settings.api_key and x_api_key != settings.api_key:
        raise HTTPException(401, '缺少或错误的 X-API-Key')


class ReviewCreate(BaseModel):
    """新建论文评审任务的 JSON 请求体结构。"""

    paper_url: HttpUrl = Field(..., description='论文 PDF 的可直接下载地址（http/https）')
    metadata: Dict[str, Any] = Field(
        ...,
        description='论文背景参数：title、degree_level、degree_category、discipline_category、major、completion_month',
        examples=[{
            'title': '论文标题',
            'degree_level': 'master',
            'degree_category': 'professional',
            'discipline_category': '08',
            'major': '电子信息',
            'completion_month': '2026-06',
        }],
    )
    model: Optional[str] = Field(
        None,
        description='评审模型：deepseek-flash 或 deepseek-v4-pro，留空使用 REVIEW_MODEL',
        examples=['deepseek-flash'],
    )


def _task_out(row: Any) -> Dict[str, Any]:
    """将数据库任务行格式化为状态查询接口的精简 5 字段响应字典。"""
    report = settings.data_dir / 'tasks' / row['id'] / 'report.pdf'
    return {
        'task_id': row['id'],
        'status': row['status'],
        'done': row['status'] in ('succeeded', 'failed'),
        'report_path': str(report.resolve()) if row['status'] == 'succeeded' and report.is_file() else None,
        'error': row['error'],
    }


def _get_or_404(task_id: str) -> Any:
    """按 `task_id` 读取任务行，不存在时抛出 HTTP 404。"""
    row = store.get(task_id)
    if not row:
        raise HTTPException(404, '任务不存在')
    return row


@app.post('/api/reviews', status_code=202, tags=['评审'], dependencies=[Depends(require_key)], summary='新建评审任务')
def create(req: ReviewCreate):
    """新建评审任务：前置校验配置与参数并写入排队表，毫秒级返回 HTTP 202。"""
    if not settings.mineru_token:
        raise HTTPException(503, '论文解析服务（MINERU_TOKEN）尚未配置')

    url = str(req.paper_url)
    filename = filename_from_url(url)
    try:
        metadata = validate_metadata(req.metadata, filename)
        config = model_config(req.model)
    except MetadataError as exc:
        raise HTTPException(400, str(exc))
    except ModelError as exc:
        raise HTTPException(exc.status or 400, str(exc))

    task = {
        'id': str(uuid.uuid4()),
        'paper_url': url,
        'filename': filename,
        'model_id': config['selection_id'],
        'model': config['model'],
        # 在入队时刻固化标准版本与模型配置快照，确保后续环境变量变更不影响在途任务口径。
        'request': {
            'metadata': metadata,
            'model_config': config,
            'standard_id': STANDARD['id'],
            'prompt_template_version': PROMPT_TEMPLATE_VERSION,
            'compliance_version': COMPLIANCE_VERSION,
        },
    }
    row = store.create(task, settings.max_queue_size)
    if row is None:
        raise HTTPException(503, '任务队列已满，请稍后重试')

    pool.notify()
    return {
        'task_id': row['id'],
        'status': row['status'],
        'queue_position': store.queue_position(row['seq']) if row['status'] == 'queued' else None,
    }


@app.get('/api/reviews/{task_id}', tags=['评审'], dependencies=[Depends(require_key)], summary='查询任务状态与结果文件路径')
def status(task_id: str):
    """查询任务当前状态与成功后的服务端 PDF 评审报告文件路径。"""
    return _task_out(_get_or_404(task_id))


@app.get('/api/reviews/{task_id}/logs', tags=['评审'], dependencies=[Depends(require_key)], summary='查询任务进度日志')
def logs(task_id: str):
    """查询任务的实时阶段、进度百分比、预计剩余时间及按顺序排列的全量日志。"""
    row = _get_or_404(task_id)
    items = [dict(x) for x in store.events(task_id)]
    progress = live(row)
    return {
        'task_id': task_id,
        'status': row['status'],
        'stage': row['stage'],
        'message': row['message'],
        'progress': progress['progress'],
        'queue_position': store.queue_position(row['seq']) if row['status'] == 'queued' else None,
        'elapsed_seconds': progress['elapsed_seconds'],
        'eta_seconds': progress['eta_seconds'],
        'items': items,
    }
