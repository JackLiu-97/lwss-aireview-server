"""Step 3a 原版 PDF 文字层局部 Diff 补洞、跨页双向续接与符号校准单元测试。"""
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.parsing.symbol_calibrator import repair_blocks_with_pdf
from app.reporting.pdf_report import FONT


def test_pdf_repair_restores_dropped_refs_values_greek_and_keeps_real_typos(tmp_path):
    pdf_path = tmp_path / 'sample.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    y = 780
    for line in [
        '本研究综合采用多源观测及统计资料（表 2-1）。区域分析如下。',
        '图 1-2 展示了常见的两种机械驱动结构示意图。',
        '该试验组峰值流量可达 1.85 ml/min，末端位移约为 8 cm，满足设计指标。',
        '其中 1# 和 2# 测点均检出响应，实际原稿此处留空：真实为空 。',
        '图 3-1 试验台架结构模型',
        '阻尼比参数 ξ = 0.7',
        '本期营业收入为 1,250.50 万元，但另处原稿真写错为 2.345.67 万元。',
    ]:
        c.drawString(50, y, line)
        y -= 28
    c.showPage()
    c.save()

    blocks = [
        {'id': 'b1', 'type': 'text', 'page': 1, 'bbox': None, 'text': '本研究综合采用多源观测及统计资料（表 ）。区域分析如下。'},
        {'id': 'b2', 'type': 'text', 'page': 1, 'bbox': None, 'text': '图 展示了常见的两种机械驱动结构示意图。'},
        {'id': 'b3', 'type': 'text', 'page': 1, 'bbox': None, 'text': '该试验组峰值流量可达 ，末端位移约为cm，满足设计指标。'},
        {'id': 'b4', 'type': 'text', 'page': 1, 'bbox': None, 'text': '其中 和 测点均检出响应，实际原稿此处留空：真实为空 。'},
        {'id': 'b5', 'type': 'image', 'page': 1, 'bbox': None, 'text': '图 试验台架结构模型'},
        {'id': 'b6', 'type': 'table', 'page': 1, 'bbox': None, 'text': '<table><tr><td> $\\zeta = 0.7$ </td></tr></table>'},
        {'id': 'b7', 'type': 'text', 'page': 1, 'bbox': None, 'text': '本期营业收入为 1.250.50 万元，但另处原稿真写错为 2.345.67 万元。'},
    ]
    repaired, logs = repair_blocks_with_pdf(blocks, pdf_path)
    assert '（表 2-1）' in repaired[0]['text']
    assert repaired[1]['text'].startswith('图 1-2 展示了')
    assert '1.85 ml/min' in repaired[2]['text'] and '约为 8 cm' in repaired[2]['text']
    assert '1# 和 2#' in repaired[3]['text'] and '真实为空 。' in repaired[3]['text']
    assert repaired[4]['text'] == '图 3-1 试验台架结构模型'
    assert '\\xi = 0.7' in repaired[5]['text'] and '\\zeta' not in repaired[5]['text']
    assert '1,250.50' in repaired[6]['text'] and '2.345.67' in repaired[6]['text']
    assert len(logs) >= 7


def test_pdf_repair_diff_handles_general_gaps_acronyms_formulas_and_guardrails(tmp_path):
    pdf_path = tmp_path / 'diff_sample.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    y = 780
    for line in [
        '根据式（2-5）可知，本实验共 10 组样本，采集数据总量为 12000 条。',
        '当浓度由 0% 增加至 2% 时，特征指标 Ds 由 1.25 增至 1.84。',
        '本文采用 MODIS 遥感数据集进行验证，该方法已被广泛应用1，并在实践中推广。',
        '32',
        '从表 4.1 可以看出，模型在测试集上具有较高稳定性。',
    ]:
        c.drawString(50, y, line)
        y -= 28
    c.showPage()
    c.save()

    blocks = [
        {'id': 'b1', 'type': 'text', 'page': 1, 'bbox': None, 'text': '根据式（ ）可知，本实验共 组样本，采集数据总量为 条。'},
        {'id': 'b2', 'type': 'text', 'page': 1, 'bbox': None, 'text': '当浓度由 增加至 时，特征指标 $D_s$ 由 增至 。'},
        {'id': 'b3', 'type': 'text', 'page': 1, 'bbox': None, 'text': '本文采用 M0DIS 遥感数据集进行验证，该方法已被广泛应用，并在实践中推广。'},
        {'id': 'b4', 'type': 'text', 'page': 1, 'bbox': None, 'text': '从可以看出，模型在测试集上具有较高稳定性。'},
        {'id': 'b5', 'type': 'table', 'page': 1, 'bbox': None, 'text': '<table><tr><td>M0DIS</td></tr></table>'},
    ]
    repaired, _ = repair_blocks_with_pdf(blocks, pdf_path)
    assert repaired[0]['text'] == '根据式（2-5）可知，本实验共 10 组样本，采集数据总量为 12000 条。'
    assert '$D_s$' in repaired[1]['text']
    assert '由 0% 增加至 2% 时' in repaired[1]['text'] and '由 1.25 增至 1.84。' in repaired[1]['text']
    assert 'MODIS' in repaired[2]['text'] and 'M0DIS' not in repaired[2]['text']
    assert '广泛应用，并在' in repaired[2]['text']
    assert '从表 4.1 可以看出' in repaired[3]['text']
    assert '<td>MODIS</td>' in repaired[4]['text']


def test_cross_page_bidirectional_stitching_and_page_number_guard(tmp_path):
    pdf_path = tmp_path / 'cross_page.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    c.drawString(50, 760, '（3）前文已完成第一阶段稳定性测试并得出明确结论。')
    c.drawString(50, 730, '（4）动态响应峰值的主要影响因素包括激励频率与阻尼系数。')
    c.drawString(50, 700, '相比之下，空间分布呈现明显异质性特征。从图 2-15')
    c.showPage()
    c.setFont(FONT, 11)
    c.drawString(50, 780, '52')
    c.drawString(50, 750, '的空间分布来看，高值区域覆盖面积比例显著增加，并在多区域表现出一致趋势。')
    c.drawString(50, 720, '此外在后续验证阶段中，输入幅值与边界条件共同决定了峰值演化规律，')
    c.drawString(50, 690, '且不同工况下响应峰值呈现清晰的非线性变化特征，可用于设计校核。')
    c.showPage()
    c.save()

    blocks = [
        {
            'id': 'b1',
            'type': 'text',
            'page': 1,
            'bbox': None,
            'text': '（ ）动态响应峰值的主要影响因素包括激励频率与阻尼系数。此外在后续验证阶段中，输入幅值与边界条件共同决定了峰值演化规律，且不同工况下响应峰值呈现清晰的非线性变化特征，可用于设计校核。',
        },
        {
            'id': 'b2',
            'type': 'text',
            'page': 1,
            'bbox': None,
            'text': '相比之下，空间分布呈现明显异质性特征。从图 2-15 的空间分布来看，高值区域覆盖面积比例显著增加，并在多区域表现出一致趋势。',
        },
    ]
    repaired, _ = repair_blocks_with_pdf(blocks, pdf_path)
    assert repaired[0]['text'].startswith('（4）动态响应峰值')
    assert '图 2-15 ' in repaired[1]['text'] and '图 2-152' not in repaired[1]['text']
