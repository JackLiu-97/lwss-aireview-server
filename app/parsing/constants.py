"""解析与校准层共享常量及通用异常定义。

设计用意：
- 集中管理在“块清洗 → 原 PDF 文字校准 → 整图裁切”多个子步骤之间传递的占位文本标记与标点映射表，
  杜绝跨模块硬编码魔法字符串造成前后不一致。
"""
from typing import Callable

# 解析阶段内部进度回调签名：progress(说明文字, 当前阶段完成比例 0.0~1.0)
ProgressCallback = Callable[[str, float], None]

# 页眉、页脚与独立页码块会打断跨页段落与跨页续表，清洗时统一剔除。
SKIP_BLOCK_TYPES = frozenset({'header', 'footer', 'page_number'})

# 无题注图片块的统一占位前缀（清洗阶段生成，文字校准阶段据此跳过纯占位块）。
IMAGE_PLACEHOLDER_PREFIX = '[图片占位：'

# 全空数据行表格（通常为原 PDF 单元格内嵌图片）附加的统一提示后缀（整图裁切阶段据此识别并补截原表图像）。
EMBEDDED_IMAGE_TABLE_NOTE = '[注：上表空白单元格在原 PDF 中可能为内嵌图片，图内视觉细节未转写]'

# 1:1 全角/半角标点与连接符归一化表（仅用于对齐比较，不修改原文标点风格）。
PUNCTUATION_NORMALIZER = str.maketrans({
    '（': '(', '）': ')',
    '，': ',', '：': ':', '；': ';',
    '！': '!', '？': '?',
    '–': '-', '—': '-', '−': '-', '－': '-',
    '～': '~',
    '“': '"', '”': '"', '‘': "'", '’': "'",
    '【': '[', '】': ']',
})


class ParseError(RuntimeError):
    """论文解析或结果整理失败异常。

    属性：
    - `transient=True` 表示网络波动、云端超时或 5xx 等临时故障，允许上层自动退避重试。
    """

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient
