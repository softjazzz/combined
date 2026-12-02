import dayjs, { type Dayjs } from 'dayjs'
import type { DeptInfo } from '../types'
import type {
  HospitalStatusScope,
  WorkstationDateField,
  WorkstationDateRange,
  WorkstationSortBy,
  WorkstationSortOrder,
} from '../composables/usePatientRecords'

export const ALL_DEPARTMENTS = '全部科室'
export const ALL_DOCTORS = '全部主管医师'

export type WorkstationSortValue =
  | 'default'
  | 'discharge:desc'
  | 'discharge:asc'
  | 'admission:desc'
  | 'admission:asc'

export const WORKSTATION_SORT_OPTIONS: ReadonlyArray<{
  value: WorkstationSortValue
  label: string
}> = [
  { value: 'default', label: '默认排序（最近更新）' },
  { value: 'discharge:desc', label: '出院日期：最新优先' },
  { value: 'discharge:asc', label: '出院日期：最早优先' },
  { value: 'admission:desc', label: '入院日期：最新优先' },
  { value: 'admission:asc', label: '入院日期：最早优先' },
]

export const WORKSTATION_DATE_FIELD_OPTIONS: ReadonlyArray<{
  value: Extract<WorkstationDateField, 'visit' | 'discharge' | 'admission'>
  label: string
}> = [
  { value: 'visit', label: '入出院日期' },
  { value: 'discharge', label: '出院日期' },
  { value: 'admission', label: '入院日期' },
]

export function encodeWorkstationSortValue(
  sortBy?: WorkstationSortBy | null,
  sortOrder?: WorkstationSortOrder | null,
): WorkstationSortValue {
  if (sortBy === 'discharge') {
    return sortOrder === 'asc' ? 'discharge:asc' : 'discharge:desc'
  }
  if (sortBy === 'admission') {
    return sortOrder === 'asc' ? 'admission:asc' : 'admission:desc'
  }
  return 'default'
}

export function decodeWorkstationSortValue(value: unknown): {
  sortBy: WorkstationSortBy
  sortOrder: WorkstationSortOrder
} {
  const normalized = String(value || 'default').trim().toLowerCase()
  if (normalized === 'discharge:desc') return { sortBy: 'discharge', sortOrder: 'desc' }
  if (normalized === 'discharge:asc') return { sortBy: 'discharge', sortOrder: 'asc' }
  if (normalized === 'admission:desc') return { sortBy: 'admission', sortOrder: 'desc' }
  if (normalized === 'admission:asc') return { sortBy: 'admission', sortOrder: 'asc' }
  return { sortBy: 'default', sortOrder: 'desc' }
}

export function formatWorkstationSortLabel(
  sortBy: WorkstationSortBy,
  sortOrder: WorkstationSortOrder,
): string {
  const encoded = encodeWorkstationSortValue(sortBy, sortOrder)
  return WORKSTATION_SORT_OPTIONS.find((item) => item.value === encoded)?.label || '默认排序（最近更新）'
}

export function buildWorkstationDatePresets(
  now: Dayjs = dayjs(),
): Array<{ label: string; value: [Dayjs, Dayjs] }> {
  const today = now.startOf('day')
  const lastMonth = today.subtract(1, 'month')
  return [
    { label: '今天', value: [today, today] },
    { label: '近 7 天', value: [today.subtract(6, 'day'), today] },
    { label: '近 30 天', value: [today.subtract(29, 'day'), today] },
    { label: '本月', value: [today.startOf('month'), today] },
    { label: '上月', value: [lastMonth.startOf('month'), lastMonth.endOf('month').startOf('day')] },
  ]
}

export type ActiveFilterChipKey = 'dept' | 'doctor' | 'keyword' | 'hosp' | 'date' | 'sort'

export interface ActiveFilterChip {
  key: ActiveFilterChipKey
  label: string
  removable: boolean
}

const HOSP_STATUS_LABELS: Record<HospitalStatusScope, string> = {
  all: '全部病历',
  inpatient: '在院',
  discharged: '已出院',
  unknown: '状态未知',
}

export function buildActiveFilterChips(options: {
  activeDept: string
  activeDoctor: string
  keyword: string
  hospFilter: string
  dateField: WorkstationDateField
  dateRange: WorkstationDateRange
  sortBy: WorkstationSortBy
  sortOrder: WorkstationSortOrder
  readonlyDepartmentMode?: boolean
}): ActiveFilterChip[] {
  const chips: ActiveFilterChip[] = []
  const dept = String(options.activeDept || '').trim()
  if (dept && dept !== ALL_DEPARTMENTS) {
    chips.push({
      key: 'dept',
      label: `科室：${dept}`,
      removable: !options.readonlyDepartmentMode,
    })
  }
  const doctor = String(options.activeDoctor || '').trim()
  if (doctor && doctor !== ALL_DOCTORS) {
    chips.push({
      key: 'doctor',
      label: `主管医师：${doctor}`,
      removable: true,
    })
  }
  const keyword = String(options.keyword || '').trim()
  if (keyword) {
    chips.push({
      key: 'keyword',
      label: `关键词：${keyword}`,
      removable: true,
    })
  }
  const hosp = options.hospFilter as HospitalStatusScope
  if (hosp && hosp !== 'all' && hosp in HOSP_STATUS_LABELS) {
    chips.push({
      key: 'hosp',
      label: `住院状态：${HOSP_STATUS_LABELS[hosp]}`,
      removable: true,
    })
  }
  if (options.dateRange && (options.dateRange[0] || options.dateRange[1])) {
    const start = options.dateRange[0] || '不限'
    const end = options.dateRange[1] || '不限'
    chips.push({
      key: 'date',
      label: `${formatWorkstationDateFieldLabel(options.dateField)}：${start} ~ ${end}`,
      removable: true,
    })
  }
  if (options.sortBy && options.sortBy !== 'default') {
    chips.push({
      key: 'sort',
      label: `排序：${formatWorkstationSortLabel(options.sortBy, options.sortOrder)}`,
      removable: true,
    })
  }
  return chips
}

export function normalizeWorkstationDateRange(value: unknown): WorkstationDateRange {
  if (!Array.isArray(value)) return null
  const start = typeof value[0] === 'string' ? value[0] : ''
  const end = typeof value[1] === 'string' ? value[1] : ''
  return start || end ? [start, end] : null
}

export function buildDepartmentSelectOptions(departments: DeptInfo[]): DeptInfo[] {
  const seen = new Set<string>()
  const options: DeptInfo[] = []

  for (const dept of departments) {
    const name = (dept.name || '').trim()
    if (!name || seen.has(name)) continue
    seen.add(name)
    options.push({ ...dept, name })
  }

  if (!seen.has(ALL_DEPARTMENTS)) {
    options.unshift({
      name: ALL_DEPARTMENTS,
      total: departments.reduce((sum, dept) => sum + Number(dept.total || 0), 0),
      warningCount: departments.reduce((sum, dept) => sum + Number(dept.warningCount || 0), 0),
    })
  }

  return options.sort((a, b) => {
    if (a.name === ALL_DEPARTMENTS) return -1
    if (b.name === ALL_DEPARTMENTS) return 1
    return Number(b.total || 0) - Number(a.total || 0)
  })
}

export function buildQuickDepartments(
  departments: DeptInfo[],
  activeDept: string,
  maxCount = 7,
): DeptInfo[] {
  const options = buildDepartmentSelectOptions(departments)
  const byName = new Map(options.map((dept) => [dept.name, dept]))
  const result: DeptInfo[] = []

  const pushDept = (dept: DeptInfo | undefined) => {
    if (!dept || result.some((item) => item.name === dept.name)) return
    result.push(dept)
  }

  pushDept(byName.get(ALL_DEPARTMENTS))
  if (activeDept && activeDept !== ALL_DEPARTMENTS) {
    pushDept(byName.get(activeDept))
  }

  for (const dept of options) {
    if (dept.name === ALL_DEPARTMENTS) continue
    pushDept(dept)
    if (result.length >= maxCount) break
  }

  return result.slice(0, maxCount)
}

export function formatWorkstationDateFieldLabel(dateField: WorkstationDateField): string {
  const labelMap: Record<WorkstationDateField, string> = {
    visit: '入出院日期',
    admission: '入院日期',
    discharge: '出院日期',
    updated: '更新时间',
  }
  return labelMap[dateField] || labelMap.visit
}

export function buildWorkstationFilterSummary(options: {
  activeDept: string
  dateField: WorkstationDateField
  dateRange: WorkstationDateRange
  total: number
  stageTitle: string
  isStageQueueMode: boolean
}): string {
  const totalText = `共 ${Number(options.total || 0)} 份`
  if (options.isStageQueueMode) {
    return `当前筛选：${options.activeDept} / ${options.stageTitle} / ${totalText}`
  }

  const dateText = options.dateRange
    ? `${formatWorkstationDateFieldLabel(options.dateField)} ${options.dateRange[0] || '不限'} 至 ${options.dateRange[1] || '不限'}`
    : '全部日期'
  return `当前筛选：${options.activeDept} / ${dateText} / ${totalText}`
}

export function filterDepartmentOption(
  input: string,
  option?: { value?: unknown; label?: unknown },
) {
  const keyword = input.trim().toLowerCase()
  if (!keyword) return true
  const value = String(option?.value ?? option?.label ?? '').toLowerCase()
  return value.includes(keyword)
}
