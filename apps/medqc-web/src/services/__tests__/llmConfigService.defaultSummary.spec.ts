import { beforeEach, describe, expect, it, vi } from 'vitest'

const { mockGet } = vi.hoisted(() => ({
  mockGet: vi.fn(),
}))

vi.mock('@/services/apiService', () => ({
  apiClient: {
    get: mockGet,
  },
}))

import { llmConfigService } from '@/services/llmConfigService'

describe('llmConfigService.getDefaultSummary', () => {
  beforeEach(() => {
    mockGet.mockReset()
    mockGet.mockResolvedValue({
      data: {
        data: {
          execution_concurrency: { max_parallel_records: 8 },
        },
      },
    })
  })

  it('skipErrorToast=true 时透传给 apiClient.get，避免后台并发默认值读取触发全局权限弹窗', async () => {
    const summary = await llmConfigService.getDefaultSummary({ skipErrorToast: true })
    expect(summary.execution_concurrency?.max_parallel_records).toBe(8)
    expect(mockGet).toHaveBeenCalledWith('/api/v1/llm/configs/default/summary', {
      skipErrorToast: true,
    })
  })

  it('未传选项时保持原有无 config 调用签名', async () => {
    await llmConfigService.getDefaultSummary()
    expect(mockGet).toHaveBeenCalledWith('/api/v1/llm/configs/default/summary')
  })
})
