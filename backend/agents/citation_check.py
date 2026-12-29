"""区分合同内部编号与法规引用。仅在叙述中归一化简称，卡片按原始字段校验。"""

import re
import unicodedata

from backend.schemas.protocol import LegalCitation

_NUMERAL = r"[零〇一二三四五六七八九十百千万\d]+"
_ARTICLE = rf"第{_NUMERAL}条(?:之{_NUMERAL})?|指导案例{_NUMERAL}号"
BOOK_TITLE = r"(?:[^《》\n]|《[^《》\n]+》)+"
_REFERENCE = re.compile(
    rf"《(?P<title>{BOOK_TITLE})》|(?P<internal>本合同|本协议|本约定|合同|协议)?(?P<number>{_ARTICLE})"
)
_SHORT_TITLES = {
    "消保法": "消费者权益保护法",
    "消法": "消费者权益保护法",
    "最高人民法院关于审理劳动争议案件适用法律问题的解释(一)": "劳动争议司法解释(一)",
    "最高人民法院关于审理劳动争议案件适用法律问题的解释(二)": "劳动争议司法解释(二)",
    "最高人民法院关于审理民间借贷案件适用法律若干问题的规定": "民间借贷司法解释",
}


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def _title(text: str) -> str:
    name = _compact(text).strip("《》").removeprefix("中华人民共和国")
    return _SHORT_TITLES.get(name, name)


def _digits(match: re.Match) -> str:
    text = match.group()
    if text.isdecimal():
        return text
    units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    total = digit = 0
    for char in text:
        if char in units:
            total += (digit or 1) * units[char]
            digit = 0
        else:
            digit = digit * 10 + int(unicodedata.numeric(char))
    return str(total + digit)


def _number(text: str) -> str:
    return re.sub(_NUMERAL, _digits, _compact(text))


def supported_references(
    text: str, sources: list[LegalCitation], *, original_text: str = ""
) -> bool:
    """逐一核对法规名和条号的组合，避免用另一部法律的同号条文凑对。"""
    text = _compact(text)
    original = re.match(_ARTICLE, _compact(original_text))
    heading = re.match(_ARTICLE, text)
    if original and heading and _number(original.group()) == _number(heading.group()):
        text = text[heading.end() :]
    pairs = {
        (_title(c.title), _number(c.article_no))
        for c in sources
        if c.validity_status == "现行有效"
    }
    titles = {name for name, _ in pairs}
    active = ""
    end = 0
    for match in _REFERENCE.finditer(text):
        gap = text[end : match.start()]
        end = match.end()
        if name := match["title"]:
            active = _title(name)
            if active not in titles:
                if not name.endswith(
                    (
                        "清单",
                        "确认单",
                        "确认书",
                        "合同",
                        "协议",
                        "起诉状",
                        "申请书",
                        "催告函",
                        "通知书",
                        "收据",
                        "证据目录",
                    )
                ):
                    return False
                active = ""
            continue
        if match["internal"]:
            active = ""
            continue
        if gap and not re.fullmatch(r"(?:的|、|及|和|与|至|，|,|以及|规定的|中)+", gap):
            active = ""
            # 无书名号的明确法规名也必须匹配，不能只核对其条号。
            plain = re.search(
                r"(?:根据|依据|依照|违反|参照|按照|适用|见|^)([\u4e00-\u9fff]+(?:法|条例|解释|规定|办法))$",
                gap,
            )
            if plain:
                active = _title(plain[1])
        number = _number(match["number"])
        if active:
            if (active, number) not in pairs:
                return False
        elif not any(article == number for _, article in pairs):
            return False
    return True
