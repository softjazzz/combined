import { beforeEach, describe, expect, it, vi } from 'vitest'

const { requestRaw } = vi.hoisted(() => ({
  requestRaw: vi.fn(),
}))

vi.mock('@/services/apiService', () => ({
  ApiService: {
    requestRaw,
  },
}))

import { getRecordDetail } from '@/api/qcAdmin'

describe('getRecordDetail three-key query forwarding', () => {
  beforeEach(() => {
    requestRaw.mockReset()
  })

  it('forwards trimmed institute_id, patient_id and visit_id in query string', async () => {
    requestRaw.mockResolvedValueOnce({
      data: { success: true, data: { exists: true } },
    })

    const res = await getRecordDetail('V-own', {
      institute_id: ' H-A ',
      patient_id: 'P-own',
      visit_id: 'V-own',
    })

    expect(res.success).toBe(true)
    expect(requestRaw).toHaveBeenCalledTimes(1)
    expect(requestRaw).toHaveBeenCalledWith({
      method: 'GET',
      url: '/api/v1/records/V-own/qc-detail?institute_id=H-A&patient_id=P-own&visit_id=V-own',
    })
  })

  it('omits query string when coordinates are omitted or blank', async () => {
    requestRaw.mockResolvedValueOnce({
      data: { success: true, data: { exists: true } },
    })

    await getRecordDetail('V-own2')

    expect(requestRaw).toHaveBeenCalledWith({
      method: 'GET',
      url: '/api/v1/records/V-own2/qc-detail',
    })

    requestRaw.mockClear()
    requestRaw.mockResolvedValueOnce({
      data: { success: true, data: { exists: true } },
    })

    await getRecordDetail('V-own2', {
      institute_id: '   ',
      patient_id: '',
      visit_id: undefined,
    })

    expect(requestRaw).toHaveBeenCalledWith({
      method: 'GET',
      url: '/api/v1/records/V-own2/qc-detail',
    })
  })
})
