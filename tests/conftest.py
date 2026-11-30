import os
import sys
import tempfile
from pathlib import Path

# 测试使用独立数据目录与假密钥；环境变量优先于 .env，不会调用真实的 MinerU 或模型服务。
_tmp = tempfile.mkdtemp(prefix='aireview-test-')
os.environ.update({
    'DATA_DIR': _tmp, 'API_DATABASE_PATH': str(Path(_tmp) / 'test.sqlite3'), 'MAX_WORKERS': '2',
    'MINERU_TOKEN': 'test-mineru', 'DEEPSEEK_API_KEY': 'test-deepseek', 
    'API_KEY': '', 'REVIEW_MODEL': 'deepseek-flash',
    'HEARTBEAT_SECONDS': '1', 'STALE_TASK_SECONDS': '3', 'TRANSIENT_RETRIES': '1',
    'DEEPSEEK_CONTEXT_TOKENS': '1000000', 'DEEPSEEK_OUTPUT_TOKENS': '12000', 'DEEPSEEK_FLASH_MODEL': 'deepseek-flash', 'DEEPSEEK_PRO_MODEL': 'deepseek-v4-pro',
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
