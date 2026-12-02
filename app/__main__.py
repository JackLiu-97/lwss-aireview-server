"""服务单进程启动入口：`python -m app`。

部署约束：
- 必须以单进程模式运行，实际任务并发数统一由配置项 `MAX_WORKERS` 控制的后台线程池决定；
- 请勿添加 `uvicorn --workers N` 多进程参数，否则每个子进程会各自拉起一组 Worker 线程池导致并发成倍放大。
"""
import uvicorn

from .config import settings

uvicorn.run('app.main:app', host='0.0.0.0', port=settings.port)
