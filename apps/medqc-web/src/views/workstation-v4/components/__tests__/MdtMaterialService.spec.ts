import { AxiosError } from 'axios'
import { expect, it, vi } from 'vitest'
import type { MdtInputs } from '@/services/mdt-material-service'

vi.mock('ant-design-vue', () => ({ message: { error: vi.fn() } }))

it('通过真实拦截器透传三键和临床源，开启调试时请求、响应、失败日志仍无原稿', async () => {
  const log = vi.spyOn(console, 'log').mockImplementation(() => undefined)
  const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)
  vi.stubEnv('VITE_API_DEBUG', 'true')
  const { apiClient } = await import('@/services/apiService')
  const { submitMdt, suggestMdt } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  const identity = { institute_id: 'SYN-I', patient_id: 'SYN-P', visit_id: 'SYN-V' }
  const question = 'SYN-PRIVATE-QUESTION'
  const input: MdtInputs = {
    ...identity,
    source_content_hash: 'HASH',
    source_token: 'TOKEN',
    mode: 'live',
    anchor: null,
    cutoff_time: '2026-08-04T12:00:00+08:00',
    discussion_points: [{ text: question, origin: 'doctor' }],
    length: 'brief',
    scene: 'external',
    departments: ['心内科'],
  }
  try {
    let calls = 0
    apiClient.defaults.adapter = async (config) => {
      ++calls
      expect(config.headers.get('X-Clinical-Source')).toBe('independent_cdm')
      expect(config.params).toEqual(identity)
      expect(JSON.parse(config.data)).toMatchObject(input)
      const base = { config, headers: {}, statusText: 'synthetic' }
      if (config.url?.endsWith('/suggestions')) {
        return {
          ...base,
          status: 200,
          data: {
            success: true,
            data: { additions: [{ text: question }], refinements: [], departments: [] },
          },
        }
      }
      throw new AxiosError(question, 'ERR_BAD_REQUEST', config, undefined, {
        ...base,
        status: 409,
        data: { error: 'mdt_source_outdated', message: question },
      })
    }
    expect((await suggestMdt(input)).additions[0].text).toBe(question)
    await expect(submitMdt({ ...input, confirmed: true })).rejects.toMatchObject({
      status: 409,
      outdated: true,
    })
    expect(calls).toBe(2)
    expect(JSON.stringify([log.mock.calls, error.mock.calls])).not.toMatch(
      /SYN-PRIVATE-QUESTION|SYN-P|SYN-V/,
    )
  } finally {
    apiClient.defaults.adapter = original
    vi.unstubAllEnvs()
    vi.restoreAllMocks()
  }
})

it('审核读写仅携带三键、来源和当前动作，版本冲突保留 409', async () => {
  const { apiClient } = await import('@/services/apiService')
  const {
    getMdtComparison,
    getMdtEvidence,
    patchMdtBlock,
    acknowledgeMdtAlert,
    reviewMdt,
    archiveMdt,
  } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  const patient = { institute_id: 'SYN-I', patient_id: 'SYN-P', visit_id: 'SYN-V' }
  const calls: unknown[] = []
  try {
    apiClient.defaults.adapter = async (config) => {
      const base = { config, headers: {}, statusText: 'synthetic' }
      calls.push([config.method, config.url, config.params, config.data && JSON.parse(config.data)])
      expect(config.headers.get('X-Clinical-Source')).toBe('independent_cdm')
      if (config.url?.endsWith('/archive'))
        throw new AxiosError('synthetic', 'ERR_BAD_REQUEST', config, undefined, {
          ...base,
          status: 409,
          data: { detail: 'mdt_revision_conflict' },
        })
      return { ...base, status: 200, data: { success: true, data: {} } }
    }
    await getMdtEvidence(patient, 'M-1', ['A1', 'F1'])
    await getMdtComparison(patient, 'M-1')
    await patchMdtBlock(patient, 'M-1', 1, 'b-1', {
      action: 'confirm',
      issue: 'citation_unverified',
    })
    await acknowledgeMdtAlert(patient, 'M-1', 2, 'A1')
    await reviewMdt(patient, 'M-1', 3)
    await expect(archiveMdt(patient, 'M-1', 4)).rejects.toMatchObject({
      status: 409,
      message: expect.stringContaining('版本冲突'),
    })
    const base = '/api/v1/mdt-materials/M-1/'
    expect(calls).toEqual([
      ['get', base + 'evidence', { ...patient, fact_ids: 'A1,F1' }, undefined],
      ['get', base + 'replay-comparison', patient, undefined],
      [
        'patch',
        base + 'blocks/b-1',
        patient,
        { revision: 1, action: 'confirm', issue: 'citation_unverified' },
      ],
      ['post', base + 'alerts/acknowledge', patient, { revision: 2, alert_id: 'A1' }],
      ['post', base + 'review', patient, { revision: 3 }],
      ['post', base + 'archive', patient, { revision: 4 }],
    ])
  } finally {
    apiClient.defaults.adapter = original
  }
})
