import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/services/apiService', () => ({
  ApiService: {
    requestRaw: vi.fn(),
  },
}))

vi.mock('@/utils/api-envelope', () => ({
  extractApiErrorMessageFromError: vi.fn((_err: unknown, fallback: string) => fallback),
  normalizeApiSuccess: vi.fn((raw: any) => ({
    success: Boolean(raw?.success ?? true),
    data: raw?.data,
    message: raw?.message ?? '',
  })),
}))

import { ApiService } from '@/services/apiService'
import {
  clearLuxian0609RemediationCopyCache,
  requestLuxian0609RemediationCopy,
  updateLuxian0609RemediationCopySettings,
} from '@/services/luxian-remediation-copy-service'

describe('luxian-remediation-copy-service cache & dedup', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    clearLuxian0609RemediationCopyCache()
  })

  it('caches enabled responses, deduplicates concurrent calls, and invalidates when switch toggles', async () => {
    let resolveFirst!: (val: unknown) => void
    const pending = new Promise((resolve) => {
      resolveFirst = resolve
    })

    vi.mocked(ApiService.requestRaw).mockReturnValueOnce(pending as never)

    const req = {
      rule_id: 'LX0609-08-01-02',
      job_id: 'job-1',
      record_ref: 'rec_1',
      result_view: 'job' as const,
    }

    const p1 = requestLuxian0609RemediationCopy(req)
    const p2 = requestLuxian0609RemediationCopy(req)
    expect(ApiService.requestRaw).toHaveBeenCalledTimes(1)

    resolveFirst({
      data: {
        success: true,
        data: {
          schema_version: 'lx0609-remediation-copy-v1',
          enabled: true,
          available: true,
          rule_id: 'LX0609-08-01-02',
          rule_group: 'A',
          status: 'non_compliant',
          mode: 'copy_supplement',
          can_copy: true,
          evidence_links: [],
          verified_facts: [],
          candidates: [],
          comparison_rows: [],
          confirm_fields: [],
          warnings: [],
        },
      },
    })

    const [r1, r2] = await Promise.all([p1, p2])
    expect(r1.success).toBe(true)
    expect(r2.data?.can_copy).toBe(true)

    // Subsequent call hits in-memory cache with 0 extra HTTP requests
    const r3 = await requestLuxian0609RemediationCopy(req)
    expect(r3.data?.can_copy).toBe(true)
    expect(ApiService.requestRaw).toHaveBeenCalledTimes(1)

    // Toggling switch invalidates cache immediately
    vi.mocked(ApiService.requestRaw).mockResolvedValueOnce({
      data: {
        success: true,
        data: { enabled: false, source: 'file', revision: 1, updated_at: null, updated_by: null, can_manage: true },
      },
    } as never)
    await updateLuxian0609RemediationCopySettings({ enabled: false, expected_revision: 0 })

    vi.mocked(ApiService.requestRaw).mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          schema_version: 'lx0609-remediation-copy-v1',
          enabled: false,
          available: false,
          reason: 'feature_disabled',
          rule_id: 'LX0609-08-01-02',
          rule_group: '',
          status: '',
          mode: 'none',
          can_copy: false,
          evidence_links: [],
          verified_facts: [],
          candidates: [],
          comparison_rows: [],
          confirm_fields: [],
          warnings: [],
        },
      },
    } as never)

    const r4 = await requestLuxian0609RemediationCopy(req)
    expect(r4.data?.enabled).toBe(false)
    expect(ApiService.requestRaw).toHaveBeenCalledTimes(3)
  })
})
