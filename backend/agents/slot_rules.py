"""槽位键与 CaseProfile 及计算工具对齐，字典顺序即追问顺序。"""

import re
from collections.abc import Collection

from backend.schemas.protocol import CaseProfile

SLOT_RULES: dict[str, dict[str, str]] = {
    "劳动争议": {
        "user_role": "您是劳动者还是用人单位？",
        "work_months": "在这家单位累计工作了几个月？也可以提供入职日期和离职日期。",
        "avg_monthly_salary": "离职前 12 个月的平均应发月工资是多少元？工作未满一年可按实际月份说明。",
        "has_written_contract": "双方是否签过书面劳动合同？",
        "termination_reason": "谁提出了解除劳动关系？给出的理由是什么，有没有提前书面通知？",
        "last_month_salary": "为核算代通知金，解除劳动合同前一个月的工资是多少元？",
    },
    "房屋租赁": {
        "user_role": "您是出租人还是承租人？",
        "monthly_rent": "合同约定的月租金是多少元？",
        "deposit": "实际支付了多少元押金？没有支付可以填 0。",
        "lease_term": "约定的租期从哪天开始，到哪天结束？",
        "disputed_clause": "合同对争议事项如何约定？请提供相关条款或说明没有约定。",
    },
    "民间借贷": {
        "user_role": "您是出借人还是借款人？",
        "principal_promised": "借条或合同约定的借款本金是多少元？",
        "pre_deducted_fee": "放款时预先扣除了多少元利息或费用？没有扣除可以填 0。",
        "agreed_annual_rate": "约定的利率是多少？请注明年利率或月利率，以及是否约定了利息。",
        "loan_date": "实际放款日期是哪一天？",
        "due_date": "双方约定哪一天还款？如果没有约定期限，请直接说明。",
        "lpr_1y": "合同成立时一年期 LPR 是多少？例如 3.1%。",
        "borrow_days": "这次希望核算的计息期间共多少天？",
    },
}

_ACTION = re.compile(
    r"起诉|维权|立案|诉状|仲裁申请|申请.{0,4}仲裁|证据|举证|取证|管辖|投诉|流程|步骤|怎么办|怎么讨|如何讨|怎么索赔|如何索赔|怎么告|去哪告"
)
_GENERAL = re.compile(
    r"法条|规定|什么是|是什么|何为|如何理解|第[零〇一二三四五六七八九十百千万\d]+条|上限|最长|怎么算的|如何计算|计算(?:标准|规则|方法|公式)|适用条件|哪些情形|一般来说|一般情况下"
)
_AMOUNT_REQUEST = re.compile(
    r"(?:赔|拿|给|付|补偿|赔偿|赔偿金|补偿金|利息|本息|还|领|主张)(?:到|得|我|给我|为|是|有|能有)?多少(?!天|年|份|种|倍)"
    r"|多少(?:钱|元|赔偿|补偿|利息)|(?:核算|估算|测算|算算|算一下|帮.{0,3}算)|(?:补偿金|赔偿金|利息)呢"
    r"|算(?:借期内|逾期)(?:的)?(?:利息|本息)|(?:计算|算出)(?:总额|金额|合计)"
)
CALC_SLOTS = {
    "劳动争议": {"work_months", "avg_monthly_salary"},
    "民间借贷": {
        "principal_promised",
        "pre_deducted_fee",
        "agreed_annual_rate",
        "lpr_1y",
        "borrow_days",
    },
}


def consultation_intent(category: str, question: str) -> str:
    """区分问计算规则、要实际金额和询问维权路径。仅实际金额可触发工具。"""
    subject = (
        category == "劳动争议"
        and re.search(
            r"经济补偿|补偿金|辞退|解雇|裁员|解除|开除|代通知金|2N|N\+1",
            question,
            re.IGNORECASE,
        )
    ) or (category == "民间借贷" and re.search(r"利息|本息|计息|砍头息|利率", question))
    general = _GENERAL.search(question)
    personal_amount = _AMOUNT_REQUEST.search(question)
    if general and not re.search(
        r"我|本案|月薪|工龄|帮忙算|本金\d|借了\d|月工资\d", question
    ):
        return "general"
    if (
        subject
        and not re.search(r"(?:不用|无需|不必|不需要|不想).{0,4}算", question)
        and (
            personal_amount
            or (
                not general and re.search(r"怎么算|计算|算利息|算赔偿|算补偿", question)
            )
        )
    ):
        return "calculate"
    if _ACTION.search(question):
        return "action"
    if general:
        return "general"
    return "assess"


def relevant_slots(category: str, question: str) -> set[str]:
    intent = consultation_intent(category, question)
    if intent == "calculate":
        slots = CALC_SLOTS[category].copy()
        if category == "劳动争议":
            if re.search(r"N\+1|代通知金|未提前通知", question, re.IGNORECASE):
                slots.add("last_month_salary")
            if re.search(r"(?:没|未)(?:有)?(?:说|说明|告知)(?:理由|原因)", question):
                slots.add("termination_reason")
        return slots
    if intent == "assess":
        if category == "劳动争议" and re.search(
            r"解除|辞退|解雇|开除|裁员|辞职", question
        ):
            return {"termination_reason"}
        if category == "房屋租赁" and re.search(
            r"扣押金|押金|提前解约|提前退租|违约金", question
        ):
            if "押金" in question and re.search(
                r"退(?:还)?(?:给)?我?多少|多少元|多少钱", question
            ):
                return {"deposit", "disputed_clause"}
            return {"disputed_clause"}
        if category == "民间借贷" and re.search(
            r"到期|逾期|能否要求.{0,5}还|能要求.{0,5}还", question
        ):
            return {"due_date"}
    return set()


def clarification_questions(
    profile: CaseProfile,
    asked_slots: Collection[str] = (),
    *,
    relevant: Collection[str] | None = None,
) -> dict[str, str]:
    """按已确认事实生成缺失项与话术，跳过已追问项和一般法理查询。"""
    questions = {}
    for slot, question in SLOT_RULES.get(profile.dispute_category, {}).items():
        if slot == "last_month_salary" and relevant is None:
            # 上月工资只用于代通知金，通用劳动案情清单仍只询问平均工资。
            continue
        if slot in asked_slots or (relevant is not None and slot not in relevant):
            continue
        value = (
            profile.user_role if slot == "user_role" else profile.key_numbers.get(slot)
        )
        # 数值 0、布尔 False 均为有意义的回答。
        if value is None or (isinstance(value, str) and not value.strip()):
            questions[slot] = question
    return questions
