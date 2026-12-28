"""同一组纯函数供 Python、FastMCP 和 LangChain 调用。金额单位为元。"""

from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal

from fastmcp import FastMCP
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, validate_call

Amount = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=2)]
Rate = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=10)]
Days = Annotated[int, Field(gt=0, strict=True)]
TerminationType = Literal[
    "economic_N", "no_notice_N_plus_1", "illegal_2N", "N", "N+1", "2N"
]


def _money(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@validate_call
def calc_labor_compensation(
    work_months: Annotated[int, Field(gt=0, strict=True)],
    avg_monthly_salary: Amount,
    local_avg_salary: Amount | None = None,
    termination_type: TerminationType = "economic_N",
    last_month_salary: Amount | None = None,
) -> dict:
    """按工作月数、离职前平均月工资、当地上年职工月均工资核算 N、N+1 或 2N。
    N+1 适用于劳动合同法第四十条选择额外支付一个月工资的情形，请提供上月工资。
    """
    if local_avg_salary == 0 or not avg_monthly_salary:
        raise ValueError("月平均工资和当地社平工资须为正数")
    mode = {
        "economic_N": "N",
        "no_notice_N_plus_1": "N+1",
        "illegal_2N": "2N",
    }.get(termination_type, termination_type)
    years, remainder = divmod(work_months, 12)
    months = Decimal(years)
    if remainder:
        months += Decimal("0.5") if remainder < 6 else Decimal(1)
    ceiling = 3 * local_avg_salary if local_avg_salary is not None else None
    capped = ceiling is not None and avg_monthly_salary > ceiling
    base = (
        min(ceiling, avg_monthly_salary) if ceiling is not None else avg_monthly_salary
    )
    paid_months = min(months, Decimal(12)) if capped else months
    rules = [
        "《劳动合同法》第四十七条：每满一年计一个月，余期满六个月计一月，未满计半月。"
    ]
    if capped:
        rules.append(
            "月工资超过当地社平工资三倍，基数取三倍社平工资，计发年限最高十二年。"
        )
    cap_step = (
        f"三倍社平工资 = {local_avg_salary} × 3 = {ceiling} 元，适用基数 {base} 元"
        if ceiling is not None
        else "缺少当地上年度社平工资，以下按未触发封顶估算，需核实基数和年限。"
    )
    steps = [
        f"{work_months} 个月 = {years} 年余 {remainder} 个月，折算 {months} 个月，计发 {paid_months} 个月",
        cap_step,
        f"N = {base} × {paid_months} = {base * paid_months} 元",
    ]
    notice = Decimal(0)
    multiplier = 1
    if mode == "2N":
        rules.append(
            "《劳动合同法》第四十八条、第八十七条：适用违法解除赔偿时按经济补偿标准的二倍支付。"
        )
        multiplier = 2
    elif mode == "N+1":
        rules.append(
            "《劳动合同法》第四十条及实施条例第二十条：代通知金按上一个月工资标准计算。"
        )
        if last_month_salary is None:
            rules.append("缺少上月工资，代通知金暂按月均工资估算，需核实。")
        notice = avg_monthly_salary if last_month_salary is None else last_month_salary
        steps.append(f"代通知金 = {notice} 元")
    total = _money(base * paid_months * multiplier + notice)
    steps.append(
        f"合计 = {base} × {paid_months} × {multiplier} + {notice} = {total} 元"
    )
    return {
        "mode": mode,
        "salary_base": float(base),
        "compensation_months": float(paid_months),
        "salary_capped": capped,
        "estimate": ceiling is None or (mode == "N+1" and last_month_salary is None),
        "years_capped": paid_months < months,
        "notice_pay": float(notice),
        "total_amount": float(total),
        "rules": rules,
        "steps": steps,
        "formula": "\n".join(steps),
    }


class InterestSegment(BaseModel):
    """按时间先后排列。未指定该段利率时沿用合同约定年利率。"""

    model_config = ConfigDict(extra="forbid")
    days: Days
    annual_rate: Rate | None = None


@validate_call
def calc_loan_overdue_interest(
    principal_promised: Amount,
    pre_deducted_fee: Amount,
    agreed_annual_rate: Rate,
    lpr_1y: Rate,
    borrow_days: Days | None = None,
    segments: list[InterestSegment] | None = None,
) -> dict:
    """按实际本金和合同成立时一年期 LPR 的四倍核算适用该上限的民间借贷单利。
    利率用小数（如 0.031），按 365 天折年。提供总天数或各段 days 和 annual_rate。
    """
    principal = principal_promised - pre_deducted_fee
    if principal <= 0 or lpr_1y <= 0:
        raise ValueError("扣除预扣费用后本金及成立时 LPR 必须为正数")
    if segments is None and borrow_days is not None:
        segments = [InterestSegment(days=borrow_days)]
    if not segments:
        raise ValueError("请提供借款天数或非空计息分段")
    days = sum(segment.days for segment in segments)
    if borrow_days is not None and days != borrow_days:
        raise ValueError("分段天数之和须等于总借款天数")
    ceiling = 4 * lpr_1y
    steps = [
        f"实际本金 = {principal_promised} - {pre_deducted_fee} = {principal} 元",
        f"保护年利率上限 = {lpr_1y} × 4 = {ceiling}",
    ]
    contracted = protected = Decimal(0)
    details = []
    for number, segment in enumerate(segments, 1):
        rate = (
            agreed_annual_rate if segment.annual_rate is None else segment.annual_rate
        )
        applied = min(rate, ceiling)
        # 先累加本金 × 年利率 × 天数，再统一折年，避免分段舍入误差。
        before = _money(protected / 365)
        contracted += principal * rate * segment.days
        protected += principal * applied * segment.days
        portion = _money(protected / 365) - before
        details.append(
            {
                "days": segment.days,
                "annual_rate": float(rate),
                "protected_rate": float(applied),
                "protected_interest": float(portion),
            }
        )
        steps.append(
            f"第 {number} 段：{principal} × {applied} × {segment.days} ÷ 365，累计舍入后本段 {portion} 元"
        )
    payable = _money(protected / 365)
    agreed = _money(contracted / 365)
    excess = agreed - payable
    steps.append(f"超出保护范围 = {agreed} - {payable} = {excess} 元")
    return {
        "actual_principal": float(principal),
        "rate_cap": float(ceiling),
        "interest_cap": float(_money(principal * ceiling * days / 365)),
        "agreed_interest": float(agreed),
        "protected_interest": float(payable),
        "excess_interest": float(excess),
        "total_amount": float(principal + payable),
        "segments": details,
        "steps": steps,
        "formula": "\n".join(steps),
        "rules": [
            "《民法典》第六百七十条：按扣除砍头息后的实际借款数额计息。",
            "民间借贷司法解释第二十五条、第二十八条：超出合同成立时一年期 LPR 四倍的利息部分不受支持。",
        ],
    }


mcp = FastMCP("LexGuard Legal Calculators")
LEGAL_TOOLS: list[StructuredTool] = []
for calculator in (calc_labor_compensation, calc_loan_overdue_interest):
    mcp.tool(calculator)
    LEGAL_TOOLS.append(StructuredTool.from_function(calculator))

if __name__ == "__main__":
    mcp.run()
