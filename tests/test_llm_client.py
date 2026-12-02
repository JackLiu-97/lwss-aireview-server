"""大模型客户端、上下文预算守卫、多模态图片编码与错误脱敏单元测试。"""
import json

import httpx
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.common.errors import is_transient, safe_error
from app.common.pdf_engine import render_pdf_page_png
from app.config import settings
from app.review import llm_client
from app.review.llm_client import ContextTooLarge, ModelError
from tests.helpers import run_async, use_transport

CONFIG = {
    'selection_id': 'deepseek-flash',
    'model': 'deepseek-flash',
    'supports_vision': True,
    'base_url': 'https://api.deepseek.com',
    'context_tokens': 100000,
    'output_tokens': 1000,
}


def test_deepseek_ok_and_truncated(monkeypatch):
    replies = iter([
        {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"a":1}'}}], 'usage': {'prompt_tokens': 3}},
        {'choices': [{'finish_reason': 'length', 'message': {'content': '{"a'}}], 'usage': {'completion_tokens': 1000}},
    ])

    def handler(req):
        body = json.loads(req.content)
        assert body['model'] == 'deepseek-flash' and body['max_tokens'] == 1000 and body['response_format'] == {'type': 'json_object'}
        return httpx.Response(200, json=next(replies))

    use_transport(monkeypatch, llm_client, handler)
    usage = []
    assert run_async(llm_client.call_model('p', CONFIG, usage.append)) == '{"a":1}' and usage == [{'prompt_tokens': 3}]
    with pytest.raises(ModelError) as exc:
        run_async(llm_client.call_model('p', CONFIG))
    assert exc.value.validation and '输出不完整' in str(exc.value)


def test_deepseek_rate_limit_is_transient(monkeypatch):
    use_transport(monkeypatch, llm_client, lambda req: httpx.Response(429, text='slow down'))
    with pytest.raises(ModelError) as exc:
        run_async(llm_client.call_model('p', CONFIG))
    assert is_transient(exc.value)


def test_context_budget_is_enforced():
    with pytest.raises(ContextTooLarge):
        llm_client.check_context('字' * 40000, CONFIG)


def test_safe_error_redacts_secrets(monkeypatch):
    monkeypatch.setattr(settings, 'deepseek_api_key', 'sk-secret-123')
    assert 'sk-secret-123' not in safe_error(RuntimeError('bad key sk-secret-123; Authorization: Bearer abc.def'))


def test_multimodal_images_and_pdf_render(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'deepseek_api_key', 'k-test')
    monkeypatch.setattr(settings, 'deepseek_base_url', 'https://api.deepseek.com')
    monkeypatch.setattr(settings, 'deepseek_flash_model', 'deepseek-flash')
    monkeypatch.setattr(settings, 'deepseek_pro_model', 'deepseek-v4-pro')

    pdf_path = tmp_path / 'one.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.drawString(72, 720, 'Hello Vision')
    c.showPage()
    c.save()
    png_bytes = render_pdf_page_png(pdf_path, 1, dpi=72)
    assert png_bytes.startswith(b'\x89PNG\r\n\x1a\n')

    assert llm_client.build_user_content('纯文本') == '纯文本'
    parts = llm_client.build_user_content(
        '请看图',
        [{'image': png_bytes, 'caption': '第1页截图', 'detail': 'low'}, 'https://example.com/chart.png'],
    )
    assert isinstance(parts, list) and parts[0] == {'type': 'text', 'text': '请看图'}
    assert parts[1] == {'type': 'text', 'text': '第1页截图'}
    assert parts[2]['type'] == 'image_url' and parts[2]['image_url']['url'].startswith('data:image/png;base64,')
    assert parts[2]['image_url']['detail'] == 'low'
    assert parts[3] == {'type': 'image_url', 'image_url': {'url': 'https://example.com/chart.png'}}

    captured = {}

    def handler(req):
        captured['body'] = json.loads(req.content)
        return httpx.Response(200, json={
            'choices': [{'finish_reason': 'stop', 'message': {'content': '图里是测试文字'}}],
            'usage': {'prompt_tokens': 120, 'completion_tokens': 15},
        })

    use_transport(monkeypatch, llm_client, handler)
    out = run_async(llm_client.describe_images('描述此图', [png_bytes], image_detail='high'))
    assert out == '图里是测试文字'
    assert captured['body']['model'] == 'deepseek-flash'
    assert 'response_format' not in captured['body']
    msg_content = captured['body']['messages'][0]['content']
    assert isinstance(msg_content, list) and msg_content[1]['type'] == 'image_url'
    assert msg_content[1]['image_url']['detail'] == 'high'

    pro_cfg = llm_client.model_config('deepseek-v4-pro')
    with pytest.raises(ModelError, match='不支持图片输入'):
        run_async(llm_client.call_model('请看图', pro_cfg, images=[png_bytes], json_mode=False))
