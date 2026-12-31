"""数字审计门（P2）：报告文本中的每个数字都必须能回溯到产物或模板常量。

这是"LLM 只能组织语言、不能产生数字"的机器强制点。做法是保守的启发式：

- 先从文本中屏蔽完整 ISO 时间戳/日期、内容哈希（必须含字母）、明确的
  章节编号标题前缀，以及带括号数字的合法基因/标识符（如 ``aac(6')-Ib-cr``）；
- 抽取其余数字 token；
- 每个 token 必须等于某个槽位值（包括嵌套诊断/列表中的数字 token）或模板
  声明的结构常量；
- 否则视为"凭空数字"，报告拒绝生成。

已知局限（有意接受）：与常量数值相同的伪造数字（例如恰好写成 1）无法被
识别——因此 P2 之后仍需"claim → artifact"绑定作为第二道闸。
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable

# Markdown 标题前缀：仅屏蔽明确的章节编号（带“第…章/节”的中文编号、多级
# 小数章节号 1.1、带标点的 1-2 位章节号 1. / 1)，或 1-9 后跟非量词标题），
# 绝不吞掉 `# 5 samples` / `## 999 samples` / `## 100 株` 这类数据数字。
_DATA_HEADING_WORD = (
    r"(?!(?:samples|isolates|strains|patients|cases|reads|contigs|genes|loci"
    r"|resistant|susceptible|positive|negative|carriers|fold|times|percent|pct"
    r"|株|例|个|份|人|倍|%)(?![A-Za-z0-9_]))"
)
_HEADING_PREFIX = re.compile(
    r"(?m)^[ \t]{0,3}(?:"
    r"#{1,6}[ \t]+第[ \t]*\d{1,2}(?:\.\d{1,2})*[章节][ \t]*"
    r"|#{2,6}[ \t]+(?:1[0-9]|[1-9])\.(?:1[0-9]|[1-9])(?:\.(?:1[0-9]|[1-9]))*[.)、:：]?[ \t]+"
    + _DATA_HEADING_WORD
    + r"|#{2,6}[ \t]+(?:1[0-9]|[1-9])[.)、:：][ \t]+"
    + _DATA_HEADING_WORD
    + r"|#{2,6}[ \t]+[1-9][ \t]+"
    + _DATA_HEADING_WORD
    + r")"
)
# 完整 ISO 时间戳（T 或空格 + HH:MM[:SS[.fff]][Z|±HH:MM]）与纯日期。
# 均带数字边界，避免 `2026-12-16 999` 吞掉后面的数据数字。
_ISO_TIMESTAMP = re.compile(
    r"(?<!\d)\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?(?!\d)"
)
_ISO_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
# 十六进制哈希/长 id：必须包含字母，避免把 16 位以上纯十进制数据当哈希吞掉。
_HEX = re.compile(
    r"(?<![0-9A-Za-z])(?=[0-9A-Fa-f]*[A-Fa-f])[0-9A-Fa-f]{16,}(?![0-9A-Za-z])"
)
# 带括号数字的基因/质粒标识符（如 aac(6')-Ib-cr、aph(3'')-Ib、tet(A)、IncFII(pHN7A8)），
# 限定在真实分子/质粒家族前缀内，绝不吞掉 OR(999)/OR(500-fold)/CI(10-999)/p(1e-9)/n(5000bp)。
_IDENTIFIER_WITH_PARENS = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:(?:aac|aad|ant|aph|tet|erm|mef|msr|mph|lnu|vat|vga|lsa|fos|cat|dfr|sul|qnr|van|mec|bla)"
    r"|Inc[A-Za-z0-9]+|Col[A-Za-z0-9]*)"
    r"\([A-Za-z0-9'\"-]+\)(?:-[A-Za-z0-9'.-]+)*"
    r"(?![A-Za-z0-9_.])"
)
# 常见耐药/毒力等位基因名（如 blaCTX-M-15、OXA-48、NDM-1、KPC-2、mcr-1、vanA-1），
# 显式屏蔽，避免用宽泛 `(?<![A-Za-z]-)` 误放过 `OR-999` / `p-0.00001`。
_GENE_ALLELE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:bla[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*"
    r"|(?:CTX-M|OXA|NDM|KPC|VIM|IMP|TEM|SHV|GES|PER|VEB|CMY|DHA|FOX|ACC|ACT|MIR|ADC|PDC"
    r"|mcr|tet|erm|qnr|aac|aad|aph|ant|cat|cml|floR|sul|dfrA|fosA|arr|mph|lnu|van|mec)"
    r"-\d+(?:\.\d+)?)"
    r"(?![A-Za-z0-9_])"
)
# 支持千分位逗号、带符号（含 Unicode 负号 U+2212）、科学计数法、前导小数点、
# 乘数/科学计数复合形式（5x10^3、999x2）、紧邻常见单位后缀（512mg/L、99x、999CFU、500mL）
# 与下划线后缀（999_isolates）；
# 使用 ASCII 边界而非 Unicode \w，避免紧邻中文文字的伪造数字（如“检出999株”）漏审。
_NUM = re.compile(
    r"(?:(?<![A-Za-z0-9_.])|(?<=\d[xX]))"
    r"[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)(?:[eE][+\-\u2212]?\d+)?"
    r"(?=[xX](?=\d)|(?:[A-Za-zμµ%]+(?:/[A-Za-z0-9]+)?)(?![A-Za-z0-9])|(?![A-Za-z0-9]|\.\d))"
)

# 模板结构常量：章节号、表格/图号、95% CI、α、Haldane 校正、2×2
TEMPLATE_CONSTANTS: tuple[float, ...] = (1.0, 2.0, 3.0, 4.0, 95.0, 0.05, 0.5)

_MISSING = {"无法估计", "—"}


def mask_non_data(text: str) -> str:
    masked = _ISO_TIMESTAMP.sub(" ", text)
    masked = _ISO_DATE.sub(" ", masked)
    masked = _IDENTIFIER_WITH_PARENS.sub(" ", masked)
    masked = _GENE_ALLELE.sub(" ", masked)
    masked = _HEX.sub(" ", masked)
    return _HEADING_PREFIX.sub(" ", masked)


def numeric_tokens(text: str) -> list[str]:
    """抽取数据数字 token（已屏蔽时间戳/日期/哈希/标识符/章节号）。"""
    return [
        m.group(0).replace(",", "").replace("\u2212", "-")
        for m in _NUM.finditer(mask_non_data(text))
    ]


def _collect_floats(values: Iterable[object], out: set[float]) -> None:
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            number = float(value)
            if math.isfinite(number):
                out.add(number)
            continue
        if isinstance(value, str):
            if value in _MISSING:
                continue
            stripped = value.strip()
            if not stripped:
                continue
            candidate = stripped[1:] if stripped[:1] in {"<", ">"} else stripped
            try:
                parsed_num = float(candidate)
                if math.isfinite(parsed_num):
                    out.add(parsed_num)
                continue
            except ValueError:
                pass
            # 嵌套诊断/说明字符串中的数字若是槽位值的一部分，也可回溯。
            for token in numeric_tokens(value):
                try:
                    parsed_tok = float(token)
                    if math.isfinite(parsed_tok):
                        out.add(parsed_tok)
                except ValueError:  # pragma: no cover - regex guarantees parseable
                    continue
            continue
        if isinstance(value, dict):
            _collect_floats(value.values(), out)
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            _collect_floats(value, out)


def _as_floats(values: Iterable[object]) -> set[float]:
    out: set[float] = set()
    _collect_floats(values, out)
    return out


def audit_numbers(
    text: str,
    slots: dict[str, object],
    *,
    extra_allowed: Iterable[float] = (),
) -> list[str]:
    """返回无法回溯的数字 token（空列表 = 通过）。"""
    allowed = _as_floats(slots.values()) | _as_floats(extra_allowed) | set(TEMPLATE_CONSTANTS)
    violations: list[str] = []
    for token in numeric_tokens(text):
        try:
            value = float(token)
        except ValueError:  # pragma: no cover - 正则保证可解析
            violations.append(token)
            continue
        if value not in allowed:
            violations.append(token)
    return violations
