"""生成供解析与风险审查测试使用的虚构合同。"""

from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

OUTPUT = Path(__file__).resolve().parents[1] / "data/demo_contracts"
NUMBERS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"]
LABOR = [
    ("期限", "合同自 2027 年 1 月 1 日起至 2027 年 12 月 31 日止。"),
    ("试用期", "合同第一至第六个月均为试用期，期满后再决定是否转正。"),
    ("岗位", "乙方在青禾路办公区担任运营专员，负责订单管理。"),
    ("工作时间", "每周工作五天，每日八小时，休息日为星期六、星期日。"),
    ("工资", "税前月工资为 8,000 元，每月十日通过银行支付上月工资。"),
    ("调岗", "甲方可单方变更工作地点并降薪四成，乙方无条件服从。"),
    ("社会保险", "乙方自愿放弃参保，甲方以每月 500 元补贴代替缴费。"),
    ("劳动保护", "甲方提供符合岗位要求的防护用品并组织上岗培训。"),
    ("离职", "乙方无论因何原因离职，均须支付违约金五万元，当月工资一律没收。"),
    ("竞业限制", "乙方离职后五年内不得从事同类业务，甲方不支付补偿。"),
    ("交接", "双方在离职时清点设备，分别保留签字确认的交接清单。"),
    ("合同份数", "本合同一式两份，双方各执一份。"),
]
LEASE = [
    ("房屋", "甲方将青禾路示例花园 3 栋 201 室出租给乙方居住。"),
    ("租期", "自 2027 年 1 月 1 日起至 2027 年 12 月 31 日止。"),
    ("租金", "月租金 3,000 元，乙方在每月五日前支付当月租金。"),
    ("押金", "乙方支付押金 6,000 元，租期届满后甲方无条件没收全部押金。"),
    ("交付", "交付时双方共同记录水电表读数，核对家具清单并签字。"),
    ("维修", "房屋结构及设施因自然老化损坏的，维修费用均由乙方承担。"),
    ("入户", "甲方有权随时进入房屋检查，无须事先通知或征得同意。"),
    ("安全", "即便室内甲醛严重超标，乙方也不得解除合同，甲方概不负责。"),
    ("费用", "乙方按实际用量承担水电费，甲方按月提供账单。"),
    (
        "提前解约",
        "甲方可提前三天收回房屋并免责，乙方提前退租一律支付半年租金作为违约金。",
    ),
    ("返还", "退租时双方共同查验设施，签署房屋返还记录并交还钥匙。"),
    ("合同份数", "本合同一式两份，双方各执一份。"),
]


def generate(output: Path = OUTPUT) -> list[Path]:
    output.mkdir(parents=True, exist_ok=True)
    files = []
    for title, a, b, clauses in [
        (
            "全日制劳动合同",
            "甲方（用人单位）：青禾示例科技有限公司",
            "乙方（劳动者）：林小禾",
            LABOR,
        ),
        ("房屋租赁合同", "甲方（出租人）：陆清", "乙方（承租人）：夏远", LEASE),
    ]:
        doc = Document()
        doc.core_properties.author = "LexGuard"
        doc.core_properties.title = title + "（风险审查测试）"
        section = doc.sections[0]
        section.page_width, section.page_height = Inches(8.5), Inches(11)
        section.top_margin = section.bottom_margin = section.left_margin = (
            section.right_margin
        ) = Inches(1)
        style = doc.styles["Normal"]
        style.font.name = "Times New Roman"
        style.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
        style.font.size = Pt(12)
        style.paragraph_format.line_spacing = Pt(20)
        style.paragraph_format.space_after = Pt(7)
        mark = doc.add_paragraph().add_run(
            "LEXGUARD   /   风险审查测试专用    ·    人物与条款均为虚构，请勿签署"
        )
        mark.font.size = Pt(10)
        mark.font.color.rgb = RGBColor.from_string("A3392F")
        heading = doc.add_paragraph()
        heading.paragraph_format.line_spacing = Pt(34)
        name = heading.add_run(title)
        name.bold = True
        name.font.size = Pt(22)
        name.font.color.rgb = RGBColor.from_string("124E47")
        doc.add_paragraph(a + "\n" + b)
        for number, (label, body) in zip(NUMBERS, clauses, strict=True):
            para = doc.add_paragraph()
            para.paragraph_format.keep_together = True
            term = para.add_run(f"第{number}条　{label}　")
            term.bold = True
            term.font.color.rgb = RGBColor.from_string("124E47")
            para.add_run(body)
        path = output / (title + "（风险审查测试）.docx")
        doc.save(path)
        files.append(path)
    return files


if __name__ == "__main__":
    for file in generate():
        print(file)
