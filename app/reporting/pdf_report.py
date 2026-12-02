"""Step 7 · 中文排版 PDF 评审报告生成器（基于 ReportLab）。

职责与安全措施：
- 内嵌仓库自带的 `NotoSansSC-Regular.ttf` 思源黑体字库，确保在无中文字体的精简 Linux 容器内同样正常渲染；
- 对所有来自模型输出或论文标题的字符串统一做 XML 实体转义与不可见控制字符清洗，防止恶意文本注入 ReportLab 富文本标签导致崩溃；
- 先渲染到 `.pdf.tmp` 临时文件，完整落盘后再原子替换目标 `report.pdf`，杜绝向外暴露损坏半成品。
"""
from pathlib import Path
from typing import Any, Dict, Iterable
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from ..review.standards import describe_metadata

FONT = 'ReviewChinese'
_FONT_FILE = Path(__file__).resolve().parents[2] / 'assets/fonts/NotoSansSC-Regular.ttf'
pdfmetrics.registerFont(TTFont(FONT, str(_FONT_FILE)))


def generate_report(result: Dict[str, Any], destination: Path) -> Path:
    """将完整评审结果字典排版渲染为 A4 中文 PDF 报告并原子写入 `destination`。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix('.pdf.tmp')

    body = ParagraphStyle('body', fontName=FONT, fontSize=10, leading=17, spaceAfter=7, wordWrap='CJK')
    heading = ParagraphStyle(
        'heading',
        parent=body,
        fontSize=15,
        leading=23,
        spaceBefore=17,
        spaceAfter=10,
        textColor=colors.HexColor('#194C68'),
        keepWithNext=True,
    )
    title = ParagraphStyle('title', parent=heading, fontSize=23, leading=32)
    story = []

    def add(value: Any, style: ParagraphStyle = body) -> None:
        text = str(value if value is not None else '材料不足')
        text = ''.join(c for c in text if ord(c) >= 32 or c in '\n\t')
        story.append(Paragraph(escape(text).replace('\n', '<br/>'), style))

    def render_evidence(items: Iterable[Dict[str, Any]]) -> None:
        for item in items:
            quote = item.get('quote') or item.get('text', '')
            add(f"证据 [{item.get('id', '')}] · PDF 页码 {item.get('page') or '未知'}：{quote}")

    # 1. 报告头部与论文基本信息
    add('论文 AI 评审报告', title)
    meta = result['metadata']
    add(meta.get('title', ''), heading)
    add(f"任务编号：{result['task_id']}")
    labels = describe_metadata(meta)
    add(f"学位：{labels['degree']}　学科：{labels['discipline']}　专业：{labels['major']}")
    add(f"完成年月：{meta.get('completion_month', '')}　模型：{result['model']['id']}")
    standard = result['standard']
    add(f"评审标准：{standard['name']}（{standard['version']}）")

    if result.get('validation_warnings'):
        add('结果校验说明', heading)
        for warning in result['validation_warnings']:
            add(warning)

    # 2. 总体评审结论、主要优点与主要局限
    add('一、评审结论', heading)
    score_label = result.get('total_score') if result.get('total_score') is not None else '材料不足'
    add(f"总分：{score_label}　等级：{result.get('grade') or '未定级'}")
    add(f"建议：{result['recommendation']}")
    add(result.get('recommendation_reason', ''))
    add(result.get('overall_summary', ''))
    for key, label in [('strengths', '主要优点'), ('limitations', '主要局限')]:
        add(label, heading)
        for index, item in enumerate(result.get(key, []), 1):
            add(f'{index}. {item}')

    # 3. 六个维度详细评分与定位意见
    add('二、六维度详细评审', heading)
    for review in result['reviews']:
        dim_score = review.get('score') if review.get('score') is not None else '材料不足'
        add(f"{review['dimension']} · 得分 {dim_score} · 权重 {review['weight']}%", heading)
        add(review['summary'])
        for criterion in review['criteria']:
            add(f"{criterion['code']} · {criterion.get('score')} 分：{criterion['reason']}")
            add('证据编号：' + '、'.join(criterion.get('evidence_ids', [])))
        for issue in review['issues']:
            severity = {'major': '主要问题', 'minor': '次要问题', 'positive': '优点'}.get(issue['severity'], issue['severity'])
            add(f"[{severity}] {issue['title']}", heading)
            add(f"意见编号：{issue['id']}")
            add(issue['detail'])
            add('修改建议：' + issue['suggestion'])
            render_evidence(issue.get('evidence', []))

    # 4. 专项审查
    add('三、专项审查', heading)
    for check in result.get('compliance', []):
        status = {'pass': '符合', 'concern': '存疑', 'fail': '不符合', 'insufficient': '材料不足'}.get(check['status'], check['status'])
        add(f"{check['name']}：{status}", heading)
        add(check['finding'])
        render_evidence(check.get('evidence', []))

    # 5. 按优先级排序的可执行修改清单
    add('四、修改清单', heading)
    for item in result.get('revision_plan', []):
        priority = {'high': '高', 'medium': '中', 'low': '低'}[item['priority']]
        add(f"[{priority}优先级] {item['title']}", heading)
        add(item['action'])
        add('关联意见：' + '、'.join(item['issue_ids']))

    story.append(Spacer(1, 15))
    add('本报告为 AI 辅助评审结果，供人工审阅参考。')

    def _draw_footer(canvas, doc) -> None:
        canvas.setFont(FONT, 8)
        canvas.setFillColor(colors.HexColor('#637785'))
        canvas.drawString(48, 28, '论文 AI 评审报告')
        canvas.drawRightString(A4[0] - 48, 28, f'第 {doc.page} 页')

    try:
        SimpleDocTemplate(
            str(temporary),
            pagesize=A4,
            rightMargin=48,
            leftMargin=48,
            topMargin=42,
            bottomMargin=48,
            title=meta.get('title', '评审报告'),
            author='论文 AI 评审服务',
        ).build(story, onFirstPage=_draw_footer, onLaterPages=_draw_footer)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
