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
