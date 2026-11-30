FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/app/data PORT=8080
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY assets/fonts ./assets/fonts
# 数据库、论文 PDF、MinerU 结果（Markdown）与模型输出都在这里，部署时必须挂载持久卷。
VOLUME /app/data
EXPOSE 8080
# 单进程运行；并发由 MAX_WORKERS 个 Worker 线程控制。
CMD ["python", "-m", "app"]
