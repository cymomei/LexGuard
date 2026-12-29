"""咨询答复的引文回填与离线展示。"""

import re
from collections.abc import AsyncIterator

from langchain_core.messages import BaseMessage

from backend.agents.citation_check import BOOK_TITLE, supported_references
from backend.agents.facts import (
    LABOR,
    LEASE,
    LOAN,
    RENOVATION,
    TRAINING,
    is_contract_excerpt,
)
from backend.agents.slot_rules import clarification_questions, consultation_intent
from backend.prompts.templates import (
    ACTION_PROMPT,
    ASSESSMENT_PROMPT,
    CALCULATION_PROMPT,
    CLAUSE_PROMPT,
    FOLLOWUP_PROMPT,
    FOLLOWUP_QUESTIONS,
    TRAINING_GROUNDING,
)
from backend.schemas.protocol import CaseProfile, LegalCitation

_MARKER = re.compile(r"[\[【]\s*依据\s*(\d{1,4})\s*[\]】]")
_UNSUPPORTED = "该项依据未能核实，请以本轮法条卡片为准。"
_COUNT = re.compile(
    r"(?:至少|不少于|不低于|超过|达到)?\s*([\d一二两三四五六七八九十百]+)\s*次"
)
_PLAIN_LAW = re.compile(
    r"(?<!《)(?:中华人民共和国)?(?:民事诉讼法|劳动争议调解仲裁法|仲裁法|民法典|消费者权益保护法|消保法|消法|劳动合同法|劳动法)"
    r"(?=\s*(?:第|规定|明确|要求|的规定|[，。；]|$))"
)


# 用用户原话和档案判断已答主题，不将模型上一轮自己提出的问题当作事实。
_QUESTIONS = {
    "承诺载体": r"写进|写在|写入|正式合同|补充协议|宣传|聊天|口头|合同.{0,5}(?:写|载明|约定|承诺).{0,6}(?:退款|退费|未就业)|承诺.{0,6}(?:合同|书面)|书面.{0,3}承诺",
    "实付金额": r"多少钱|多少元|金额|实付|学费|培训费|交了多少|支付了多少",
    "争议解决方式": r"争议解决|管辖|仲裁|哪家法院|哪个法院|约定法院",
    "合同限制条件": r"限制条件|退费限制|退款限制|附加条件|额外条件|其他条件|免责条款|退费条件",
    "推荐期进度": r"已.{0,8}(?:进入|满|超过)|多少.{0,2}工作日|推荐期.{0,8}(?:多久|多长|几天|超过|满)|准备周.{0,5}(?:结束|过去)|\d+个?工作日",
    "岗位数量": r"(?:推荐|推过|提供|收到|推了).{0,10}(?:几|多少|岗位|offer)|几个岗位|几份offer",
    "拒录情况": r"拒绝|拒收|拒录|没去|拒过",
}


def known_topics(profile: CaseProfile, inputs: list[str]) -> set[str]:
    text = re.sub(r"\s+", "", "\n".join([*inputs, *profile.confirmed_facts]))
    values = profile.key_numbers
    topics = set()
    if re.search(
        r"合同(?:上|中|内|里)?(?:明确|有|已)?(?:写|约定|载明)|(?:写进|写入|写在|列入).{0,6}(?:合同|协议)|补充协议|仅.{0,3}(?:口头|微信)|只在.{0,4}(?:聊天|宣传)|合同里",
        text,
    ):
        topics.add("承诺载体")
    if any(is_contract_excerpt(line) for line in [*inputs, *profile.confirmed_facts]):
        topics.update({"承诺载体", "合同限制条件"})
    if "tuition_fee" in values or re.search(
        r"(?:学费|实付|培训费|已付).{0,6}\d+元", text
    ):
        topics.add("实付金额")
    if (
        values.get("agreed_court")
        or values.get("arbitration_institution")
        or re.search(
            r"(?:无|没有|未约定|没写).{0,6}(?:仲裁|管辖)|提交.{2,16}仲裁委|法院管辖",
            text,
        )
    ):
        topics.add("争议解决方式")
    if "elapsed_workdays" in values or re.search(
        r"(?:我|目前|已经).{0,8}(?:满|超过|已有)\d+个?工作日|还没进入推荐期", text
    ):
        topics.add("推荐期进度")
    if "recommendation_count" in values or re.search(
        r"没(?:有)?推|从未推荐|一个都没推", text
    ):
        topics.add("岗位数量")
    if re.search(r"我(?:没去|拒绝|没拒|拒收)|从未拒|没有拒|没拒过|拒绝过\d+次", text):
        topics.add("拒录情况")
    return topics


def answer_instructions(mode: str, known: set[str], profile: CaseProfile) -> str:
    prompt = {
        "action": ACTION_PROMPT,
        "clause": CLAUSE_PROMPT,
        "followup": FOLLOWUP_PROMPT,
        "calculate": CALCULATION_PROMPT,
    }.get(mode, ASSESSMENT_PROMPT)
    if mode in {"action", "clause", "followup"}:
        prompt += FOLLOWUP_QUESTIONS.format(known="、".join(sorted(known)) or "无")
        if profile.dispute_category == TRAINING:
            prompt += TRAINING_GROUNDING + _contract_constraints(profile)
    return prompt


def _contract_constraints(profile: CaseProfile) -> str:
    """把原文里的条件和后续履行数据并列给模型，避免把门槛当作实际行为。"""
    values = profile.key_numbers
    facts = re.sub(r"\s+", "", "".join(profile.confirmed_facts))
    constraints = []
    days = values.get("refund_days")
    elapsed = values.get("elapsed_workdays")
    if days and values.get("refund_day_unit") == "工作日":
        if f"超过{days}个工作日" in facts:
            constraints.append(
                f"退费计时条件严格为 > {days} 个工作日。保留原词“累计超过”，等于门槛当天尚不满足。"
            )
        if elapsed is not None:
            constraints.append(
                f"用户自述已过 {elapsed} 个工作日。假设正常起算且没有暂停、重算，先给对比结论。"
            )
    if limit := values.get("refusal_limit"):
        constraints.append(f"合同拒收门槛为 {limit} 次，不代表用户实际拒绝了这些次数。")
        count = values.get("recommendation_count")
        if count is not None and count < limit:
            constraints.append(
                f"只推过 {count} 个岗位，即使全部按拒录计算也低于门槛。正式 offer 是否发出未知。"
            )
    if court := values.get("agreed_court"):
        constraints.append(
            f"仅在签章主体核实且管辖约定有效时，可向{court}中有管辖权的基层法院起诉。不要引用实体条文证明管辖。"
        )
    if fee := values.get("tuition_fee"):
        constraints.append(
            f"学员实付 {fee} 元。付款义务人是培训机构，收款人是学员。若约定全额退费且条件满足，"
            "在说明请求理由后另起一行仅写[退费请求]，由系统按已确认金额填入请求原文。"
        )
    return "\n" + "\n".join(constraints)


def _answered(question: str, known: set[str]) -> bool:
    compact = re.sub(r"\s+", "", question)
    return any(re.search(_QUESTIONS[topic], compact, re.IGNORECASE) for topic in known)


def _reference(source: LegalCitation) -> str:
    if source.doc_type == "guiding_case":
        return source.article_no
    return f"{source.title}{source.article_no}"


_FREE_REFERENCE = re.compile(
    rf"(?:根据|依据|依照|参照|按照|适用|见)?\s*(?:《{BOOK_TITLE}》(?:的?\s*第[零〇一二三四五六七八九十百千万\d]+条)?"
    r"|(?:合同|协议|本约定)?第[零〇一二三四五六七八九十百千万\d]+条|指导案例[零〇一二三四五六七八九十百千万\d]+号)"
)


def _checked_line(text: str, sources: list[LegalCitation]) -> str:
    def replace(match: re.Match) -> str:
        index = int(match[1])
        if (
            1 <= index <= len(sources)
            and sources[index - 1].validity_status == "现行有效"
        ):
            source = sources[index - 1]
            # 允许提起诉讼的条文不能充当地域管辖依据。
            preceding = text[: match.start()].rsplit("。", 1)[-1]
            if (
                re.search(r"(?:所在地|住所地|履行地|管辖).{0,45}法院.{0,8}$", preceding)
                and "管辖" not in source.content
            ):
                return ""
            return _reference(source)
        return "（该项依据未能核实）"

    def valid(sentence: str) -> bool:
        plain = sentence.replace("**", "")
        return supported_references(_PLAIN_LAW.sub(r"《\g<0>》", plain), sources)

    text = _MARKER.sub(replace, text)
    if valid(text):
        return text

    # 只移除失配的引文，不截掉整句的主语、列表前缀或证据名称。
    def clean(match: re.Match) -> str:
        if valid(match.group()):
            return match.group()
        return "（引文待核实）"

    repaired = _FREE_REFERENCE.sub(clean, _PLAIN_LAW.sub(r"《\g<0>》", text))
    return repaired if valid(repaired) else _UNSUPPORTED


async def verified_chunks(
    stream: AsyncIterator[BaseMessage],
    sources: list[LegalCitation],
    *,
    evidence_facts: str | None = None,
    known: set[str] | None = None,
    profile: CaseProfile | None = None,
    mode: str = "",
) -> AsyncIterator[str]:
    """跨 token 缓存到行边界，先校验再发 SSE，避免截断的条号提前显示。"""

    allowed_counts = set(_COUNT.findall(evidence_facts or ""))
    remaining_questions = 1 if mode == "followup" else 3
    refund_shown = False
    training = profile and profile.dispute_category == TRAINING
    values = profile.key_numbers if training else {}
    fee = values.get("tuition_fee")
    company = re.escape(values.get("document_company") or "培训机构")

    def checked_count(match: re.Match) -> str:
        return match.group() if match[1] in allowed_counts else "约定次数"

    def checked(block: str) -> str:
        nonlocal remaining_questions, refund_shown
        if training:
            block = _check_training_details(block, profile)
        if evidence_facts is not None:
            # 证据建议不能凭空增加出勤或岗位推荐次数门槛。
            block = _COUNT.sub(checked_count, block)
        lines = []
        for line in block.split("\n"):
            if fee:
                # 有的模型在请求标记后另起一行又逐字复述收付款方与金额。
                if refund_shown and re.fullmatch(
                    rf"\s*(?:{company}|被告|甲方)向(?:你|本人|原告)(?:返还|退还)(?:学费|培训费)(?:人民币)?{fee}元[。 ]*",
                    line,
                ):
                    continue
                if re.search(r"请求(?:判令被告|裁决被申请人)向本人返还", line):
                    refund_shown = True
            if (
                known is not None
                and line.rstrip().endswith(("？", "?"))
                and not line.startswith("#")
            ):
                kept = []
                for part in re.split(r"(?<=[？?。！])", line):
                    if part.endswith(("？", "?")):
                        if not remaining_questions or _answered(part, known):
                            continue
                        if "拒录情况" not in known and re.search(
                            r"你(?:曾|已)?拒(?:绝|收)(?:的|过|了)?[两二\d]+次", part
                        ):
                            continue
                        remaining_questions -= 1
                    kept.append(part)
                line = "".join(kept)
                if not line.strip():
                    continue
            lines.append(_checked_line(line, sources))
        return "\n".join(lines)

    pending = ""
    async for chunk in stream:
        text = chunk.text
        if not text:
            continue
        if pending and text.startswith("\n"):
            yield checked(pending)
            pending = ""
        pending += text
        if pending.endswith(("\n", "。", "！", "？")):
            yield checked(pending)
            pending = ""
    if pending:
        yield checked(pending)


def _check_training_details(text: str, profile: CaseProfile) -> str:
    values = profile.key_numbers
    facts = "".join(profile.confirmed_facts)
    if fee := values.get("tuition_fee"):
        order = "裁决被申请人" if values.get("arbitration_institution") else "判令被告"
        request = f"请求{order}向本人返还培训费人民币{fee}元"
        text = text.replace("[退费请求]", request + "。").replace(
            "【退费请求】", request + "。"
        )
        # 模型直接撰写请求时，校正“请向机构返还”这类付款方向倒置的句子。
        company = re.escape(values.get("document_company") or "培训机构")
        text = re.sub(
            rf"(?:请|应|可|判令|请求|你)*向(?:{company}|培训机构|甲方|被告|被申请人)(?:返还|退还)(?:学费|培训费|费用)?(?:人民币)?[\d,.]+元",
            request,
            text,
        )
    if "乙方同意的除外" in re.sub(r"\s+", "", facts) and "书面同意" not in facts:
        text = text.replace("书面同意", "同意")
    # 逐段生成时模型可能省略后文的工作日单位。只修正有明确单位且不与返校期限冲突的数字。
    if values.get("refund_day_unit") == "工作日" and (
        days := values.get("refund_days")
    ) != values.get("return_limit_days"):
        text = re.sub(
            rf"(?<!\d){days}\s*(?:天|日)(?!期|[\d])",
            f"{days}个工作日",
            text,
        )
        if f"超过{days}个工作日" in re.sub(r"\s+", "", facts):
            text = re.sub(
                rf"(推荐期|累计|约定|→\s*)满(?={days}个工作日)",
                r"\1超过",
                text,
            )
    # 只有一条合同原文时，模型偶尔把该条内的分款误写为独立条号。
    headers = re.findall(r"第[零〇一二三四五六七八九十百千万\d]+条", facts)
    if len(headers) == 1:
        subitems = set(re.findall(r"(?:^|\n)\s*(\d+)[.．、]", facts))
        text = re.sub(
            r"\[?合同第(\d+)条\]?",
            lambda m: f"合同{headers[0]}第{m[1]}款" if m[1] in subitems else m[0],
            text,
        )
    # 不能从页脚公司名推定具体区县法院，也不能为投诉设置诉前等待期。
    if court := values.get("agreed_court"):
        text = re.sub(
            r"(?P<prefix>向|即|由|为|至|[（(])(?P<court>[\u4e00-\u9fff]{2,20}(?:区|县|市)人民法院)",
            lambda m: m[0] if m["court"] in facts else m["prefix"] + court,
            text,
        )
        text = text.replace(f"{court}为{court}", f"约定管辖法院为{court}")
    if report := values.get("report_workdays"):
        text = re.sub(
            rf"(?<!\d){report}\s*(?:天|日)(?=内(?:联系|报备|通知))",
            f"{report}个工作日",
            text,
        )
    text = re.sub(
        r"(?:若|如)\d+个?(?:工作)?[天日]内(?:未|无)(?:获|实质)?(?:回应|解决|回复|处理|果)[，,]",
        "若协商无果，",
        text,
    )
    text = re.sub(
        r"\d+个?(?:工作)?[天日]内(?=(?:仍)?(?:不退|退款|退还))",
        lambda m: m[0] if m[0] in facts else "合理期限内",
        text,
    )
    if "LPR" not in facts.upper():
        text = re.sub(
            r"（[^（）\n]*LPR[^（）\n]*）", "（计息依据及起算日需另行核实）", text
        )
    return text


def action_basis(category: str, sources: list[LegalCitation]) -> str:
    """只给匹配到实际规则的条文配说明，防止把合同变更依据误标成停工索赔依据。"""
    rules = {
        TRAINING: [
            (
                "经营者和消费者有约定",
                "核实退费承诺是否成为合同内容，约定合法有效时经营者应按约履行。",
            ),
            (
                "退回预付款",
                "若属于预收款消费且经营者未按约提供服务，可要求依约履行或退回预付款，并核对利息和必要费用。",
            ),
            (
                "根据与经营者达成的仲裁协议",
                "消费争议可投诉、调解，也可依仲裁协议申请仲裁或依法起诉。",
            ),
        ],
        RENOVATION: [
            (
                "协商一致，可以变更合同",
                "核实双方是否就增项和价款达成一致，单方报价本身不能证明已变更。",
            ),
            (
                "继续履行、采取补救措施",
                "若无正当理由停工或逾期，可依实际情况请求继续履行、补救或赔偿损失。",
            ),
            (
                "损失赔偿额应当相当于",
                "证明延误与损失的因果关系，赔偿范围还受订约时可预见性的限制。",
            ),
        ],
    }
    lines = []
    expected_title = "消费者权益保护法" if category == TRAINING else "民法典"
    for phrase, explanation in rules.get(category, []):
        for source in sources:
            if (
                source.doc_type == "statute"
                and source.validity_status == "现行有效"
                and source.title.strip("《》").removeprefix("中华人民共和国")
                == expected_title
                and phrase in source.content
            ):
                lines.append(f"- {_reference(source)}　{explanation}")
                break
    return "\n\n## 现行依据\n" + "\n".join(lines) if lines else ""


def _offline_advice(
    profile: CaseProfile, mode: str, citations: list[LegalCitation]
) -> str:
    """离线演示同样使用已确认槽位和本轮卡片，线上由模型完整撰文。"""
    category = profile.dispute_category
    values = profile.key_numbers
    known = known_topics(profile, [])
    term = (
        str(values["refund_days"])
        + (
            "个工作日"
            if values.get("refund_day_unit") == "工作日"
            else values.get("refund_day_unit", "天")
        )
        if "refund_days" in values
        else "约定期限"
    )
    agency = values.get("arbitration_institution")
    company = values.get("document_company")
    limit = values.get("refusal_limit")
    count = values.get("recommendation_count")
    elapsed = values.get("elapsed_workdays")
    paragraphs = []
    questions = []
    if mode == "clause":
        paragraphs.append(
            "先核对合同约定的履行条件、失权后果和对方能否证明已作醒目提示。"
        )
        if category == TRAINING:
            if "就业准备周" in "".join(profile.confirmed_facts):
                paragraphs.append(
                    f"培训考核、项目实训和就业准备周结束后，核对正式进入就业推荐期的日期。累计超过{term}的计算须排除准备周，保存起算通知和推荐记录。"
                )
            if limit:
                paragraphs.append(
                    f"拒收 offer 达到{limit}次才涉及退费限制。核实录用通知、岗位方向、薪酬和地域，保存不匹配的证据。若格式条款不合理排除主要权利，可抗辩其效力。"
                )
            questions = [
                f"正式就业推荐期累计超过{term}了吗？",
                "机构推荐过几个岗位，有拒收记录吗？",
                "合同如何约定争议解决？",
            ]
        if company:
            paragraphs.append(f"材料署名为{company}，请对照甲方签章核实主体。")
    elif mode == "followup":
        if category == TRAINING and "承诺载体" in known and elapsed is None:
            paragraphs.append(
                f"已明确承诺载体，举证重点转到{term}未就业退款的具体条件和履行记录。"
            )
        if elapsed is not None and values.get("refund_day_unit") == "工作日":
            comparison = "已超过" if elapsed > values["refund_days"] else "尚未超过"
            paragraphs.append(
                f"若推荐期已经按约起算且未重算，{elapsed}个工作日{comparison}{term}。"
            )
        if limit and count is not None and count < limit:
            paragraphs.append(
                f"只推荐{count}个岗位，即使都算作拒绝，也未达到{limit}次的失权门槛。核对岗位与正式 offer 的区别。"
            )
        if agency:
            paragraphs.append(
                f"若约定有效且涵盖本案，法院通常不予受理，应向{agency}申请仲裁，提交仲裁协议与申请书。"
            )
        elif court := values.get("agreed_court"):
            paragraphs.append(
                f"核实签章和管辖条款效力后，可按{court}的约定向有管辖权的基层法院起诉。"
            )
        if fee := values.get("tuition_fee"):
            paragraphs.append(
                f"若符合全额退款条件，可请求{'裁决' if agency else '判令'}{company or '对方'}返还培训费{fee}元。"
            )
        if not paragraphs:
            paragraphs.append(
                f"把这次补充的“{profile.confirmed_facts[-1][:80]}”与原约定、对方履行记录对照，明确哪些义务仍未履行。"
            )
    else:
        if category == LABOR:
            paragraphs.append(
                "劳动争议通常先申请劳动仲裁，保存劳动合同、工资流水、考勤、工作指令和解除通知。"
            )
        else:
            if category == LEASE or category == RENOVATION:
                paragraphs.append("核对有效商事仲裁协议和房屋所在地专属管辖。")
            elif "侵权" in category:
                paragraphs.append(
                    "核对侵权行为地和被告住所地，保存损害后果和因果关系证据。"
                )
            else:
                paragraphs.append(
                    f"{category}先核对商事仲裁协议，若无有效仲裁约定，再核对管辖条款、被告住所地和合同履行地。"
                )
            if category == TRAINING:
                paragraphs.append(
                    f"核对{term}未就业退费条件，保存合同、缴费、求职配合、催告和拒退记录。书面要求依约退款，可向12315投诉。"
                )
                questions = [
                    "承诺写在合同里还是宣传材料里？",
                    "实付学费是多少？",
                    "合同有仲裁约定吗？",
                    "机构拒退的理由是什么？",
                ]
            elif category == RENOVATION:
                paragraphs.append(
                    "核实增项签证与付款节点，保留停工通知和现场记录，书面要求复工，并按有效约定主张违约金。"
                )
            elif category == LOAN:
                paragraphs.append(
                    "核实借条、实际到账与还款期限，书面催收未清偿本金及有依据的利息。"
                )
            paragraphs.append(
                "可以起诉时通过法院线上立案，提交起诉状、主体信息和证据，跟进补正和缴费。"
            )
    basis = action_basis(category, citations) if mode == "action" else ""
    paragraphs.append(
        basis or "适用依据为" + "、".join(_reference(c) for c in citations[:2]) + "。"
    )
    paragraphs.extend([q for q in questions if not _answered(q, known)][:3])
    return "\n\n".join(paragraphs)


def offline_answer(
    profile: CaseProfile,
    question: str,
    citations: list[LegalCitation],
    results: list[dict],
    *,
    mode: str | None = None,
) -> str:
    law = "\n".join(
        _checked_line(f"{_reference(c)}：{c.content}", citations) for c in citations[:2]
    )
    category = profile.dispute_category
    intent = mode or consultation_intent(category, question)
    if intent in {"action", "clause", "followup"}:
        return _offline_advice(profile, intent, citations)
    if intent != "calculate":
        return f"{citations[0].content}\n\n## 适用依据（大前提）\n{_reference(citations[0])}\n请结合实际履行情况核对上述条件。"
    if not results:
        return (
            "信息不足，暂不核算金额。仍需核对："
            + " ".join(
                clarification_questions(
                    profile, relevant=profile.missing_critical_slots
                ).values()
            )
            + f"\n\n{law}"
        )
    result = results[0]
    if "error" in result:
        return result["error"]
    if category == LABOR:
        condition = (
            "若违法解除成立且符合赔偿条件"
            if result["mode"] == "2N"
            else "若符合相应解除条件"
        )
        conclusion = (
            f"{condition}，按 {result['mode']} 核算为 {result['total_amount']} 元。"
        )
        advice = "核对解除事由和通知时间，保存劳动合同、工资流水、考勤和解除通知。可申请劳动仲裁。"
    else:
        conclusion = f"按实际本金 {result['actual_principal']} 元核算，受保护利息为 {result['protected_interest']} 元。"
        advice = "核对实际到账本金、合同成立日及利息约定，保留借条、流水和催告记录。"
    facts = "；".join(profile.confirmed_facts[-3:])
    return (
        f"{conclusion}\n{result['formula']}\n\n## 法定依据（大前提）\n{law}\n"
        f"## 事实核对（小前提）\n{facts}\n\n## 结论与行动建议\n{advice}"
    )
