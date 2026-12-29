export const fields: Record<string, string> = {
  work_months: '工龄（月）', avg_monthly_salary: '平均月薪', local_avg_salary: '当地社平工资',
  last_month_salary: '上月工资', has_written_contract: '书面合同', termination_reason: '解除情况',
  monthly_rent: '月租金', deposit: '押金', lease_term: '租期', disputed_clause: '争议条款',
  principal_promised: '名义本金', pre_deducted_fee: '预扣金额', agreed_annual_rate: '年利率',
  loan_date: '放款日', due_date: '到期日', lpr_1y: '一年期 LPR', borrow_days: '计息天数',
  tuition_fee: '培训费（元）', refund_days: '退费门槛天数', refund_condition: '退费条件',
  refund_day_unit: '退费计时单位', elapsed_workdays: '已过工作日', refusal_limit: '拒录限制（次）',
  report_workdays: '报备期限（工作日）', return_limit_days: '逾期返校失权门槛（天）',
  recommendation_count: '已推荐岗位数', document_company: '材料署名公司', agreed_court: '约定管辖法院',
  arbitration_institution: '约定仲裁机构', arbitration_clause: '仲裁条款',
  delay_months: '延期（月）', contract_amount: '合同金额（元）', paid_amount: '实付金额（元）',
  user_role: '当事人身份', no_more_info: '无更多信息',
}

// MOCK 案情可能包含补充表单的原始 JSON。仅翻译已知字段，保留其他文本。
export function formatFact(line: string) {
  return line.replace(/\{[^{}]+\}/g, raw => {
    try {
      const entries = Object.entries(JSON.parse(raw))
      if (!entries.length || !entries.every(([key, value]) =>
        (Object.hasOwn(fields, key) || /^[\u4e00-\u9fff]+$/.test(key)) && typeof value !== 'object')) return raw
      return entries.map(([key, value]) => (fields[key] ?? key) + ' ' +
        (typeof value === 'boolean' ? (value ? '是' : '否') : String(value))).join('，')
    } catch {
      return raw
    }
  })
}
