import test from 'node:test'
import assert from 'node:assert/strict'
import {formatFact} from '../src/facts.ts'

test('培训退费金额、仲裁机构和开放案情字段使用中文展示', () => {
  assert.equal(formatFact('{"tuition_fee":16800,"arbitration_institution":"北京仲裁委员会","合同载体":"补充协议"}'),
    '培训费（元） 16800，约定仲裁机构 北京仲裁委员会，合同载体 补充协议')
  assert.equal(formatFact('{"has_written_contract":false}'), '书面合同 否')
  assert.equal(formatFact('{"unknown":1}'), '{"unknown":1}')
})

test('退费门槛与实际进度、返校时限分别展示', () => {
  assert.equal(formatFact('{"refund_days":66,"refund_day_unit":"工作日","elapsed_workdays":70,"return_limit_days":60}'),
    '退费门槛天数 66，退费计时单位 工作日，已过工作日 70，逾期返校失权门槛（天） 60')
})
