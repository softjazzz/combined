import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import HospitalLoading from '@/components/qc/HospitalLoading.vue'

describe('HospitalLoading', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('默认 5 秒内仅展示品牌 Logo 与一行小字，超过 5 秒淡入渐进安抚提示', async () => {
    const wrapper = mount(HospitalLoading, {
      props: { label: '正在读取病历质量报表', delayed: true },
    })

    expect(wrapper.classes()).toContain('is-delayed')
    expect(wrapper.text()).toBe('正在读取病历质量报表')
    expect(wrapper.find('[data-testid="hospital-loading-slow-hint"]').exists()).toBe(false)

    vi.advanceTimersByTime(4999)
    await wrapper.vm.$nextTick()
    expect(wrapper.find('[data-testid="hospital-loading-slow-hint"]').exists()).toBe(false)

    vi.advanceTimersByTime(1)
    await wrapper.vm.$nextTick()
    expect(wrapper.get('[data-testid="hospital-loading-slow-hint"]').text()).toBe(
      '数据量较大，正在汇总计算，请稍候…',
    )

    wrapper.unmount()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('支持自定义慢查询提示或显式关闭提示，卸载时清理计时器', async () => {
    const wrapper = mount(HospitalLoading, {
      props: { label: '正在读取质控结果', slowHint: '' },
    })

    vi.advanceTimersByTime(10000)
    await wrapper.vm.$nextTick()
    expect(wrapper.find('[data-testid="hospital-loading-slow-hint"]').exists()).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
    wrapper.unmount()
  })
})
