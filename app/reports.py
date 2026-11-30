"""将评审结果排版为中文 PDF；嵌入字体，支持无系统字体的容器。"""
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer

FONT = 'ReviewChinese'
pdfmetrics.registerFont(TTFont(FONT, str(Path(__file__).resolve().parent.parent / 'assets/fonts/NotoSansSC-Regular.ttf')))


def generate_report(result: dict, destination: Path) -> Path:
    """完整生成后原子替换目标文件，失败时不发布半成品。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix('.pdf.tmp')
    body = ParagraphStyle('body', fontName=FONT, fontSize=10, leading=17, spaceAfter=7, wordWrap='CJK')
    heading = ParagraphStyle('heading', parent=body, fontSize=15, leading=23, spaceBefore=17, spaceAfter=10, textColor=colors.HexColor('#194C68'), keepWithNext=True)
    title = ParagraphStyle('title', parent=heading, fontSize=23, leading=32)
    story = []

    def add(value, style=body):
        text = str(value if value is not None else '材料不足')
        # 模型文本仅作为文本处理，禁止注入 ReportLab 标记。
        text = ''.join(c for c in text if ord(c) >= 32 or c in '\n\t')
        story.append(Paragraph(escape(text).replace('\n', '<br/>'), style))

    def evidence(items):
        for item in items:
            quote = item.get('quote') or item.get('text', '')
            add(f"证据 [{item.get('id', '')}] · PDF 页码 {item.get('page') or '未知'}：{quote}")

    add('论文 AI 评审报告', title)
    meta = result['metadata']
    add(meta.get('title', ''), heading)
    add(f"任务编号：{result['task_id']}")
    from .standards import describe_metadata
    labels = describe_metadata(meta)
    add(f"学位：{labels['degree']}　学科：{labels['discipline']}　专业：{labels['major']}")
    add(f"完成年月：{meta.get('completion_month', '')}　模型：{result['model']['id']}")
    standard = result['standard']
    add(f"评审标准：{standard['name']}（{standard['version']}）")
    if result.get('validation_warnings'):
        add('结果校验说明', heading)
        for warning in result['validation_warnings']:
            add(warning)
    add('一、评审结论', heading)
    add(f"总分：{result.get('total_score') if result.get('total_score') is not None else '材料不足'}　等级：{result.get('grade') or '未定级'}")
    add(f"建议：{result['recommendation']}")
    add(result.get('recommendation_reason', ''))
    add(result.get('overall_summary', ''))
    for key, label in [('strengths', '主要优点'), ('limitations', '主要局限')]:
        add(label, heading)
        for index, item in enumerate(result.get(key, []), 1):
            add(f'{index}. {item}')
    add('二、六维度详细评审', heading)
    for review in result['reviews']:
        add(f"{review['dimension']} · 得分 {review.get('score') if review.get('score') is not None else '材料不足'} · 权重 {review['weight']}%", heading)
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
            evidence(issue.get('evidence', []))
    add('三、专项审查', heading)
    for check in result.get('compliance', []):
        status = {'pass': '符合', 'concern': '存疑', 'fail': '不符合', 'insufficient': '材料不足'}.get(check['status'], check['status'])
        add(f"{check['name']}：{status}", heading)
        add(check['finding'])
        evidence(check.get('evidence', []))
    add('四、修改清单', heading)
    for item in result.get('revision_plan', []):
        priority = {'high': '高', 'medium': '中', 'low': '低'}[item['priority']]
        add(f"[{priority}优先级] {item['title']}", heading)
        add(item['action'])
        add('关联意见：' + '、'.join(item['issue_ids']))
    story.append(Spacer(1, 15))
    add('本报告为 AI 辅助评审结果，供人工审阅参考。')

    def footer(canvas, doc):
        canvas.setFont(FONT, 8)
        canvas.setFillColor(colors.HexColor('#637785'))
        canvas.drawString(48, 28, '论文 AI 评审报告')
        canvas.drawRightString(A4[0] - 48, 28, f'第 {doc.page} 页')

    try:
        SimpleDocTemplate(str(temporary), pagesize=A4, rightMargin=48, leftMargin=48,
                          topMargin=42, bottomMargin=48, title=meta.get('title', '评审报告'),
                          author='论文 AI 评审服务').build(story, onFirstPage=footer, onLaterPages=footer)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
