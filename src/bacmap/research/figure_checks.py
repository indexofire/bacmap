"""图片产物质量门（P2：PDF/PNG 校验）。

``bacmap research figure attach`` 对非 SVG 输出做确定性校验（纯标准库，不引入
PDF/PNG 解析依赖）：

- **PDF**：文件头、页数 ≥1、字体嵌入——声明了字体（``/BaseFont``）却既无
  ``/FontFile*``（Type0/TrueType/Type1 的嵌入字体程序）也无 ``/Subtype /Type3``
  （字形程序内联，matplotlib 默认即 Type3）时判"未嵌入"。matplotlib 不使用
  ObjStm，token 可直接扫描；完全扫描不到字体 token 的 PDF（纯图像图）视为无文本，
  放行（已知放行面，见模块测试）。
- **PNG**：签名与 chunk 结构（含 CRC、完整 IDAT/IEND、无中途截断）、IHDR 合法
  （尺寸>0、色彩类型 ∈ 灰度/RGB/索引/灰度A/RGBA、位深 ≤16）、pHYs 密度 ≥ 契约
  dpi；缺 pHYs 视为无法验证（契约要求栅格 ≥300 dpi，写不出密度即不合格）。
- **SVG**：XML 良构（ElementTree 解析）。

规则贴合实测：bacmap-figures:py312（matplotlib 3.10，PDF fonttype=3 默认）产出
的 PDF 必须通过；72 dpi 或未嵌字体的产物必须被拒且给出可操作原因。
"""

from __future__ import annotations

import contextlib
import re
import stat
import zlib
from pathlib import Path
from typing import Any

_PDF_FONT_FILE = re.compile(rb"/FontFile[123]?\b")
_PDF_BASE_FONT = re.compile(rb"/BaseFont\b")
_PDF_TYPE3 = re.compile(rb"/Subtype\s*/Type3\b")
_PDF_PAGE = re.compile(rb"/Type\s*/Page\b")

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_TYPES = frozenset({0, 2, 3, 4, 6})
_PNG_ALLOWED_BIT_DEPTHS: dict[int, frozenset[int]] = {
    0: frozenset({1, 2, 4, 8, 16}),
    2: frozenset({8, 16}),
    3: frozenset({1, 2, 4, 8}),
    4: frozenset({8, 16}),
    6: frozenset({8, 16}),
}
_SUPPORTED_IMAGE_FORMATS = frozenset({".pdf", ".png", ".svg"})
MIN_RASTER_DPI = 300
_MAX_PNG_DIMENSION = 100_000
_MAX_PNG_PIXELS = 100_000_000
_SVG_NS = "http://www.w3.org/2000/svg"
_CSS_URL_START_RE = re.compile(r"(?<![A-Za-z0-9_-])url\s*\(", re.IGNORECASE)
_CSS_SAFE_FRAGMENT_URL_TAIL_RE = re.compile(
    r"\s*(?:(['\"])#[^'\"()\s]+\1|#[^'\"()\s]+)\s*\)"
)
_CSS_IMAGE_SET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:-webkit-)?image-set\s*\(", re.IGNORECASE
)
_CSS_IDENT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_SVG_BLOCKED_TAGS = frozenset(
    {
        "script",
        "foreignobject",
        "set",
        "animate",
        "animatecolor",
        "animatetransform",
        "animatemotion",
        "handler",
        "iframe",
        "object",
        "embed",
    }
)
_MAX_SVG_BYTES = 10 * 1024 * 1024
_MAX_BINARY_IMAGE_BYTES = 50 * 1024 * 1024


def _pdf_problems(data: bytes) -> list[str]:
    problems: list[str] = []
    if not data.startswith(b"%PDF-"):
        return ["PDF 缺少 %PDF- 文件头（不是有效的 PDF）"]
    n_pages = len(_PDF_PAGE.findall(data))  # \b 已排除 /Type /Pages
    if n_pages < 1:
        problems.append("PDF 没有可数的页面对象（/Type /Page）")
    n_fonts = len(_PDF_BASE_FONT.findall(data))
    if n_fonts and not _PDF_FONT_FILE.search(data) and not _PDF_TYPE3.search(data):
        problems.append(
            f"PDF 声明了 {n_fonts} 个字体（/BaseFont）但没有任何嵌入字体程序"
            "（/FontFile* 或 Type3 字形内联）——期刊要求字体嵌入；"
            "matplotlib 请用默认 fonttype 或 `pdf.fonttype: 42` 后重新导出"
        )
    return problems


def _iter_png_chunks(
    data: bytes,
) -> tuple[list[tuple[bytes, bytes, bytes]], bool, bool]:
    """Return (complete chunks, saw IEND, truncated mid-chunk)."""
    chunks: list[tuple[bytes, bytes, bytes]] = []
    saw_iend = False
    truncated = False
    offset = len(_PNG_SIGNATURE)
    while offset < len(data):
        if offset + 8 > len(data):
            truncated = True
            break
        length = int.from_bytes(data[offset : offset + 4], "big")
        chunk = data[offset + 4 : offset + 8]
        body_start = offset + 8
        body_end = body_start + length
        crc_end = body_end + 4
        if crc_end > len(data):
            truncated = True
            break
        body = data[body_start:body_end]
        crc = data[body_end:crc_end]
        chunks.append((chunk, body, crc))
        if chunk == b"IEND":
            saw_iend = True
            break
        offset = crc_end
    return chunks, saw_iend, truncated


def _png_problems(data: bytes, min_dpi: int) -> list[str]:  # noqa: C901 — 顺序检查
    problems: list[str] = []
    if not data.startswith(_PNG_SIGNATURE):
        return ["PNG 签名无效（不是 PNG 文件）"]
    chunks, saw_iend, truncated = _iter_png_chunks(data)
    ihdr: bytes | None = None
    phys: bytes | None = None
    saw_idat = False
    for chunk, body, crc in chunks:
        if zlib.crc32(chunk + body) & 0xFFFFFFFF != int.from_bytes(crc, "big"):
            problems.append(f"PNG chunk {chunk.decode('latin-1', '?')} CRC 校验失败")
            return problems
        if chunk == b"IHDR" and ihdr is None:
            ihdr = body
        if chunk == b"pHYs" and phys is None:
            phys = body
        if chunk == b"IDAT":
            saw_idat = True
    if truncated:
        problems.append("PNG 数据在 chunk 中途被截断（文件不完整）")
    if not saw_idat:
        problems.append("PNG 缺少 IDAT 图像数据 chunk")
    if not saw_iend:
        problems.append("PNG 缺少 IEND 结束 chunk（文件不完整）")
    if ihdr is None or len(ihdr) < 13:
        problems.append("PNG 缺少有效的 IHDR chunk")
        return problems
    width = int.from_bytes(ihdr[0:4], "big")
    height = int.from_bytes(ihdr[4:8], "big")
    bit_depth = ihdr[8]
    color_type = ihdr[9]
    if len(ihdr) != 13:
        problems.append(f"PNG IHDR 长度非法（{len(ihdr)}，应为 13）")
    if (
        width < 1
        or height < 1
        or width > _MAX_PNG_DIMENSION
        or height > _MAX_PNG_DIMENSION
        or width * height > _MAX_PNG_PIXELS
    ):
        problems.append(f"PNG 尺寸非法或超出上限（{width}×{height}）")
    if bit_depth > 16:
        problems.append(f"PNG 位深非法（{bit_depth}）")
    if color_type not in _PNG_COLOR_TYPES:
        problems.append(
            f"PNG 色彩类型非法（{color_type}；合法值 0/2/3/4/6 = 灰度/RGB/索引/灰度A/RGBA）"
        )
    elif bit_depth not in _PNG_ALLOWED_BIT_DEPTHS[color_type]:
        problems.append(
            f"PNG 位深与色彩类型组合非法（bit_depth={bit_depth}, color_type={color_type}）"
        )
    if phys is None:
        problems.append(
            "PNG 没有 pHYs 密度 chunk——栅格分辨率无法验证；"
            "请以 >= 契约 dpi 重新导出（matplotlib savefig(dpi=...) 会写入 pHYs）"
        )
    elif len(phys) != 9:
        problems.append(f"PNG pHYs chunk 长度非法（{len(phys)}，应为 9）")
    else:
        x_ppm = int.from_bytes(phys[0:4], "big")
        y_ppm = int.from_bytes(phys[4:8], "big")
        unit = phys[8]
        if unit != 1:
            problems.append(
                f"PNG pHYs 单位非法（unit={unit}；必须为 1 = 米，DPI 才能验证）"
            )
        elif x_ppm <= 0 or y_ppm <= 0:
            problems.append(f"PNG pHYs 分辨率非法（x={x_ppm} ppm, y={y_ppm} ppm）")
        else:
            effective_min_dpi = max(min_dpi, MIN_RASTER_DPI)
            min_ppm = round(effective_min_dpi / 0.0254)
            if x_ppm < min_ppm or y_ppm < min_ppm:
                problems.append(
                    f"PNG 分辨率低于契约要求的 {effective_min_dpi} dpi"
                    f"（x={x_ppm * 0.0254:.0f} dpi, y={y_ppm * 0.0254:.0f} dpi）"
                )
    return problems


def _is_external_url(value: str) -> bool:
    stripped = value.strip().lower()
    return not stripped.startswith("#")


_CSS_ESCAPE_RE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n]?|\n|(.))")


def _consume_css_string(text: str, start: int, quote: str) -> int:
    """Return index just past a CSS quoted string (respecting escapes and bad-string newlines)."""
    index = start + 1
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            index += 2 if index + 1 < length else 1
            continue
        if char == quote or char == "\n":
            return index + 1
        index += 1
    return length


def _consume_unquoted_css_url(text: str, start: int) -> int | None:
    """Return index past an unquoted CSS url(...) token, or None if not an unquoted url."""
    match = _CSS_URL_START_RE.match(text, start)
    if match is None:
        return None
    length = len(text)
    pos = match.end()
    while pos < length and text[pos] in " \t\n":
        pos += 1
    if pos >= length or text[pos] in ('"', "'"):
        return None
    while pos < length:
        char = text[pos]
        if char == "\\":
            pos += 2 if pos + 1 < length else 1
            continue
        if char == ")" or char == "\n":
            return pos + 1
        pos += 1
    return length


def _strip_css_comments(text: str) -> str:
    """Strip real CSS /*...*/ comments without erasing content inside strings or unquoted url()."""
    if "/*" not in text:
        return text
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            end = min(length, index + 2)
            out.append(text[index:end])
            index = end
            continue
        if char in ('"', "'"):
            end = _consume_css_string(text, index, char)
            out.append(text[index:end])
            index = end
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            close = text.find("*/", index + 2)
            index = length if close < 0 else close + 2
            continue
        if char in ("u", "U") and (
            index == 0 or text[index - 1] not in _CSS_IDENT_CHARS
        ):
            url_end = _consume_unquoted_css_url(text, index)
            if url_end is not None:
                out.append(text[index:url_end])
                index = url_end
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _decode_css_escapes(text: str) -> str:
    """Decode CSS escapes in a single pass (hex, line continuation, simple).

    A single-pass tokenizer consumes ``\\\\`` atomically as one literal backslash so
    ``\\\\23`` decodes to ``\\23`` (not ``#``) and ``\\5c\\23`` decodes to ``\\#`` (not ``#``).
    """
    if "\\" not in text:
        return text

    def _sub(match: re.Match[str]) -> str:
        hex_digits = match.group(1)
        if hex_digits is not None:
            codepoint = int(hex_digits, 16)
            if 0 < codepoint <= 0x10FFFF and not (0xD800 <= codepoint <= 0xDFFF):
                return chr(codepoint)
            return "\ufffd"
        simple = match.group(2)
        if simple is not None:
            return simple
        return ""

    return _CSS_ESCAPE_RE.sub(_sub, text)


def _decode_css(text: str) -> str:
    """Normalize CSS newlines, strip real comments, and decode CSS escapes before inspection."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    return _decode_css_escapes(_strip_css_comments(normalized))


def _css_inspection_views(text: str) -> tuple[str, ...]:
    """Inspect undecoded, raw-decoded, and comment-stripped CSS views.

    Checking undecoded text prevents escaped delimiters inside unquoted ``url()``
    (e.g. ``url(\\22#foo\\22)``) from masquerading as quoted ``#fragment`` refs.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    views: list[str] = [normalized]
    raw_decoded = _decode_css_escapes(normalized)
    if raw_decoded not in views:
        views.append(raw_decoded)
    if "/*" in normalized:
        stripped = _strip_css_comments(normalized)
        if stripped not in views:
            views.append(stripped)
        stripped_decoded = _decode_css_escapes(stripped)
        if stripped_decoded not in views:
            views.append(stripped_decoded)
    return tuple(views)


def _has_unsafe_css_url(cleaned: str) -> bool:
    """Return True if any ``url(`` in *cleaned* is not a strict closed ``#fragment`` ref."""
    for match in _CSS_URL_START_RE.finditer(cleaned):
        if _CSS_SAFE_FRAGMENT_URL_TAIL_RE.match(cleaned, match.end()) is None:
            return True
    return False


def _has_forbidden_css(text: str) -> bool:
    for cleaned in _css_inspection_views(text):
        if "@import" in cleaned.lower():
            return True
        if _CSS_IMAGE_SET_RE.search(cleaned) is not None:
            return True
        if _has_unsafe_css_url(cleaned):
            return True
    return False


def _has_xml_dtd_or_entity(data: bytes) -> bool:
    """Use expat callbacks to detect DTD/ENTITY/PI across UTF-8, UTF-16, and UTF-32."""
    import xml.parsers.expat as expat

    found = False

    def _flag(*_args: object) -> None:
        nonlocal found
        found = True

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _flag
    parser.EntityDeclHandler = _flag
    parser.UnparsedEntityDeclHandler = _flag
    parser.NotationDeclHandler = _flag
    parser.ProcessingInstructionHandler = _flag
    with contextlib.suppress(expat.ExpatError):
        parser.Parse(data, True)
    return found


_SVG_EXTERNAL_URL_ATTRS = frozenset(
    {"href", "src", "data", "action", "formaction", "poster", "base"}
)


def _check_svg_element(
    element: Any,
    problems: list[str],
    *,
    is_root: bool = False,
    root_has_svg_ns: bool = True,
) -> None:
    raw_tag = str(element.tag)
    if raw_tag.startswith("{"):
        ns, tag = raw_tag[1:].split("}", 1)
    else:
        ns, tag = "", raw_tag
    if ns != _SVG_NS and (ns or (not is_root and root_has_svg_ns)):
        problems.append(f"SVG 不允许非 SVG 命名空间元素 {raw_tag!r}")
    if tag.lower() in _SVG_BLOCKED_TAGS:
        problems.append(f"SVG 不允许主动/嵌入内容元素 <{tag}>")
    for name, raw_value in element.attrib.items():
        local_name = name.rsplit("}", 1)[1] if "}" in name else name
        lower_name = local_name.lower()
        value = str(raw_value)
        if lower_name.startswith("on"):
            problems.append(f"SVG 不允许事件处理器属性 {local_name!r}")
        if lower_name in _SVG_EXTERNAL_URL_ATTRS and _is_external_url(value):
            problems.append(f"SVG 不允许外部或非片段引用 {local_name}={value!r}")
        for cleaned_val in _css_inspection_views(value):
            if "@import" in cleaned_val.lower():
                problems.append(f"SVG 属性不允许 @import 规则 {local_name!r}")
            if _CSS_IMAGE_SET_RE.search(cleaned_val) is not None:
                problems.append(f"SVG 不允许 CSS image-set() 引用 {local_name!r}")
            if _has_unsafe_css_url(cleaned_val):
                problems.append(f"SVG 不允许外部或非片段 url() 引用 {local_name!r}")
    if tag.lower() == "style":
        style_text = "".join(element.itertext())
        if style_text and _has_forbidden_css(style_text):
            problems.append("SVG 文本/CSS 不允许 @import 或外部 url() 引用")
    for chunk in (element.text, element.tail):
        if chunk and _has_forbidden_css(chunk):
            problems.append("SVG 文本/CSS 不允许 @import 或外部 url() 引用")


def _svg_problems(data: bytes) -> list[str]:
    import xml.etree.ElementTree as ET

    if len(data) > _MAX_SVG_BYTES:
        return ["SVG 超过 10 MB 上限"]
    upper = data.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper or _has_xml_dtd_or_entity(data):
        # 渲染器产出的 SVG 不含 DTD/实体；出现即拒绝，规避跨编码 XML 实体扩展攻击面
        return ["SVG 含 DTD/ENTITY 声明（渲染产物不应有，拒绝解析）"]
    try:
        root = ET.fromstring(data)  # noqa: S314 — DTD/实体已前置跨编码排除，仅判良构性
    except ET.ParseError as exc:
        return [f"SVG 不是良构的 XML：{exc}"]
    problems: list[str] = []
    if root.tag != f"{{{_SVG_NS}}}svg":
        problems.append(
            f"SVG 根元素必须是命名空间 {_SVG_NS} 的 <svg>（实际 {root.tag!r}）"
        )
    root_has_svg_ns = str(root.tag).startswith(f"{{{_SVG_NS}}}")
    for element in root.iter():
        _check_svg_element(
            element,
            problems,
            is_root=(element is root),
            root_has_svg_ns=root_has_svg_ns,
        )
    if problems:
        # 去重并保持确定性顺序
        return list(dict.fromkeys(problems))
    return []


def validate_svg_bytes(data: bytes) -> list[str]:
    """Public SVG safety & well-formedness validator."""
    return _svg_problems(data)


def validate_output(path: str | Path, *, min_dpi: int) -> list[str]:
    """校验一个图片产物；返回问题清单（空列表 = 通过）。

    纯确定性检查：只看字节事实（嵌入字体程序、pHYs 密度、XML 良构），
    不猜测渲染效果；未知布局（如纯图像 PDF）放行并在此注明。
    """
    target = Path(path)
    if not target.is_file():
        return [f"图片文件不存在或不是普通文件：{target}"]
    suffix = target.suffix.lower()
    if suffix not in _SUPPORTED_IMAGE_FORMATS:
        return [
            f"不支持的图片格式 {suffix or '(无扩展名)'}；仅允许"
            f" {', '.join(sorted(_SUPPORTED_IMAGE_FORMATS))}"
        ]
    st = target.stat()
    if not stat.S_ISREG(st.st_mode):
        return [f"图片路径不是普通文件：{target}"]
    size_limit = _MAX_SVG_BYTES if suffix == ".svg" else _MAX_BINARY_IMAGE_BYTES
    if st.st_size > size_limit:
        mb = size_limit // (1024 * 1024)
        return [f"{suffix.lstrip('.').upper()} 超过 {mb} MB 上限"]
    data = target.read_bytes()
    if suffix == ".pdf":
        return _pdf_problems(data)
    if suffix == ".png":
        return _png_problems(data, min_dpi)
    if suffix == ".svg":
        return _svg_problems(data)
    return []
