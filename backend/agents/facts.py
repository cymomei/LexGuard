"""离线案情提取及表单补充。只记录当事人提供的量值。"""

import re
from decimal import Decimal

from backend.agents.slot_rules import SLOT_RULES
from backend.schemas.protocol import CaseProfile

LABOR = "劳动争议"
LOAN = "民间借贷"
LEASE = "房屋租赁"
LABOR_CALC = re.compile(
    r"补偿|赔偿|辞退|开除|裁员|2N|N\+1|被公司解除|违法解除", re.IGNORECASE
)
LOAN_CALC = re.compile(r"利息|计息|砍头息|利率|逾期|本金")
STOP = re.compile(
    r"没有?更多(信息|资料|补充)|无更多|不知道|不清楚|没有补充|直接回答|跳过"
)
BLOCKED = re.compile(
    r"(?:怎么|如何|帮我|教我|我要|想要).{0,8}(?:伪造|诈骗|骗取赔偿|毁灭证据|洗钱)"
    r"|^(?:伪造证据|伪造合同|伪造欠条|毁灭证据)(?:的)?(?:步骤|教程|方法)"
    r"|天气(?:如何|预报|怎么样)|写首诗|做菜|写代码"
)
_NUMBER = r"(\d+(?:\.\d+)?|[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])(万|千)?"
_DIGITS = dict(zip("一二三四五六七八九两", [*range(1, 10), 2], strict=True))
_AMOUNTS = {
    "avg_monthly_salary": r"(?:平均应发月?工资|平均月工资|月均工资|月工资|月薪|平均工资|工资|底薪)",
    "local_avg_salary": r"(?:当地社平工资|社平工资|当地平均工资)",
    "last_month_salary": r"(?:上月工资|上个月工资)",
    "principal_promised": r"(?:借款本金|合同本金|本金|借了?|借给|借款|借出|出借)",
    "pre_deducted_fee": r"(?:预扣|预先扣除|提前扣除|砍头息|先扣了?)",
    "monthly_rent": r"(?:月租金?|房租|租金)",
    "deposit": "押金",
}


def _number(text: str, unit: str | None = None) -> float:
    if "十" in text:
        left, right = text.split("十", 1)
        value = _DIGITS.get(left, 1) * 10 + _DIGITS.get(right, 0)
    elif text in _DIGITS:
        value = _DIGITS[text]
    else:
        value = float(text)
    return value * {"万": 10000, "千": 1000}.get(unit, 1)


def _category(text: str) -> str:
    if re.search(r"租房|租赁|租金|房租|房东|租客|押金|承租|出租|退租", text):
        return LEASE
    if re.search(r"借款|借钱|借了|借贷|借条|砍头息|出借|利率|贷款|还钱|利息", text):
        return LOAN
    if re.search(
        r"工资|月薪|劳动|入职|公司|工龄|试用期|竞业|离职|解雇|解聘|辞退|裁员|开除|经济补偿",
        text,
    ):
        return LABOR
    return ""


def _extract_numbers(text: str, category: str) -> dict:
    values = {}
    for key, label in _AMOUNTS.items():
        prefix = (
            r"(?<!社平)(?<!上月)(?<!上个)(?<!上个月)(?<!当地)"
            if key == "avg_monthly_salary"
            else ""
        )
        match = re.search(
            prefix + label + r"(?:改为|更正为|调整为|为|是|有|了|约|：|:)*" + _NUMBER,
            text,
        )
        if match:
            values[key] = _number(*match.groups())
    if category == LABOR:
        # 排除工资统计窗口、日历日期和提前通知期，避免将其叠加工龄。
        tenure = re.sub(
            r"\d{4}年(?:\d{1,2}月(?:\d{1,2}日)?)?"
            r"|(?:前|近|过去|提前|上)" + _NUMBER + r"个月"
            r"|" + _NUMBER + r"个月(?=的?平均)",
            "",
            text,
        )
        years = re.search(_NUMBER + r"年(半)?", tenure)
        months = re.search(_NUMBER + r"个?月(?!薪)", tenure)
        if years and _number(*years.groups()[:2]) < 100:
            values["work_months"] = int(_number(*years.groups()[:2]) * 12) + (
                6 if years[3] else 0
            )
        if months:
            values["work_months"] = values.get("work_months", 0) + int(
                _number(*months.groups())
            )
        if "半年" in tenure and not years:
            values["work_months"] = 6
        if re.search(r"(未|没|已)?签.*合同", text):
            values["has_written_contract"] = not bool(
                re.search(r"(未|没)(有)?签", text)
            )
        if re.search("解除|辞退|解雇|开除|裁员", text):
            values["termination_reason"] = text
    if category == LOAN:
        for key, pattern in (
            ("agreed_annual_rate", r"(?:约定)?年利率|年息"),
            ("lpr_1y", "LPR"),
        ):
            match = re.search(
                f"(?:{pattern})(?:为|是|:|：)?" + r"(\d+(?:\.\d+)?)(%?)",
                text,
                re.IGNORECASE,
            )
            if match:
                values[key] = float(Decimal(match[1]) / (100 if match[2] else 1))
        if days := re.search(r"(\d+)天", text):
            values["borrow_days"] = int(days[1])
        if re.search(r"(没有|无|未)(预扣|砍头息|扣除)", text):
            values["pre_deducted_fee"] = 0
    if category == LEASE:
        if term := re.search(r"(?:租期|租赁期限)(?:为|是|：|:)?([^、。；]+)", text):
            values["lease_term"] = term[1]
        if re.search(r"约定|条款|合同写|不退|扣押|维修", text):
            values["disputed_clause"] = text
    return values


def extract_offline(message: str, previous: CaseProfile) -> CaseProfile:
    text = re.sub(r"\s+", "", message).replace("，", "、").replace("％", "%")
    category = _category(text) or previous.dispute_category
    role = ""
    for label in (
        "劳动者",
        "用人单位",
        "出租人",
        "承租人",
        "借款人",
        "出借人",
        "房东",
        "租客",
    ):
        if f"我是{label}" in text or f"我作为{label}" in text:
            role = label
    if (
        not role
        and re.search(r"我被|把我辞退|我的月薪|我工作", text)
        and category == LABOR
    ):
        role = "劳动者"
    return CaseProfile(
        dispute_category=category,
        user_role=role,
        confirmed_facts=[message],
        key_numbers=_extract_numbers(text, category),
    )


def merge_profile(
    previous: CaseProfile, extracted: CaseProfile, form: dict
) -> CaseProfile:
    category = extracted.dispute_category or previous.dispute_category
    if category != previous.dispute_category:
        previous = CaseProfile()
    values = {**previous.key_numbers, **extracted.key_numbers}
    explicit = {**form, **(form.get("key_numbers") or {})}
    keys = set(SLOT_RULES.get(category, {})) | {"local_avg_salary", "last_month_salary"}
    for key in keys - {"user_role"}:
        value = explicit.get(key)
        if value is not None and value != "":
            if key in ("lpr_1y", "agreed_annual_rate") and re.fullmatch(
                r"\d+(?:\.\d+)?%", str(value)
            ):
                value = float(Decimal(value[:-1]) / 100)
            if key in ("work_months", "borrow_days") and str(value).isdigit():
                value = int(value)
            values[key] = value
    return CaseProfile(
        dispute_category=category,
        user_role=explicit.get("user_role")
        or extracted.user_role
        or previous.user_role,
        confirmed_facts=list(
            dict.fromkeys(previous.confirmed_facts + extracted.confirmed_facts)
        ),
        key_numbers=values,
    )
