<template>
  <div
    class="wrtc-wrap"
    data-testid="wr-timeline-calendar"
  >
    <div
      v-if="loading"
      class="wrtc-state"
      role="status"
    >
      正在加载患者全病程时间轴骨架…
    </div>
    <div
      v-else-if="error"
      class="wrtc-state wrtc-state--warn"
      role="alert"
    >
      <span>{{ error }}</span>
      <button
        type="button"
        class="wr-btn wr-btn--sm"
        @click="loadSkeleton"
      >
        重试
      </button>
    </div>

    <!-- 模式 A：最近 7 天横向诊疗日历 -->
    <template v-else-if="mode === 'calendar'">
      <div
        v-if="!recentSevenDays.length"
        class="wrtc-state"
      >
        暂无按日归类的诊疗记录。
      </div>
      <template v-else>
        <div
          class="wrtc-cal-strip"
          role="listbox"
          aria-label="最近7天诊疗日历"
          data-testid="wr-7day-calendar"
        >
          <button
            v-for="day in recentSevenDays"
            :key="day.date"
            type="button"
            role="option"
            class="wrtc-cal-day"
            :class="{ 'is-selected': selectedDate === day.date, 'is-empty': !day.events.length }"
            :aria-selected="selectedDate === day.date"
            :data-testid="`wr-cal-day-${day.date}`"
            @click="selectedDate = day.date"
          >
            <span class="wrtc-cal-day__wd">{{ day.weekday }}</span>
            <strong class="wrtc-cal-day__num">{{ day.shortDate }}</strong>
            <span class="wrtc-cal-day__dots">
              <span
                v-if="day.hasCourse"
                class="wrtc-dot wrtc-dot--course"
                title="病程/查房"
              />
              <span
                v-if="day.hasExamLabConsult"
                class="wrtc-dot wrtc-dot--exam"
                title="检验/检查/会诊"
              />
              <span
                v-if="day.hasSurgeryOrKey"
                class="wrtc-dot wrtc-dot--key"
                title="手术/出入院"
              />
            </span>
            <span class="wrtc-cal-day__cnt">{{ day.events.length }}项</span>
          </button>
        </div>

        <div class="wrtc-cal-legend">
          <span><i class="wrtc-dot wrtc-dot--course" /> 病程/查房</span>
          <span><i class="wrtc-dot wrtc-dot--exam" /> 检验/检查/会诊</span>
          <span><i class="wrtc-dot wrtc-dot--key" /> 手术/出入院</span>
        </div>

        <div class="wrtc-events">
          <p
            v-if="!selectedDayEvents.length"
            class="wrtc-state"
          >
            {{ selectedDate }} 当日无已归档诊疗记录。
          </p>
          <button
            v-for="ev in selectedDayEvents"
            :key="ev.event_id"
            type="button"
            class="wrtc-event-card"
            @click="ev.document_id && $emit('open', ev.document_id)"
          >
            <div class="wrtc-event-card__head">
              <span class="wrtc-cat-tag">{{ ev.category_label }}</span>
              <span class="wrtc-event-card__time">{{ formatPanoramaTimestamp(ev.time) }}</span>
            </div>
            <strong class="wrtc-event-card__title">{{ ev.title }}</strong>
            <p
              v-if="ev.snippet"
              class="wrtc-event-card__snippet"
            >
              {{ ev.snippet }}
            </p>
          </button>
        </div>
      </template>
    </template>

    <!-- 模式 B：完整诊疗时间轴（支持按类别筛选） -->
    <template v-else>
      <div
        class="wrtc-filter-pills"
        role="group"
        aria-label="时间轴分类筛选"
        data-testid="wr-timeline-filters"
      >
        <button
          v-for="cat in categoryOptions"
          :key="cat.key"
          type="button"
          class="wrtc-filter-pill"
          :class="{ 'is-active': selectedCategory === cat.key }"
          @click="selectedCategory = cat.key"
        >
          {{ cat.label }}
        </button>
      </div>

      <div
        v-if="!filteredBuckets.length"
        class="wrtc-state"
      >
        当前分类下暂无诊疗事件。
      </div>

      <div
        v-else
        class="wrtc-timeline"
      >
        <section
          v-for="bucket in filteredBuckets"
          :key="bucket.day_key"
          class="wrtc-day-bucket"
        >
          <header class="wrtc-day-bucket__head">
            <strong>{{ bucket.date || bucket.label }}</strong>
            <span v-if="bucket.day_index">第 {{ bucket.day_index }} 天</span>
          </header>
          <div class="wrtc-events">
            <button
              v-for="ev in bucket.events"
              :key="ev.event_id"
              type="button"
              class="wrtc-event-card"
              @click="ev.document_id && $emit('open', ev.document_id)"
            >
              <div class="wrtc-event-card__head">
                <span class="wrtc-cat-tag">{{ ev.category_label }}</span>
                <span class="wrtc-event-card__time">{{ formatPanoramaTimestamp(ev.time) }}</span>
              </div>
              <strong class="wrtc-event-card__title">{{ ev.title }}</strong>
              <p
                v-if="ev.snippet"
                class="wrtc-event-card__snippet"
              >
                {{ ev.snippet }}
              </p>
            </button>
          </div>
        </section>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import {
  fetchPatientPanoramaSkeleton,
  formatPanoramaTimestamp,
  type PanoramaEvent,
  type PanoramaSkeletonData,
} from '@/services/patient-panorama-service'

const props = defineProps<{
  visitId: string
  instituteId: string
  patientId: string
  mode: 'timeline' | 'calendar'
}>()

defineEmits<{ open: [documentId: string] }>()

const WEEKDAYS = ['日', '一', '二', '三', '四', '五', '六']

const loading = ref(false)
const error = ref('')
const skeleton = shallowRef<PanoramaSkeletonData | null>(null)
const selectedCategory = ref('all')
const selectedDate = ref('')

let controller: AbortController | null = null
let loadSeq = 0

const categoryOptions = [
  { key: 'all', label: '全部' },
  { key: 'surgery', label: '手术' },
  { key: 'exam_lab', label: '检验检查' },
  { key: 'consultation', label: '会诊' },
  { key: 'course', label: '病程查房' },
  { key: 'admission', label: '入院' },
  { key: 'discharge', label: '出院' },
] as const

const allDayBuckets = computed(() => skeleton.value?.days ?? [])

const filteredBuckets = computed(() => {
  const cat = selectedCategory.value
  return allDayBuckets.value
    .map((bucket) => ({
      ...bucket,
      events:
        cat === 'all'
          ? bucket.events
          : bucket.events.filter((ev) => ev.category === cat),
    }))
    .filter((bucket) => bucket.events.length > 0)
    .slice()
    .reverse()
})

const recentSevenDays = computed(() => {
  const byDate = new Map<string, PanoramaEvent[]>()
  let latestDateStr = ''
  for (const bucket of allDayBuckets.value) {
    if (!bucket.date || !/^\d{4}-\d{2}-\d{2}$/.test(bucket.date)) continue
    byDate.set(bucket.date, bucket.events)
    if (bucket.date > latestDateStr) latestDateStr = bucket.date
  }
  if (!latestDateStr) return []
  const [y, m, d] = latestDateStr.split('-').map(Number)
  const anchor = new Date(y, m - 1, d)
  const list: Array<{
    date: string
    shortDate: string
    weekday: string
    events: PanoramaEvent[]
    hasCourse: boolean
    hasExamLabConsult: boolean
    hasSurgeryOrKey: boolean
  }> = []
  for (let offset = 6; offset >= 0; offset -= 1) {
    const dt = new Date(anchor.getTime() - offset * 86_400_000)
    const iso = `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`
    const evs = byDate.get(iso) ?? []
    list.push({
      date: iso,
      shortDate: `${dt.getMonth() + 1}/${dt.getDate()}`,
      weekday: `周${WEEKDAYS[dt.getDay()]}`,
      events: evs,
      hasCourse: evs.some((e) => e.category === 'course'),
      hasExamLabConsult: evs.some((e) => e.category === 'exam_lab' || e.category === 'consultation'),
      hasSurgeryOrKey: evs.some(
        (e) => e.category === 'surgery' || e.category === 'admission' || e.category === 'discharge' || e.category === 'rescue',
      ),
    })
  }
  return list
})

const selectedDayEvents = computed(() => {
  const day = recentSevenDays.value.find((d) => d.date === selectedDate.value)
  return day?.events ?? []
})

async function loadSkeleton() {
  const targetVisit = props.visitId?.trim() || ''
  const targetInst = props.instituteId?.trim() || ''
  const targetPat = props.patientId?.trim() || ''
  if (!targetVisit || !targetInst || !targetPat) return
  const seq = ++loadSeq
  controller?.abort()
  const localController = new AbortController()
  controller = localController
  const localSignal = localController.signal
  loading.value = true
  error.value = ''
  try {
    const res = await fetchPatientPanoramaSkeleton(
      {
        visitId: targetVisit,
        instituteId: targetInst,
        patientId: targetPat,
      },
      { signal: localSignal },
    )
    if (seq !== loadSeq || localSignal.aborted || res.aborted) return
    if (
      props.visitId?.trim() !== targetVisit ||
      props.instituteId?.trim() !== targetInst ||
      props.patientId?.trim() !== targetPat
    ) {
      return
    }
    if (!res.success || !res.data) {
      error.value = res.message || '加载诊疗时间轴失败'
      skeleton.value = null
      return
    }
    const caseRef = (res.data as { case_ref?: { institute_id?: string; patient_id?: string; visit_id?: string } }).case_ref
    if (caseRef) {
      const refInst = String(caseRef.institute_id || '').trim()
      const refPat = String(caseRef.patient_id || '').trim()
      const refVisit = String(caseRef.visit_id || '').trim()
      if (
        (refInst && refInst !== targetInst) ||
        (refPat && refPat !== targetPat) ||
        (refVisit && refVisit !== targetVisit)
      ) {
        error.value = '返回时间轴所属患者与当前选择不一致，已拦截展示'
        skeleton.value = null
        return
      }
    }
    skeleton.value = res.data
    const days = recentSevenDays.value
    if (days.length && (!selectedDate.value || !days.some((d) => d.date === selectedDate.value))) {
      const latestWithEvents = [...days].reverse().find((d) => d.events.length > 0) ?? days[days.length - 1]
      selectedDate.value = latestWithEvents.date
    }
  } finally {
    if (seq === loadSeq) {
      loading.value = false
    }
  }
}

watch(
  () => `${props.instituteId}||${props.patientId}||${props.visitId}`,
  () => {
    loadSeq += 1
    controller?.abort()
    loading.value = false
    skeleton.value = null
    error.value = ''
    selectedDate.value = ''
    selectedCategory.value = 'all'
    void loadSkeleton()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  loadSeq += 1
  controller?.abort()
})
</script>

<style scoped src="../styles/ward-round.css"></style>
