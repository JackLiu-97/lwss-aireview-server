"""启动入口：python -m app

必须单进程运行：并发由 MAX_WORKERS 个 Worker 线程控制，不要用 uvicorn --workers 开多个进程
（多个进程会各自启动一组 Worker，实际并发数会成倍增加）。
"""
import uvicorn

from .config import settings

uvicorn.run('app.main:app', host='0.0.0.0', port=settings.port)
