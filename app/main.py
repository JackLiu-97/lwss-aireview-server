"""HTTP 接口层（FastAPI）。

只提供三个接口：
    POST /api/reviews                    新建评审任务：校验参数后写入队列，立即返回 task_id，不等待评审完成
    GET  /api/reviews/{task_id}          查询任务状态：是否完成、当前阶段、进度、排队位置；完成后附带结果文件路径
    GET  /api/reviews/{task_id}/logs     查询进度日志：任务跑到了第几步（下载、解析第几页、评审、综合评议……）

真正的评审工作不在接口里做，而是由 worker.py 中固定数量的后台线程从队列中取任务执行。
"""
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, HttpUrl

from .config import settings
from .db import Store
from .download import filename_from_url
from .models import ModelError, model_config
from .progress import live
from .standards import COMPLIANCE_VERSION, PROMPT_TEMPLATE_VERSION, STANDARD, MetadataError, validate_metadata
from .worker import WorkerPool

# 日志输出到标准输出，便于 Docker / K8s 收集。
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')

# 全局唯一的任务库与 Worker 线程池：整个进程共用一份。
store = Store(settings.db_path)
pool = WorkerPool(store, settings.max_workers)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """服务启动时拉起 Worker 线程；服务停止时把本进程正在跑的任务放回队列。"""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    pool.start()
    yield
    pool.stop()
    # 正常停止时立即释放任务，下次启动可以马上接着跑，不必等心跳超时。
    store.release(pool.instance)


app = FastAPI(title='论文 AI 评审服务', version='1.0.0', lifespan=lifespan,
              description='提交论文 PDF 地址 → MinerU 解析为 Markdown → DeepSeek 六维度评审 + 专项审查 + 综合评议。任务异步排队执行。')


def require_key(x_api_key: Optional[str] = Header(None)):
    """可选的接口鉴权：配置了 API_KEY 时，请求头 X-API-Key 必须与之一致；未配置时不校验。"""
    if settings.api_key and x_api_key != settings.api_key:
        raise HTTPException(401, '缺少或错误的 X-API-Key')


class ReviewCreate(BaseModel):
    """新建评审接口的请求体。"""
    # 论文 PDF 地址，服务端会直接下载；非 http/https 地址会被拒绝（返回 422）。
    paper_url: HttpUrl = Field(..., description='论文 PDF 的可直接下载地址（http/https）')
    # 论文背景参数，决定使用哪套学位要求与维度权重；校验规则见 standards.validate_metadata。
    metadata: Dict[str, Any] = Field(..., description='论文背景参数：title、degree_level、degree_category、discipline_category、major、completion_month',
                                     examples=[{'title': '论文标题', 'degree_level': 'master', 'degree_category': 'professional',
                                                'discipline_category': '08', 'major': '电子信息', 'completion_month': '2026-06'}])
    # 评审模型，留空使用配置里的 REVIEW_MODEL。
    model: Optional[str] = Field(None, description='评审模型：deepseek-flash 或 deepseek-v4-pro，留空使用 REVIEW_MODEL', examples=['deepseek-flash'])


def _task_out(row) -> Dict[str, Any]:
    """把数据库中的一行任务记录转换成状态接口的返回结构。"""
    report = settings.data_dir / 'tasks' / row['id'] / 'report.pdf'
    return {
        'task_id': row['id'],
        'status': row['status'],
        'done': row['status'] in ('succeeded', 'failed'),
        'report_path': str(report.resolve()) if row['status'] == 'succeeded' and report.is_file() else None,
        'error': row['error'],
    }


def _get(task_id: str):
    """按 id 取任务，不存在时返回 404。"""
    row = store.get(task_id)
    if not row:
        raise HTTPException(404, '任务不存在')
    return row


@app.post('/api/reviews', status_code=202, tags=['评审'], dependencies=[Depends(require_key)], summary='新建评审任务')
def create(req: ReviewCreate):
    """新建评审：只做参数校验和入队，毫秒级返回 202。

    这里用普通 def（不是 async def）：FastAPI 会把它放到线程池里执行，SQLite 写入不会阻塞事件循环。
    """
    if not settings.mineru_token:
        raise HTTPException(503, '论文解析服务（MINERU_TOKEN）尚未配置')
    url = str(req.paper_url)
    filename = filename_from_url(url)  # 论文标题留空时用文件名代替
    # 参数在提交时就校验，错误直接返回 400，而不是等任务跑起来才失败。
    try:
        metadata = validate_metadata(req.metadata, filename)
        config = model_config(req.model)
    except MetadataError as e:
        raise HTTPException(400, str(e))
    except ModelError as e:
        raise HTTPException(e.status or 400, str(e))
    task = {
        'id': str(uuid.uuid4()), 'paper_url': url, 'filename': filename,
        'model_id': config['selection_id'], 'model': config['model'],
        # 提交时固定标准版本、提示词模板与模型配置：之后服务升级或改配置，都不会改变这次评审的口径。
        'request': {'metadata': metadata, 'model_config': config, 'standard_id': STANDARD['id'],
                    'prompt_template_version': PROMPT_TEMPLATE_VERSION, 'compliance_version': COMPLIANCE_VERSION},
    }
    row = store.create(task, settings.max_queue_size)
    if row is None:
        # 排队任务数达到 MAX_QUEUE_SIZE 上限，拒绝新任务，调用方稍后重试。
        raise HTTPException(503, '任务队列已满，请稍后重试')
    # 唤醒空闲的 Worker 线程立即来领任务（不唤醒也会在 5 秒内轮询到）。
    pool.notify()
    return {'task_id': row['id'], 'status': row['status'],
            'queue_position': store.queue_position(row['seq']) if row['status'] == 'queued' else None}


@app.get('/api/reviews/{task_id}', tags=['评审'], dependencies=[Depends(require_key)], summary='查询任务状态与结果文件路径')
def status(task_id: str):
    """查询任务状态；任务成功后 report_path 为服务端结果文件路径。"""
    return _task_out(_get(task_id))


@app.get('/api/reviews/{task_id}/logs', tags=['评审'], dependencies=[Depends(require_key)], summary='查询任务进度日志')
def logs(task_id: str):
    """按时间顺序返回该任务的全部进度日志。"""
    row = _get(task_id)
    items = [dict(x) for x in store.events(task_id)]
    progress = live(row)
    return {
        'task_id': task_id, 'status': row['status'], 'stage': row['stage'],
        'message': row['message'], 'progress': progress['progress'],
        'queue_position': store.queue_position(row['seq']) if row['status'] == 'queued' else None,
        'elapsed_seconds': progress['elapsed_seconds'], 'eta_seconds': progress['eta_seconds'],
        'items': items,
    }
