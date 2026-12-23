import { describe, it, expect, beforeEach } from 'vitest'
import {
  clinicalSourceForRequest,
  formatClinicalSourceErrorMessage,
  resetClinicalSourceMode,
  setClinicalSourceMode,
  setPageClinicalSource,
} from '../clinical-source'

describe('固定东华来源，历史与材料专用入口保持中立', () => {
  beforeEach(() => {
    resetClinicalSourceMode()
    window.history.replaceState({}, '', '/workstation-v5/running-records?source_id=legacy_pg')
  })
  it('普通请求忽略URL里的旧来源选择', () => {
    expect(clinicalSourceForRequest('/api/medical-records/workstation')).toBe('independent_cdm')
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents')).toBe('independent_cdm')
    setPageClinicalSource('legacy_pg')
    expect(new URL(window.location.href).searchParams.get('source_id')).toBe('independent_cdm')
  })
  it('历史任务和带job_id的原文请求由后端保存身份决定', () => {
    expect(clinicalSourceForRequest('/api/v1/qc/sichuan/workspace/batch-jobs/old')).toBeUndefined()
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents?job_id=old')).toBeUndefined()
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents', 'GET', { job_id: 'old' })).toBeUndefined()
  })
  it('客户材料页不把材料伪标为东华', () => {
    window.history.replaceState({}, '', '/workstation-v5/customer-sample-validation?source_id=legacy_pg')
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents')).toBeUndefined()
    setPageClinicalSource('independent_cdm')
    expect(new URL(window.location.href).searchParams.get('source_id')).toBe('legacy_pg')
  })
  it('登录和普通业务配置不附加临床来源', () => {
    expect(clinicalSourceForRequest('/api/v1/auth/login')).toBeUndefined()
    expect(clinicalSourceForRequest('/api/v1/clinical-sources')).toBeUndefined()
  })

  it.each(['rule-sets', 'batch-jobs'])('业务集合GET %s不依赖CDM，POST仍选择固定来源', (collection) => {
    const url = `/api/v1/qc/sichuan/workspace/${collection}`
    expect(clinicalSourceForRequest(`${url}?page=1`, 'get')).toBeUndefined()
    expect(clinicalSourceForRequest(url, 'GET')).toBeUndefined()
    expect(clinicalSourceForRequest(url, 'post')).toBe('independent_cdm')
    expect(clinicalSourceForRequest(`${url}-extra`, 'get')).toBe('independent_cdm')
  })

  it('仅在显式 legacy_compat 模式下透传 legacy_pg，且不污染材料与历史接口', () => {
    setClinicalSourceMode('legacy_compat', 'legacy_pg')
    setPageClinicalSource('legacy_pg')
    expect(new URL(window.location.href).searchParams.get('source_id')).toBe('legacy_pg')
    expect(clinicalSourceForRequest('/api/medical-records/workstation')).toBe('legacy_pg')
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents')).toBe('legacy_pg')
    expect(clinicalSourceForRequest('/api/v1/qc/sichuan/workspace/batch-jobs/old')).toBeUndefined()
    window.history.replaceState({}, '', '/workstation-v5/customer-sample-validation?source_id=legacy_pg')
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents')).toBeUndefined()
  })

  it.each([
    '/api/v1/workstation/analytics/luxian-0609',
    '/api/v1/workstation/qc-result-analysis/luxian-0609',
    '/api/v1/frontpage-qc/records',
    '/api/v1/quality-reports/record-quality',
  ])('新增统计/首页质控/报表路径 %s 在 legacy_compat 透传页签源，fixed_donghua_cdm 保留安全回退', (url) => {
    // 默认 fixed_donghua_cdm 且页签未显式请求 independent_cdm：不强加 header
    window.history.replaceState({}, '', '/workstation-v5/stats')
    expect(clinicalSourceForRequest(url)).toBeUndefined()
    window.history.replaceState({}, '', '/workstation-v5/stats?source_id=legacy_pg')
    expect(clinicalSourceForRequest(url)).toBeUndefined()

    // URL 显式带 source_id=independent_cdm 时透传
    window.history.replaceState({}, '', '/workstation-v5/stats?source_id=independent_cdm')
    expect(clinicalSourceForRequest(url)).toBe('independent_cdm')

    // 显式 legacy_compat 模式下透传当前页签来源
    setClinicalSourceMode('legacy_compat', 'legacy_pg')
    window.history.replaceState({}, '', '/workstation-v5/stats?source_id=legacy_pg')
    expect(clinicalSourceForRequest(url)).toBe('legacy_pg')
    window.history.replaceState({}, '', '/workstation-v5/stats?source_id=independent_cdm')
    expect(clinicalSourceForRequest(url)).toBe('independent_cdm')
  })

  it('出院记录科室风格配置接口不附加独立 CDM 头，且临床源英文错误码转译为清晰中文', () => {
    expect(clinicalSourceForRequest('/api/v1/discharge-records/style-profiles', 'GET')).toBeUndefined()
    expect(clinicalSourceForRequest('/api/v1/discharge-records/style-profiles/default', 'PUT')).toBeUndefined()
    expect(clinicalSourceForRequest('/api/v1/discharge-records/style-profiles/extract', 'POST')).toBeUndefined()
    expect(clinicalSourceForRequest('/api/v1/discharge-records/style-profiles/呼吸内科', 'DELETE')).toBeUndefined()
    // 普通病例起草接口仍保持默认临床源策略
    expect(clinicalSourceForRequest('/api/v1/discharge-records/generate', 'POST')).toBe('independent_cdm')

    const localized = formatClinicalSourceErrorMessage('clinical_source_disabled')
    expect(localized).toContain('当前临床数据源未启用')
    expect(localized).not.toBe('clinical_source_disabled')
    expect(formatClinicalSourceErrorMessage('自定义中文错误')).toBe('自定义中文错误')
  })
})
