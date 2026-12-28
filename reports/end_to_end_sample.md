# LexGuard 离线评测

MOCK · end_to_end_sample.json · legal_knowledge.jsonl · 8 题

qa × 2 / clarify × 2 / obsolete × 2 / calculate × 2

使用本地 BM25 和模拟精排。排名只计有目标 ID 的题，前五未命中计零。旧法题须先召回指定废止记录，过滤后命中目标且全部引文现行。耗时包含首次建索引和对照查询。

| 指标 | 结果 |
| --- | ---: |
| Hit@5 | 100.0%（4/4） |
| MRR@5 | 0.5208 |
| 追问触发率 | 100.0%（2/2） |
| 非追问题误触发率 | 0.0%（0/6） |
| 旧法拦截率 | 100.0%（2/2） |
| 工具与金额一致率 | 100.0%（3/3） |
| 样例通过率 | 100.0%（8/8） |
| 累计耗时 | 1267.1 ms |
| 平均耗时 | 158.4 ms |

## 逐题结果

| 编号 | 问题 | 通过 | 排名 | 耗时 ms | 目标与观测 | 前五 ID |
|---|---|---|---:|---:|---|---|
| Q01 | 劳动合同法第四十七条对经济补偿有什么规定？ | 是 | 3 | 599.7 | statute_labor_047  | statute_law_14710166_0047, statute_labor_dispute_arbitration_law_0047, statute_labor_047, statute_labor_contract_law_0097, statute_labor_046 |
| Q02 | 民法典第七百一十二条对租赁物的维修义务如何规定？ | 是 | 1 | 46.0 | statute_civil_712  | statute_civil_712, statute_civil_713, statute_civil_code_0750, statute_civil_code_0757, statute_civil_code_0709 |
| H01 | 公司辞退了我，能赔多少？ | 是 | — | 44.9 |  追问 work_months、avg_monthly_salary calc_labor_compensation total_amount=32000.0 | statute_law_14710166_0047, statute_labor_047, statute_labor_dispute_arbitration_law_0047, statute_labor_087, statute_labor_contract_law_0085 |
| H02 | 我借款本金10000元，没有预扣，年利率12%，请帮忙算利息。 | 是 | — | 3.0 |  追问 lpr_1y、borrow_days |  |
| D01 | 合同法第二百条规定借款的利息不得预先在本金中扣除，现行规定是什么？ | 是 | 4 | 407.5 | statute_civil_670 过滤前旧法 statute_old_contract_200 | statute_company_law_0200, statute_civil_code_0200, case_guiding_072, statute_civil_670, case_guiding_057 |
| D02 | 合同法第二百二十条规定出租人应当履行租赁物的维修义务，现行规定是什么？ | 是 | 2 | 112.9 | statute_civil_712 过滤前旧法 statute_old_contract_220 | statute_civil_713, statute_civil_712, statute_civil_code_0726, statute_civil_code_0750, statute_law_9d16795a_0013 |
| C01 | 我月薪45000元，当地社平工资11000元，工作了14年3个月被公司违法辞退，按2N计算赔偿金。 | 是 | — | 29.3 |   calc_labor_compensation total_amount=792000.0 | statute_law_14710166_0047, statute_labor_047, statute_labor_dispute_arbitration_law_0047, statute_labor_087, statute_labor_contract_law_0085 |
| C02 | 我借款本金10000元，预扣1000元，约定年利率24%，LPR为3.1%，借款365天，利息多少？ | 是 | — | 23.8 |   calc_loan_overdue_interest actual_principal=9000.0 protected_interest=1116.0 excess_interest=1044.0 total_amount=10116.0 | statute_law_1575d9ff_0026, statute_law_1575d9ff_0027, statute_law_1575d9ff_0029, statute_law_1575d9ff_0028, statute_loan_025 |
