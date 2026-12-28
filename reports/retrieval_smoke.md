# LexGuard 离线评测

MOCK · retrieval_smoke.json · legal_knowledge.jsonl · 10 题

retrieval × 10

使用本地 BM25 和模拟精排。排名只计有目标 ID 的题，前五未命中计零。旧法题须先召回指定废止记录，过滤后命中目标且全部引文现行。耗时包含首次建索引和对照查询。

| 指标 | 结果 |
| --- | ---: |
| Hit@5 | 100.0%（10/10） |
| MRR@5 | 1.0000 |
| 追问触发率 | 不适用（0 题） |
| 非追问题误触发率 | 不适用（0 题） |
| 旧法拦截率 | 不适用（0 题） |
| 工具与金额一致率 | 不适用（0 题） |
| 样例通过率 | 100.0%（10/10） |
| 累计耗时 | 808.7 ms |
| 平均耗时 | 80.9 ms |

## 逐题结果

| 编号 | 问题 | 通过 | 排名 | 耗时 ms | 目标与观测 | 前五 ID |
|---|---|---|---:|---:|---|---|
| 1 | 劳动合同法 第四十七条 经济补偿 | 是 | 1 | 583.4 | statute_labor_047  | statute_labor_047, statute_law_14710166_0047, statute_labor_dispute_arbitration_law_0047, statute_labor_087, statute_law_14710166_0041 |
| 2 | 劳动合同法实施条例 第二十条 上一个月的工资标准 | 是 | 1 | 34.6 | statute_labor_reg_020  | statute_labor_reg_020, statute_labor_contract_law_0020, statute_labor_047, statute_law_14710166_0036, statute_labor_contract_law_0085 |
| 3 | 民法典 第七百一十二条 维修义务 | 是 | 1 | 21.0 | statute_civil_712  | statute_civil_712, statute_civil_713, statute_civil_code_0750, statute_civil_code_0704, statute_civil_code_0612 |
| 4 | 民法典 第六百七十条 预先扣除利息 | 是 | 1 | 25.8 | statute_civil_670  | statute_civil_670, statute_law_1575d9ff_0026, statute_civil_code_0677, statute_civil_676, statute_civil_code_0674 |
| 5 | 民间借贷 第二十五条 一年期贷款市场报价利率四倍 | 是 | 1 | 28.7 | statute_loan_025  | statute_loan_025, statute_law_53a9a5fd_0025, statute_law_7143cd35_0025, statute_law_1575d9ff_0027, statute_law_1575d9ff_0028 |
| 6 | 劳动争议司法解释（二）第十九条 社会保险 | 是 | 1 | 28.3 | statute_law_89a38482_0019  | statute_law_89a38482_0019, statute_labor_dispute_arbitration_law_0019, statute_law_14710166_0019, statute_social_insurance_law_0019, statute_company_law_0019 |
| 7 | 指导案例237号 确认劳动关系 | 是 | 1 | 21.0 | case_guiding_237  | case_guiding_237, case_guiding_179, case_guiding_239, case_guiding_238, case_guiding_240 |
| 8 | 指导案例190号 竞业限制 | 是 | 1 | 15.6 | case_guiding_190  | case_guiding_190, case_guiding_184, case_guiding_064, case_guiding_112, statute_law_89a38482_0013 |
| 9 | 劳动合同法 第十九条 试用期 | 是 | 1 | 24.4 | statute_labor_019  | statute_labor_019, statute_labor_law_0019, statute_labor_contract_law_0021, statute_labor_contract_law_0039, statute_labor_contract_law_0017 |
| 10 | 民法典第五百八十五条 违约金 | 是 | 1 | 25.8 | statute_civil_585  | statute_civil_585, statute_law_4761701f_0020, statute_law_53a9a5fd_0065, statute_civil_code_0588, statute_law_53a9a5fd_0055 |
