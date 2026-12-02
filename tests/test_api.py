import hashlib
import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.main import app, store
from app.runtime.store import Lost
from tests.helpers import BLOCKS, METADATA, detailed_raw, synthesis_raw

state = {'running': 0, 'peak': 0, 'parses': 0, 'fail_once': set()}
lock = threading.Lock()


async def fake_download(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b'%PDF-1.7 fake')
    return hashlib.sha256(url.encode()).hexdigest()


async def fake_parse(pdf, target, progress):
    with lock:
        state['parses'] += 1
    progress('MinerU 正在解析：已完成 1 / 2 页', 0.5)
    target.mkdir(parents=True, exist_ok=True)
    (target / 'paper.md').write_text('# 测试论文\n', encoding='utf-8')
    (target / 'blocks.json').write_text(json.dumps(BLOCKS, ensure_ascii=False), encoding='utf-8')
    return {'blocks': BLOCKS, 'markdown_path': str(target / 'paper.md')}


async def fake_model(prompt, config, on_usage=None):
    import asyncio
    with lock:
        state['running'] += 1
        state['peak'] = max(state['peak'], state['running'])
    try:
        await asyncio.sleep(0.3)
        on_usage and on_usage({'prompt_tokens': 10, 'completion_tokens': 5})
        if prompt.startswith('你是一名严谨的学位论文评审专家'):
            raw = detailed_raw(['b1'])
            if 'bad-json' in prompt and 'bad-json' not in state['fail_once']:
                state['fail_once'].add('bad-json')
                raw['dimensions'].pop()  # 第一次输出缺维度，触发纠错
            return json.dumps(raw, ensure_ascii=False)
        detailed = pipeline.validate_detailed(detailed_raw(['b1']), BLOCKS, METADATA, prompt.split('"id":"')[1].rsplit('-', 2)[0])
        return json.dumps(synthesis_raw(detailed), ensure_ascii=False)
    finally:
        with lock:
            state['running'] -= 1


@pytest.fixture(scope='module')
def client():
    mp = pytest.MonkeyPatch()
    mp.setattr(pipeline, 'download_pdf', fake_download)
    mp.setattr(pipeline, 'parse_pdf', fake_parse)
    mp.setattr(pipeline, 'call_model', fake_model)
    with TestClient(app) as c:
        yield c
    mp.undo()


def wait_done(client, task_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f'/api/reviews/{task_id}').json()
        if body['done']:
            return client.get(f'/api/reviews/{task_id}').json()
        time.sleep(0.1)
    raise AssertionError('任务未在规定时间内完成')


def test_rejects_bad_input(client):
    assert client.post('/api/reviews', json={'paper_url': 'https://e.com/a.pdf', 'metadata': {}}).status_code == 400
    r = client.post('/api/reviews', json={'paper_url': 'https://e.com/a.pdf', 'metadata': METADATA, 'model': 'nope'})
    assert r.status_code == 400 and '不支持的评审模型' in r.json()['detail']
    pro = client.post('/api/reviews', json={'paper_url': 'https://e.com/a.pdf', 'metadata': METADATA, 'model': 'deepseek-v4-pro'})
    assert pro.status_code == 202
    assert wait_done(client, pro.json()['task_id'])['status'] == 'succeeded'
    assert store.get(pro.json()['task_id'])['model_id'] == 'deepseek-v4-pro'
    assert client.post('/api/reviews', json={'paper_url': 'ftp://e.com/a.pdf', 'metadata': METADATA}).status_code == 422
    assert client.get('/api/reviews/missing').status_code == 404


def test_only_three_endpoints_exist(client):
    schema = client.get('/openapi.json').json()
    assert 'external_id' not in schema['components']['schemas']['ReviewCreate']['properties']
    for path in ('/api/reviews/{task_id}', '/api/reviews/{task_id}/logs'):
        assert all(p['in'] != 'query' for p in schema['paths'][path]['get']['parameters'])
    paths = sorted(schema['paths'])
    assert paths == ['/api/reviews', '/api/reviews/{task_id}', '/api/reviews/{task_id}/logs']


def test_many_requests_are_queued_and_run_with_bounded_concurrency(client):
    parses_before = state['parses']
    ids = []
    for i in range(6):
        r = client.post('/api/reviews', json={'paper_url': f'https://files.example.com/p{i % 3}.pdf', 'metadata': METADATA})
        assert r.status_code == 202
        ids.append(r.json()['task_id'])
    results = [wait_done(client, t) for t in ids]
    assert all(r['status'] == 'succeeded' for r in results), [r['error'] for r in results]
    assert state['peak'] == 2  # MAX_WORKERS=2：6 个任务排队执行，最多同时 2 个
    assert state['parses'] - parses_before == 3  # 3 份不同的 PDF、6 个任务：相同 PDF 只解析一次
    assert all(set(r) == {'task_id', 'status', 'done', 'report_path', 'error'} for r in results)
    report = Path(results[0]['report_path'])
    assert report.name == 'report.pdf' and report.read_bytes().startswith(b'%PDF-')
    result = json.loads(report.with_name('result.json').read_text())
    assert result['total_score'] == 80 and result['recommendation'] == '修改后答辩'
    assert result['paper']['block_count'] == 2 and result['overall_summary'] == '综合'
    assert result['usage']['reviewing']['calls'] == 1

    logs = client.get(f'/api/reviews/{ids[0]}/logs').json()
    assert set(logs) == {'task_id', 'status', 'stage', 'message', 'progress', 'queue_position', 'elapsed_seconds', 'eta_seconds', 'items'}
    assert logs['progress'] == 100 and logs['queue_position'] is None
    assert logs['elapsed_seconds'] >= 0 and logs['eta_seconds'] is None
    messages = [x['message'] for x in logs['items']]
    assert messages[0] == '已加入评审队列' and messages[-1] == '评审完成'
    assert any('MinerU 正在解析' in m or '复用' in m for m in messages)
    assert any(m.startswith('六维度评审完成') for m in messages)
    progress = [x['progress'] for x in logs['items'] if x['progress'] is not None]
    assert progress == sorted(progress), '进度不能倒退'
    assert 'next_after' not in logs
    for i in range(205):
        store.log(ids[0], f'additional-{i}')
    all_logs = client.get(f'/api/reviews/{ids[0]}/logs').json()['items']
    assert len(all_logs) == len(logs['items']) + 205
    assert all_logs[-1]['message'] == 'additional-204'

    # Markdown 保存在数据目录的 parses/<sha256>/paper.md。
    assert Path(result['paper']['markdown_path']).read_text(encoding='utf-8').startswith('# 测试论文')


def test_each_submission_creates_a_new_task(client):
    body = {'paper_url': 'https://files.example.com/x.pdf', 'metadata': METADATA}
    a, b = client.post('/api/reviews', json=body).json(), client.post('/api/reviews', json=body).json()
    assert a['task_id'] != b['task_id']
    assert 'created' not in a
    wait_done(client, a['task_id'])
    wait_done(client, b['task_id'])


def test_invalid_model_output_is_corrected_once(client):
    meta = {**METADATA, 'title': 'bad-json'}
    task_id = client.post('/api/reviews', json={'paper_url': 'https://files.example.com/bad.pdf', 'metadata': meta}).json()['task_id']
    assert wait_done(client, task_id)['status'] == 'succeeded'
    messages = [x['message'] for x in client.get(f'/api/reviews/{task_id}/logs').json()['items']]
    assert any('正在让模型纠正' in m for m in messages)


def test_stale_running_task_is_requeued_and_old_worker_is_fenced():
    store.create({'id': 'stale-1', 'paper_url': 'https://e.com/s.pdf', 'model_id': 'deepseek-flash', 'model': 'deepseek-flash',
                  'request': {'metadata': METADATA}}, 100)
    # 直接领取并伪造一个早已失联的心跳。
    with store._tx() as c:
        c.execute("UPDATE tasks SET status='running', worker_id='dead:1', heartbeat_at='2000-01-01T00:00:00+00:00' WHERE id='stale-1'")
    assert 'stale-1' in store.requeue_stale(60)
    assert store.get('stale-1')['status'] == 'queued'
    with pytest.raises(Lost):
        store.update('stale-1', 'dead:1', message='旧 Worker 的写入应被拒绝')

