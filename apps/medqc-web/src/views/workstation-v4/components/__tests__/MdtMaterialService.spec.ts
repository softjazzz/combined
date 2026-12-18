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

it('仅停用时接受无取材字段的准备结果', async () => {
  const { apiClient } = await import('@/services/apiService')
  const { prepareMdt } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  try {
    const data = { history_only: true, generation_enabled: false, review_enabled: true }
    apiClient.defaults.adapter = async (config) => ({
      config,
      headers: {},
      status: 200,
      statusText: 'OK',
      data: { success: true, data },
    })
    await expect(prepareMdt(patient)).resolves.toEqual(data)
    data.history_only = false
    await expect(prepareMdt(patient)).rejects.toThrow('未取得有效的取材范围')
  } finally {
    apiClient.defaults.adapter = original
  }
})

it('历史列表首次仅传病例三键，翻页时保留来源并增加版本游标', async () => {
  const { apiClient } = await import('@/services/apiService')
  const { listMdtVersions } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  const calls: unknown[] = []
  try {
    apiClient.defaults.adapter = async (config) => {
      calls.push([config.headers.get('X-Clinical-Source'), config.params])
      return {
        config,
        headers: {},
        status: 200,
        statusText: 'OK',
        data: {
          success: true,
          data: { history_only: true, materials: [], next_before_version: 4 },
        },
      }
    }
    const input = { ...patient, extra: 'SYN-PRIVATE' }
    const first = await listMdtVersions(input)
    await listMdtVersions(input, first.next_before_version ?? undefined)
    expect(calls).toEqual([
      ['independent_cdm', patient],
      ['independent_cdm', { ...patient, before_version: 4 }],
    ])
  } finally {
    apiClient.defaults.adapter = original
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

const docxMime = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
const patient = { institute_id: 'SYN-I', patient_id: 'SYN-P', visit_id: 'SYN-V' }
// Node 的 TextEncoder 可能返回另一环境的缓冲区，模拟浏览器 XHR 使用页面自身的 ArrayBuffer。
const encode = (text: string) => new Uint8Array(new TextEncoder().encode(text)).buffer

it('三格式导出复用来源头，仅传三键、审核修订号和选项，纯文本保留原有换行', async () => {
  const { apiClient } = await import('@/services/apiService')
  const { exportMdt } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  const text = 'MDT 讨论材料\n仅限本次会诊讨论\n'
  const calls: unknown[] = []
  try {
    apiClient.defaults.adapter = async (config) => {
      const { format } = config.params
      calls.push([
        config.method,
        config.url,
        config.headers.get('X-Clinical-Source'),
        config.params,
      ])
      const mime =
        format === 'docx'
          ? docxMime
          : format === 'pdf'
            ? 'application/pdf'
            : 'text/plain; charset=utf-8'
      const data = encode(
        format === 'docx' ? 'PK\x03\x04test' : format === 'pdf' ? '%PDF-1.4' : text,
      )
      return { config, status: 200, statusText: 'OK', headers: { 'content-type': mime }, data }
    }
    const input = { ...patient, scene: 'internal', extra: 'SYN-PRIVATE' }
    await expect(exportMdt({ ...input, visit_id: '' }, 'M-1', 5, 'text')).rejects.toMatchObject({
      status: 422,
    })
    await expect(exportMdt(input, 'M-1', 1.5, 'text')).rejects.toMatchObject({ status: 422 })
    expect(await exportMdt(input, 'M-1', 5, 'docx')).toMatchObject({ type: docxMime, size: 8 })
    expect(await exportMdt(input, 'M-1', 5, 'pdf', true)).toMatchObject({
      type: 'application/pdf',
      size: 8,
    })
    expect(await exportMdt(input, 'M-1', 5, 'text')).toBe(text)
    const base = ['get', '/api/v1/mdt-materials/M-1/export', 'independent_cdm']
    expect(calls).toEqual([
      [...base, { ...patient, revision: 5, format: 'docx', with_ai_appendix: false }],
      [...base, { ...patient, revision: 5, format: 'pdf', with_ai_appendix: true }],
      [...base, { ...patient, revision: 5, format: 'text', with_ai_appendix: false }],
    ])
  } finally {
    apiClient.defaults.adapter = original
  }
})

it('导出拦截空内容、错误类型、伪装文件和无效 UTF-8，冲突与越权不透出响应正文', async () => {
  const { apiClient } = await import('@/services/apiService')
  const { exportMdt, MdtPrepareError } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  const sensitive = '{"error":"SYN-PRIVATE"}'
  const log = vi.spyOn(console, 'log').mockImplementation(() => undefined)
  const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)
  try {
    const invalid = [
      ['pdf', 'application/pdf', encode('')],
      ['pdf', 'text/html', encode('%PDF-1.4')],
      ['pdf', 'application/pdf', encode(sensitive)],
      ['docx', docxMime, encode('<html>登录</html>')],
      ['text', 'application/json', encode(sensitive)],
      ['text', 'text/plain', encode(sensitive)],
      ['text', 'text/plain', encode('{"error":"仅限本次会诊讨论"}')],
      ['text', 'text/plain', encode(' \n')],
      [
        'text',
        'text/plain',
        new Uint8Array([0xff, ...new TextEncoder().encode('仅限本次会诊讨论')]).buffer,
      ],
      ['text', 'text/plain; charset=gbk', encode('仅限本次会诊讨论')],
    ] as const
    for (const [format, mime, data] of invalid) {
      apiClient.defaults.adapter = async (config) => ({
        config,
        status: 200,
        statusText: 'OK',
        headers: { 'content-type': mime },
        data,
      })
      await expect(exportMdt(patient, 'M-1', 5, format)).rejects.toBeInstanceOf(MdtPrepareError)
    }
    for (const status of [403, 409, 500]) {
      apiClient.defaults.adapter = async (config) => {
        throw new AxiosError(sensitive, 'ERR_BAD_REQUEST', config, undefined, {
          config,
          headers: {},
          status,
          statusText: 'synthetic',
          data: encode(sensitive),
        })
      }
      await expect(exportMdt(patient, 'M-1', 5, 'pdf')).rejects.toMatchObject({
        status,
        message: expect.not.stringContaining('SYN-PRIVATE'),
      })
    }
    expect(log).not.toHaveBeenCalled()
    expect(error).not.toHaveBeenCalled()
  } finally {
    apiClient.defaults.adapter = original
    vi.restoreAllMocks()
  }
})

it('按节确认接口携带临床来源、三键与服务端待审句块列表', async () => {
  const { apiClient } = await import('@/services/apiService')
  const { confirmMdtSection } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  try {
    const calls: unknown[] = []
    apiClient.defaults.adapter = async (config) => {
      calls.push([
        config.method?.toUpperCase(),
        config.url,
        config.headers.get('X-Clinical-Source'),
        config.params,
        JSON.parse(config.data),
      ])
      return {
        config,
        headers: {},
        status: 200,
        statusText: 'OK',
        data: { success: true, data: { material_id: 'M-1', revision: 4, review_enabled: true } },
      }
    }
    const result = await confirmMdtSection(patient, 'M-1', 3, '1', ['b-s1'])
    expect(result.revision).toBe(4)
    expect(calls).toEqual([
      [
        'POST',
        '/api/v1/mdt-materials/M-1/sections/confirm',
        'independent_cdm',
        patient,
        { revision: 3, section: '1', block_ids: ['b-s1'] },
      ],
    ])
  } finally {
    apiClient.defaults.adapter = original
  }
})

it('getMdtEvidence 在超过 64 条或 1024 字符上限时自动分批请求并按原序合并', async () => {
  const { apiClient } = await import('@/services/apiService')
  const { getMdtEvidence } = await import('@/services/mdt-material-service')
  const original = apiClient.defaults.adapter
  const batches: string[][] = []
  try {
    apiClient.defaults.adapter = async (config) => {
      const factIdsParam = String((config.params as Record<string, unknown>)?.fact_ids ?? '')
      const ids = factIdsParam ? factIdsParam.split(',') : []
      // 严格校验每一次出站请求都满足后端 /evidence 路由上限（<=64 条 且 <=1024 字符）
      expect(ids.length).toBeGreaterThan(0)
      expect(ids.length).toBeLessThanOrEqual(64)
      expect(factIdsParam.length).toBeLessThanOrEqual(1024)
      batches.push(ids)
      return {
        config,
        headers: {},
        status: 200,
        statusText: 'OK',
        data: {
          success: true,
          data: {
            items: ids.map((fid) => ({
              fact_id: fid,
              available: true,
              source: '检验报告',
              time: '2026-07-16T08:00:00+08:00',
              quote: `quote-${fid}`,
              before: '',
              after: '',
            })),
          },
        },
      }
    }

    // 1. 恰好 64 条：单次请求
    const ids64 = Array.from({ length: 64 }, (_, i) => `L${String(i + 1).padStart(2, '0')}`)
    const res64 = await getMdtEvidence(patient, 'M-64', ids64)
    expect(batches).toHaveLength(1)
    expect(res64.items.map((x) => x.fact_id)).toEqual(ids64)

    // 2. 65 条（含重复）：自动拆为 64 + 1 并按原序合并
    batches.length = 0
    const ids65 = Array.from({ length: 65 }, (_, i) => `L${String(i + 1).padStart(2, '0')}`)
    const res65 = await getMdtEvidence(patient, 'M-65', [...ids65, 'L01'])
    expect(batches.map((b) => b.length)).toEqual([64, 1])
    expect(res65.items.map((x) => x.fact_id)).toEqual(ids65)

    // 3. 长编号触发 1024 字符上限：同样自动拆批不越界
    batches.length = 0
    const longIds = Array.from({ length: 50 }, (_, i) => `LONG_REF_ID_TOKEN_${String(i + 1).padStart(6, '0')}`)
    const resLong = await getMdtEvidence(patient, 'M-LONG', longIds)
    expect(batches.length).toBeGreaterThan(1)
    expect(resLong.items.map((x) => x.fact_id)).toEqual(longIds)

    // 4. 空数组不发请求
    batches.length = 0
    const resEmpty = await getMdtEvidence(patient, 'M-EMPTY', [])
    expect(batches).toHaveLength(0)
    expect(resEmpty.items).toEqual([])
    expect(resEmpty.incomplete).toBe(false)

    // 5. 分批返回 HTTP 200 但某批漏返回部分证据时，显式标记 incomplete 与缺失数量，绝不静默截断
    batches.length = 0
    apiClient.defaults.adapter = async (config) => {
      const factIdsParam = String((config.params as Record<string, unknown>)?.fact_ids ?? '')
      const ids = factIdsParam ? factIdsParam.split(',') : []
      batches.push(ids)
      // 第二批返回 HTTP 200 但丢弃最后 1 条证据
      const returned = batches.length === 2 ? ids.slice(0, -1) : ids
      return {
        config,
        headers: {},
        status: 200,
        statusText: 'OK',
        data: {
          success: true,
          data: {
            items: returned.map((fid) => ({
              fact_id: fid,
              available: true,
              source: '检验报告',
              time: '2026-07-16T08:00:00+08:00',
              quote: `quote-${fid}`,
              before: '',
              after: '',
            })),
          },
        },
      }
    }
    const ids66 = Array.from({ length: 66 }, (_, i) => `L${String(i + 1).padStart(2, '0')}`)
    const resPartial = await getMdtEvidence(patient, 'M-PARTIAL', ids66)
    expect(resPartial.items).toHaveLength(65)
    expect(resPartial.incomplete).toBe(true)
    expect(resPartial.requestedCount).toBe(66)
    expect(resPartial.missingCount).toBe(1)
    expect(resPartial.missingIds).toEqual(['L66'])
  } finally {
    apiClient.defaults.adapter = original
  }
})
