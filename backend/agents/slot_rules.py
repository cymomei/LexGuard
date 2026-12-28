"""槽位键与 CaseProfile 及计算工具对齐，字典顺序即追问顺序。"""

from collections.abc import Collection

from backend.schemas.protocol import CaseProfile

SLOT_RULES: dict[str, dict[str, str]] = {
    "劳动争议": {
        "user_role": "您是劳动者还是用人单位？",
        "work_months": "在这家单位累计工作了几个月？也可以提供入职日期和离职日期。",
        "avg_monthly_salary": "离职前 12 个月的平均应发月工资是多少元？工作未满一年可按实际月份说明。",
        "has_written_contract": "双方是否签过书面劳动合同？",
        "termination_reason": "谁提出了解除劳动关系？给出的理由是什么，有没有提前书面通知？",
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


def clarification_questions(
    profile: CaseProfile,
    asked_slots: Collection[str] = (),
    *,
    relevant: Collection[str] | None = None,
) -> dict[str, str]:
    """按已确认事实生成缺失项与话术，跳过已追问项和一般法理查询。"""
    questions = {}
    for slot, question in SLOT_RULES.get(profile.dispute_category, {}).items():
        if slot in asked_slots or (relevant is not None and slot not in relevant):
            continue
        value = (
            profile.user_role if slot == "user_role" else profile.key_numbers.get(slot)
        )
        # 数值 0、布尔 False 均为有意义的回答。
        if value is None or (isinstance(value, str) and not value.strip()):
            questions[slot] = question
    return questions
