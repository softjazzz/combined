import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import Summary from '@/views/workstation-v4/semantic-rules/components/BatchTaskFailureSummary.vue'

describe('失败任务的已保存结果和原因', () => {
  it.each([
    ['model_request', false, '模型请求被拒绝', '不会自动重试'],
    ['model_timeout', true, '模型请求超时', '具备自动重试条件'],
    ['execution_contract', false, '任务冻结合同不满足', '不会自动重试'],
    ['execution_timeout', true, '规则执行超时', '具备自动重试条件'],
    ['SECRET-CATEGORY', undefined, '执行未完成', '自动重试属性未确认'],
  ])('安全展示错误类别 %s 和自动重试属性', (category, retryable, label, retryLabel) => {
    const wrapper = mount(Summary, { props: { job: {
      id: 'failed', status: 'failed', rule_code: 'LX0609', rule_name: '合成', scope: 'all',
      failed_records: [{ error_category: category, retryable, error: 'SECRET-RAW-ERROR' }],
    } } })
    expect(wrapper.text()).toContain(label)
    expect(wrapper.text()).toContain(retryLabel)
    expect(wrapper.text()).not.toContain('SECRET')
  })
  it('旧任务缺少权威计数时不以 items.length 推算已保存总数，仍保留失败明细', () => {
    const wrapper = mount(Summary, {
      props: {
        job: {
          id: 'failed',
          status: 'failed',
          rule_code: 'LX0609',
          rule_name: '合成',
          scope: 'all',
          total_records: 1,
          items: [{ rule_id: 'R1', status: 'compliant', is_compliant: true }],
          failed_records: [
            {
              rule_id: 'R2',
              reason_code: 'model_transport_error',
              error_phase: 'evaluate_document',
            },
          ],
        },
      },
    })
    expect(wrapper.text()).toContain('任务执行失败')
    expect(wrapper.text()).not.toContain('已保存 1 条结果')
    expect(wrapper.text()).toContain('model_transport_error')
    expect(wrapper.text()).toContain('R2')
    expect(wrapper.text()).toContain('evaluate_document')
    expect(wrapper.text()).not.toContain('合规 1')
  })
  it('94 份部分完成任务按权威计数分开展示病历、启用规则与确定问题，不误把 25 当总结果', () => {
    const wrapper = mount(Summary, {
      props: {
        job: {
          id: 'partial-94',
          status: 'failed',
          rule_code: 'LX0609',
          rule_name: '合成',
          scope: 'all',
          total_records: 94,
          items: Array.from({ length: 25 }, (_, i) => ({
            rule_id: `LX0609-01-01-0${(i % 2) + 1}`,
            status: 'non_compliant',
            is_compliant: false,
          })),
          failed_records: Array.from({ length: 22 }, (_, i) => ({
            rule_id: i < 16 ? 'LX0609-08-02-02' : 'LX0609-08-02-01',
            reason_code: 'model_invalid_output',
            error_category: 'model_output',
            error_phase: 'evaluate_document',
            retryable: false,
          })),
          summary: {
            total_records: 94,
            success_count: 74,
            failed_count: 20,
            issue_records: 21,
            compliant_records: 0,
            total_tokens: 0,
            total_processing_time: 0,
            execution_status: 'partial_failed',
            complete_record_count: 74,
            partial_record_count: 20,
            customer_rule_count: 83,
            execution_rule_count: 52,
            executable_result_count: 4866,
            completed_rule_count: 7780,
            failed_rule_count: 22,
            confirmed_issue_count: 25,
            progress: { processed_records: 94, total_records: 94 },
          },
        },
      },
    })
    expect(wrapper.text()).toContain('质控部分完成')
    expect(wrapper.text()).toContain('已处理 94/94 份')
    expect(wrapper.text()).toContain('74 份结果齐全')
    expect(wrapper.text()).toContain('20 份部分完成')
    expect(wrapper.text()).toContain('正式启用 52 条规则')
    expect(wrapper.text()).toContain('应返回 4,888 个规则项')
    expect(wrapper.text()).toContain('正式启用规则已返回 4,866 项')
    expect(wrapper.text()).toContain('22 项未完成')
    expect(wrapper.text()).toContain('确定问题 25 条')
    expect(wrapper.text()).not.toContain('已保存 25 条结果')
    expect(wrapper.text()).not.toContain('任务未完成，已保存的结果保留')
    expect(wrapper.text()).not.toContain('7,780')
  })
  it('仅有暂停占位且 executable_result_count=0 时仍显示任务执行失败与 0 项有效结果', () => {
    const wrapper = mount(Summary, {
      props: {
        job: {
          id: 'paused-only',
          status: 'failed',
          rule_code: 'LX0609',
          rule_name: '合成',
          scope: 'all',
          total_records: 1,
          summary: {
            total_records: 1,
            success_count: 0,
            failed_count: 1,
            issue_records: 0,
            compliant_records: 0,
            total_tokens: 0,
            total_processing_time: 0,
            execution_status: 'partial_failed',
            complete_record_count: 0,
            partial_record_count: 1,
            execution_rule_count: 52,
            executable_result_count: 0,
            completed_rule_count: 31,
            failed_rule_count: 52,
          },
        },
      },
    })
    expect(wrapper.text()).toContain('任务执行失败')
    expect(wrapper.text()).toContain('正式启用规则已返回 0 项，尚无有效结果')
    expect(wrapper.text()).toContain('52 项未完成')
    expect(wrapper.text()).not.toContain('质控部分完成')
    expect(wrapper.text()).not.toContain('31')
  })
  it('没有规则结果时展示取材错误，不伪装模型错误', () => {
    const wrapper = mount(Summary, {
      props: {
        job: {
          id: 'material',
          status: 'failed',
          rule_code: 'LX0609',
          rule_name: '合成',
          scope: 'all',
          total_records: 1,
          summary: {
            total_records: 1,
            success_count: 0,
            failed_count: 1,
            issue_records: 0,
            compliant_records: 0,
            total_tokens: 0,
            total_processing_time: 0,
            material_failure: {
              code: 'uncaptured_material_columns',
              stage: 'material_capture',
              message: '材料列信息缺失',
            },
          },
        },
      },
    })
    expect(wrapper.text()).toContain('uncaptured_material_columns')
    expect(wrapper.text()).toContain('材料列信息缺失')
    expect(wrapper.text()).toContain('任务执行失败')
  })
  it('不展示原始异常文本或推断未知根因', () => {
    const wrapper = mount(Summary, { props: { job: { id: 'unknown', status: 'failed',
      rule_code: 'LX0609', rule_name: '合成', scope: 'all', error_message: 'SECRET-RAW-ERROR' } } })
    expect(wrapper.text()).not.toContain('SECRET')
    expect(wrapper.text()).toContain('后台未提供具体错误原因')
  })
  it('旧摘要缺 failed_rule_count 时按失败阶段分别计数，不把取材失败算成规则失败', () => {
    const ruleFailures = Array.from({ length: 10 }, (_, i) => ({
      record_ref: `rec_r_${i + 1}`,
      rule_id: `LX0609-08-02-0${(i % 2) + 1}`,
      reason_code: 'model_timeout',
      error_category: 'model_timeout',
      error_phase: 'evaluate_document',
    }))
    const materialFailures = Array.from({ length: 6 }, (_, i) => ({
      record_ref: `rec_m_${i + 1}`,
      reason_code: 'material_capture_failed',
      error_category: 'material',
      error_phase: 'material_capture',
    }))
    const wrapper = mount(Summary, {
      props: {
        job: {
          id: 'legacy-mixed-stages',
          status: 'failed',
          rule_code: 'LX0609',
          rule_name: '合成',
          scope: 'all',
          total_records: 20,
          failed_records: [...ruleFailures, ...materialFailures],
          summary: {
            total_records: 20,
            success_count: 10,
            failed_count: 10,
            issue_records: 0,
            compliant_records: 0,
            total_tokens: 0,
            total_processing_time: 0,
            execution_status: 'partial_failed',
            executable_result_count: 500,
          },
        },
      },
    })
    expect(wrapper.text()).toContain('6 份病历资料准备失败')
    expect(wrapper.text()).toContain('10 项未完成')
    expect(wrapper.text()).not.toContain('16 项未完成')
  })
  it('旧摘要缺 failed_rule_count 且失败明细不足以区分阶段时省略无法证实的规则失败数', () => {
    const wrapper = mount(Summary, {
      props: {
        job: {
          id: 'legacy-ambiguous',
          status: 'failed',
          rule_code: 'LX0609',
          rule_name: '合成',
          scope: 'all',
          total_records: 10,
          failed_records: [
            { record_id: 'V-1', reason_code: 'unknown_error' },
            { record_id: 'V-2', reason_code: 'unknown_error' },
          ],
          summary: {
            total_records: 10,
            success_count: 8,
            failed_count: 2,
            issue_records: 0,
            compliant_records: 0,
            total_tokens: 0,
            total_processing_time: 0,
            execution_status: 'partial_failed',
            executable_result_count: 400,
          },
        },
      },
    })
    expect(wrapper.text()).toContain('正式启用规则已返回 400 项')
    expect(wrapper.text()).not.toContain('2 项未完成')
  })
  it('成功的历史任务不显示失败提示', () => {
    const wrapper = mount(Summary, {
      props: {
        job: {
          id: 'old',
          status: 'completed',
          rule_code: 'LX0609',
          rule_name: '合成',
          scope: 'all',
          total_records: 1,
        },
      },
    })
    expect(wrapper.text()).toBe('')
  })
})
