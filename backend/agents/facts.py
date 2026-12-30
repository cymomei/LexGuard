"""案由边界、明确量值与跨轮案情合并。"""

import re
from decimal import Decimal

from backend.agents.slot_rules import SLOT_RULES
from backend.schemas.protocol import CaseProfile

LABOR = "劳动争议"
LOAN = "民间借贷"
LEASE = "房屋租赁"
TRAINING = "教育培训合同纠纷"
RENOVATION = "装饰装修合同纠纷"
CONSUMER = "消费者权益纠纷"
_EMPLOYMENT = re.compile(
    r"劳动关系|劳动合同|劳动争议|用人单位|拖欠工资|欠薪|辞退|开除|解雇|裁员|工伤|加班费"
)
_CIVIL_CASES = (
    (TRAINING, r"培训|考证班|辅导班|补习班|网课|学费|包就业|未就业.{0,5}退"),
    (RENOVATION, r"装修|装潢|家装"),
    ("承揽合同纠纷", r"承揽|定作人"),
    ("劳务合同纠纷", r"劳务费|劳务合同|提供劳务|劳务报酬"),
    ("委托合同纠纷", r"委托服务|委托合同|委托.{0,8}(?:办理|代办|找工作)"),
    (CONSUMER, r"预付|充值|会员卡|健身卡|网购|消费者|商家|假货|虚假宣传"),
    ("买卖合同纠纷", r"买卖|货款|交货|发货"),
    ("侵权责任纠纷", r"侵权|侵犯|名誉权|肖像权|人身损害|交通事故"),
    (
        "服务合同纠纷",
        r"服务合同|服务费|中介费|(?:就业|找工作|上班).{0,12}(?:收费|收钱|交钱|交费|押金)",
    ),
)
_SPECIAL_FIELDS = set().union(
    *SLOT_RULES.values(), {"local_avg_salary", "last_month_salary"}
)
_LABOR_EVIDENCE = {
    "has_written_contract": r"签|书面合同",
    "work_months": r"工龄|入职|工作时长|[一二两三四五六七八九十半\d]年|个月",
    "avg_monthly_salary": r"工资|薪|收入|每月|一个月",
    "local_avg_salary": r"社平|当地平均|当地.{0,8}职工",
    "last_month_salary": r"上月|上个月|前一个月",
}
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
_DEPOSIT_AMOUNT = re.compile(
    r"押金(?:金额|改为|更正为|调整为|一共|共计|实付|缴纳|交|缴|付|共|为|是|有|了|约|：|:)*"
    + _NUMBER
    + r"(?![\d笔次份成%倍天年月日]|个月|\.\d)(?:(?<=[\d千万])|(?=[元块]))[元块]?"
)
_PAID_DEPOSIT = re.compile(r"(?:交|付|缴|支付|缴纳|收取)了?" + _NUMBER + r"元?的?押金")
_DEPOSIT_MONTHS = re.compile(r"押" + _NUMBER + r"(?=付[一二两三四五六七八九十\d])")
_RENT_AS_DEPOSIT = re.compile(
    r"押金(?:为|是|等于|按|相当于|收取|：|:)?"
    + _NUMBER
    + r"(?:个?月(?:的?(?:房租|租金)|(?=$|[，、。；,！!？?]))|倍的?(?:月租金?|房租|租金))"
)
_AMOUNTS = {
    "avg_monthly_salary": r"(?:平均应发月?工资|平均月工资|月均工资|月工资|月薪|平均工资|工资|底薪)",
    "local_avg_salary": r"(?:当地社平工资|社平工资|当地平均工资)",
    "last_month_salary": r"(?:上月工资|上个月工资)",
    "principal_promised": r"(?:借款本金|合同本金|本金|借了?|借给|借款|借出|出借)",
    "pre_deducted_fee": r"(?:预扣|预先扣除|提前扣除|砍头息|先扣了?)",
    "monthly_rent": r"(?:月租金?|房租|租金)",
    "tuition_fee": r"(?:学费|培训费|课程费)",
}

_CJK = r"\u3400-\u9fff，。；：、！？（）【】《》“”‘’"
_PDF_SPACE = re.compile(
    rf"(?<=[{_CJK}])[^\S\r\n]+(?=[{_CJK}\d])|(?<=\d)[^\S\r\n]+(?=[{_CJK}])"
)
_DURATION = r"(\d+)个?(工作日|自然日|天|日)"
_REFUND_TERM = re.compile(
    r"(?:就业)?推荐(?:时间|期|期限)(?:累计)?(?:超过|满|达到|为|不少于)" + _DURATION
)
_REFUND_PROMISE = re.compile(
    _DURATION
    + r"(?:内|后|还|仍|都|也|若|如果|无法|没能|没有|没|未能|未|不能|不|找不到|未成功推荐乙方){1,6}"
    r"(?:就业|找到工作|工作|上岗|入职)[^，、。；]{0,12}(?:退[款费钱]|退还|包退)"
)
_CLAUSE_HEADER = re.compile(r"第[零〇一二三四五六七八九十百千万\d]+条")


def normalize_pasted_text(text: str) -> str:
    """只合并中文排版中的横向空白，保留英文边界、段落和数字之间的分隔。"""
    return _PDF_SPACE.sub("", text)


def is_contract_excerpt(text: str) -> bool:
    """合同内部条号、分款和义务描述，区别于法规查询和对合同的简短转述。"""
    parties = bool(re.search(r"甲方|乙方|本合同|本协议|本条第", text))
    numbered = len(re.findall(r"(?:^|[\n。；])\s*[(（]?\d+[）)、.．]", text)) >= 2
    if not parties and re.search(
        r"(?:法典|法|条例|解释|规定)》?第[零〇一二三四五六七八九十百千万\d]+条", text
    ):
        return False
    if _CLAUSE_HEADER.search(text):
        return (
            parties
            or numbered
            or bool(re.search(r"培训流程|就业保障|退费条件|违约责任|合同原文", text))
        )
    return (numbered and bool(re.search(r"合同|甲方|乙方|协议|双方|退费", text))) or (
        parties
        and len(text) >= 60
        and bool(re.search(r"应当|不得|视为|有权|承担|须|应于", text))
    )


def _training_terms(text: str) -> dict:
    values = {}
    # 只接受与退费条件直接相邻的期限。返校、重新计时、报备和实际经过天数各有自己的语境。
    term = _REFUND_TERM.search(text) or _REFUND_PROMISE.search(text)
    if term and re.search(
        r"我(?:已|已经)?(?:进入|结束)|目前|已过|已经|^进入",
        text[max(0, term.start() - 12) : term.start()],
    ):
        term = None
    if term:
        values["refund_days"] = int(term[1])
        if term[2] in {"工作日", "自然日"}:
            values["refund_day_unit"] = term[2]
    elapsed = re.search(
        r"(?:准备周(?:结束)?|进入(?:正式)?就业推荐期|推荐期)(?:后|已|已经|满|过了|累计|有|了|超过)*(\d+)个?工作日",
        text,
    )
    if elapsed and (not term or elapsed.start(1) != term.start(1)):
        values["elapsed_workdays"] = int(elapsed[1])
    if report := re.search(r"(\d+)个?工作日内(?:联系|报备|通知)", text):
        values["report_workdays"] = int(report[1])
    if return_days := re.search(
        r"超过(\d+)天方?才?返校[^。；]{0,35}不再承担退费", text
    ):
        values["return_limit_days"] = int(return_days[1])
    if limit := re.search(
        r"拒(?:绝)?(?:接受|收)?(?:offer|录用通知|岗位)(\d+|[一二两三四五六七八九十]+)次"
        r"(?=.{0,48}(?:视为|放弃|免责|不承担|及以上))",
        text,
        re.IGNORECASE,
    ):
        values["refusal_limit"] = int(_number(limit[1]))
    if count := re.search(
        r"(?:推荐|推|提供|介绍)(?:过|了|给我)+(\d+|[一二两三四五六七八九十]+)(?:个|份|次)",
        text,
    ):
        values["recommendation_count"] = int(_number(count[1]))
    if company := re.search(
        r"(?:甲方[:：]?|©|^|[^\u4e00-\u9fff])([\u4e00-\u9fff]{2,32}?有限公司)", text
    ):
        values["document_company"] = company[1]
    return values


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
    if re.search(r"就业推荐期|就业准备周|就业保障|推荐就业", text) and re.search(
        r"培训|学费|退费|返校|实训", text
    ):
        return TRAINING
    if _EMPLOYMENT.search(text) and not re.search(
        r"(?:培训|考证|学费|包就业).*(?:退费|退款|不退|退钱)", text
    ):
        return LABOR
    for category, pattern in _CIVIL_CASES:
        if re.search(pattern, text):
            return category
    if (
        re.search(r"租房|房屋租赁|租金|月租|房租|房东|租客|承租|出租房|退租", text)
        or _DEPOSIT_MONTHS.search(text)
        or _DEPOSIT_AMOUNT.fullmatch(text)
        or _PAID_DEPOSIT.fullmatch(text)
    ):
        return LEASE
    if re.search(r"借款|借钱|借了|借贷|借条|砍头息|出借|还钱|放款|年利率|年息", text):
        return LOAN
    if re.search(
        r"工资|月薪|劳动者|劳动法|入职|工龄|试用期|竞业|离职|解聘|经济补偿|辞职|调岗|降薪|加班",
        text,
    ):
        return LABOR
    return ""


def _extract_numbers(text: str, category: str) -> dict:
    values = {}
    for key, label in _AMOUNTS.items():
        if key not in SLOT_RULES.get(category, {}) and not (
            (category == LABOR and key in {"local_avg_salary", "last_month_salary"})
            or (category == TRAINING and key == "tuition_fee")
        ):
            continue
        source = text
        if key == "avg_monthly_salary":
            # 先屏蔽其他工资基数，避免「上月工资」中的「月工资」覆盖平均工资。
            source = re.sub(
                _AMOUNTS["last_month_salary"] + "|" + _AMOUNTS["local_avg_salary"],
                " ",
                text,
            )
        match = re.search(
            label
            + r"(?:改为|更正为|调整为|一共|共计|实付|缴纳|交|缴|付|共|为|是|有|了|约|：|:)*"
            + _NUMBER
            + r"(?![\d笔次份成%]|\.\d)",
            source,
        )
        if match:
            amount = _number(*match.groups())
            values[key] = int(amount) if float(amount).is_integer() else amount
    if category == LABOR:
        # 排除工资统计窗口、日历日期和提前通知期，避免将其叠加工龄。
        tenure = re.sub(
            r"\d{4}年(?:\d{1,2}月(?:\d{1,2}日)?)?"
            r"|(?:前|近|过去|提前|上|额外支付|支付)" + _NUMBER + r"个月"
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
        if re.search(
            r"无故|无理由|没有理由|以.{1,20}为由|因为|裁员|主动辞职|协商解除", text
        ):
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
        if due := re.search(
            r"(?:约定|应于|到期日是?)([^、。；]{1,16})(?:还款|归还|到期)", text
        ):
            values["due_date"] = due[1]
        elif re.search(r"未约定还款|没约定期限|已经?到期|尚未到期|已逾期", text):
            values["due_date"] = text
    if category == LEASE:
        if term := re.search(r"(?:租期|租赁期限)(?:为|是|：|:)?([^、。；]+)", text):
            values["lease_term"] = term[1]
        if re.search(r"约定|条款|合同写", text):
            values["disputed_clause"] = text
    if category == TRAINING:
        values.update(_training_terms(text))
    if institution := re.search(
        r"(?:提交|交由|约定由?|^|[、。；：])([\u4e00-\u9fff]{2,16}?仲裁委)(?:员会)?(?=仲裁|[、。；]|$)",
        text,
    ):
        values["arbitration_institution"] = institution[1] + "员会"
    if court := re.search(
        r"((?:甲方|乙方|被告|原告|合同履行|合同签订)(?:所在地|住所地|地)(?:人民)?法院)",
        text,
    ):
        values["agreed_court"] = court[1]
    return values


def _lease_deposit(
    text: str, amounts: dict, previous: CaseProfile, answering: str
) -> float | None:
    """只有明确的押金金额或押租关系才能确定押金，付款周期不计入押金。"""
    paid = _DEPOSIT_AMOUNT.search(text) or _PAID_DEPOSIT.search(text)
    if answering == "deposit" and not paid:
        paid = re.fullmatch(r"(?:交了|付了|缴了)?" + _NUMBER + r"元?", text)
    if paid:
        return _number(*paid.groups())
    months = _DEPOSIT_MONTHS.search(text) or _RENT_AS_DEPOSIT.search(text)
    if not months and answering == "deposit":
        months = re.fullmatch(_NUMBER + r"个?月(?:的?(?:租金|房租))?", text)
    rent = amounts.get("monthly_rent")
    if rent is None and previous.dispute_category == LEASE:
        rent = previous.key_numbers.get("monthly_rent")
    if months and isinstance(rent, (int, float)) and not isinstance(rent, bool):
        return float(Decimal(str(rent)) * Decimal(str(_number(*months.groups()))))
    return None


def extract_offline(
    message: str,
    previous: CaseProfile,
    prediction: CaseProfile | None = None,
    *,
    answering: str = "",
) -> CaseProfile:
    """在线也应用同一边界。模型可补足未覆盖的案由和事实，不能把消费期限当工龄或借期。"""
    message = normalize_pasted_text(message)
    # 用紧凑副本跨 PDF 软换行匹配，保存在档案中的原文保留段落及英文分词。
    text = re.sub(r"\s+", "", message).replace("，", "、").replace("％", "%")
    predicted = prediction or CaseProfile()
    category = previous.dispute_category if answering else _category(text)
    if previous.dispute_category == TRAINING and re.search(
        r"就业准备周|就业推荐|返校|拒收|退费权益|不承担退费|培训方向|推荐岗位", text
    ):
        category = TRAINING
    if (
        not category
        and previous.dispute_category
        and re.search(
            r"补充协议|写进|合同最后|提交.{2,16}仲裁|更正|改为|^补充|^其实|仲裁委|法院管辖|准备周|推荐期|返校|拒收|只推",
            text,
        )
    ):
        category = previous.dispute_category
    if not category:
        category = predicted.dispute_category.strip()
        if re.search(r"退费|退款|不退钱", text):
            category = (
                previous.dispute_category
                if previous.dispute_category not in SLOT_RULES
                else ""
            ) or (
                category if category and category not in SLOT_RULES else "服务合同纠纷"
            )
        elif (
            category == LABOR
            and re.search(r"就业|找工作|上班", text)
            and previous.dispute_category != LABOR
        ):
            category = previous.dispute_category or (
                "服务合同纠纷" if re.search("合同|收费|维权", text) else ""
            )
    category = category or previous.dispute_category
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
        and re.search(r"我被|把我辞退|我的月薪|我工作|我在.{0,12}工作", text)
        and category == LABOR
    ):
        role = "劳动者"
    values = {}
    facts = []
    if predicted.dispute_category == category and category != TRAINING:
        role = role or predicted.user_role
        facts = predicted.confirmed_facts
        allowed = set(SLOT_RULES.get(category, {}))
        if category == LABOR:
            allowed.update({"local_avg_salary", "last_month_salary"})
        values = {
            k: v
            for k, v in predicted.key_numbers.items()
            if v not in (None, "") and (k not in _SPECIAL_FIELDS or k in allowed)
        }
        if category == LABOR:
            for field, pattern in _LABOR_EVIDENCE.items():
                if field != answering and not re.search(pattern, text):
                    values.pop(field, None)
        agency = values.get("arbitration_institution")
        if (
            not isinstance(agency, str)
            or agency not in text
            or not agency.endswith("仲裁委员会")
        ):
            values.pop("arbitration_institution", None)
    elif category == TRAINING:
        # 保留用户讲述及协议原文，合同数字交由同一套规则解析，避免模型把支线期限重命名为主期限。
        role = role or (
            predicted.user_role if predicted.dispute_category == TRAINING else ""
        )
    extracted = _extract_numbers(text, category)
    if category == LEASE:
        values.pop("deposit", None)
        deposit = _lease_deposit(text, extracted, previous, answering)
        if deposit is not None:
            extracted["deposit"] = deposit
        if "押金" in text or answering == "deposit":
            # 原话也用于后续推理，避免模型摘要将月租复述成已付押金。
            facts = [message]
    if answering == "last_month_salary" and "avg_monthly_salary" not in extracted:
        values.pop("avg_monthly_salary", None)
    if category == LOAN and re.search(r"(?:预扣|扣除|先扣)了?一笔", text):
        values.pop("pre_deducted_fee", None)
    values.update(extracted)
    if answering in {
        "termination_reason",
        "disputed_clause",
        "due_date",
    } and not STOP.search(text):
        values[answering] = message
    if re.search(r"补充协议|仲裁委员会|仲裁条款", text):
        # 争议解决约定和补充协议保留原话，避免模型摘要改变指代。
        facts = [message]
    return CaseProfile(
        dispute_category=category,
        user_role=role,
        confirmed_facts=facts or [message],
        key_numbers=values,
    )


def merge_profile(
    previous: CaseProfile, extracted: CaseProfile, form: dict
) -> CaseProfile:
    category = extracted.dispute_category or previous.dispute_category
    if category != previous.dispute_category:
        previous = CaseProfile()
    values = previous.key_numbers.copy()
    incoming = extracted.key_numbers.copy()
    if category == TRAINING and "refund_days" in incoming:
        raw = "".join(extracted.confirmed_facts)
        if (
            values.get("refund_day_unit")
            and "refund_day_unit" not in incoming
            and not re.search(r"更正|改为|改成|实际是", raw)
        ):
            incoming.pop("refund_days")
        else:
            values.pop("refund_day_unit", None)
    if "agreed_court" in incoming:
        values.pop("arbitration_institution", None)
    elif "arbitration_institution" in incoming:
        values.pop("agreed_court", None)
    values.update(incoming)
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
