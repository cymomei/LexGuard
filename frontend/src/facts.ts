export const fields: Record<string, string> = {
  work_months: '工龄（月）', avg_monthly_salary: '平均月薪', local_avg_salary: '当地社平工资',
  last_month_salary: '上月工资', has_written_contract: '书面合同', termination_reason: '解除情况',
  monthly_rent: '月租金', deposit: '押金', lease_term: '租期', disputed_clause: '争议条款',
  principal_promised: '名义本金', pre_deducted_fee: '预扣金额', agreed_annual_rate: '年利率',
  loan_date: '放款日', due_date: '到期日', lpr_1y: '一年期 LPR', borrow_days: '计息天数',
  user_role: '当事人身份', no_more_info: '无更多信息',
}

// MOCK 案情可能包含补充表单的原始 JSON。仅翻译已知字段，保留其他文本。
export function formatFact(line: string) {
  return line.replace(/\{[^{}]+\}/g, raw => {
    try {
      const entries = Object.entries(JSON.parse(raw))
      if (!entries.every(([key]) => Object.hasOwn(fields, key))) return raw
      return entries.map(([key, value]) => fields[key] + ' ' +
        (typeof value === 'boolean' ? (value ? '是' : '否') : String(value))).join('，')
    } catch {
      return raw
    }
  })
}
