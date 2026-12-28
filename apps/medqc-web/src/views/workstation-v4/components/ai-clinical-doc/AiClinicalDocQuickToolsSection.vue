<template>
  <section class="wa-quick-tools">
    <div class="wa-quick-tools__head">
      <h2 class="wa-sub-title">
        全量住院文书专项起草
      </h2>
      <span class="wa-desc">如需为已出院或非当前在院病例起草 MDT、查房复盘或出院记录，可直接按住院记录检索</span>
    </div>
    <section
      class="ai-doc-grid"
      aria-label="AI临床文书功能入口"
      data-testid="ai-doc-card-grid"
    >
      <article
        v-for="tool in tools"
        :key="tool.key"
        class="mq-card ai-doc-card"
        :class="`ai-doc-card--${tool.key}`"
        :data-testid="`ai-doc-card-${tool.key}`"
      >
        <div class="ai-doc-card__top">
          <span
            class="ai-doc-card__icon-tile"
            aria-hidden="true"
          ><AiClinicalDocIcon
            :name="tool.icon"
            :size="24"
          /></span>
          <span class="ai-doc-card__badge">{{ tool.badge }}</span>
        </div>
        <div class="ai-doc-card__copy">
          <h2 class="ai-doc-card__title">
            {{ tool.title }}
          </h2>
          <p class="ai-doc-card__desc">
            {{ tool.description }}
          </p>
        </div>
        <ul class="mq-soft ai-doc-card__points">
          <li
            v-for="point in tool.points"
            :key="point"
            class="ai-doc-card__point"
          >
            <span
              class="ai-doc-card__dot"
              aria-hidden="true"
            /><span>{{ point }}</span>
          </li>
        </ul>
        <div class="ai-doc-card__footer">
          <button
            type="button"
            class="mq-btn ai-doc-card__cta"
            :data-testid="`ai-doc-start-${tool.key}`"
            @click="emit('select-tool', tool.key)"
          >
            <span>{{ tool.ctaLabel }}</span>
            <span
              class="ai-doc-card__cta-arrow"
              aria-hidden="true"
            ><ArrowRight :size="16" /></span>
          </button>
        </div>
      </article>
    </section>
  </section>

  <section
    class="mq-card ai-doc-compliance"
    aria-label="草稿隔离与临床审阅说明"
    data-testid="ai-doc-compliance-bar"
  >
    <div class="ai-doc-compliance__group">
      <span
        class="ai-doc-compliance__dot"
        aria-hidden="true"
      />
      <div>
        <strong class="ai-doc-compliance__title">按账号与住院记录严格隔离</strong>
        <p class="ai-doc-compliance__text">
          草稿、待办与个人工作态按当前登录账号、机构、临床数据源及患者住院三键隔离保存，切换临床数据源立即清空旧源缓存。
        </p>
      </div>
    </div>
    <div class="ai-doc-compliance__group">
      <span
        class="ai-doc-compliance__dot ai-doc-compliance__dot--safety"
        aria-hidden="true"
      />
      <div>
        <strong class="ai-doc-compliance__title">医师审阅确认边界</strong>
        <p class="ai-doc-compliance__text">
          AI 生成内容仅供临床参考，须由主管医师结合原始病历审阅确认，不自动写入正式病历。
        </p>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { ArrowRight } from 'lucide-vue-next'
import type { WARD_CLINICAL_DOC_TOOLS } from '@/services/ward-assistant-service'
import AiClinicalDocIcon from './AiClinicalDocIcon.vue'

type ClinicalDocToolItem = (typeof WARD_CLINICAL_DOC_TOOLS)[number]

defineProps<{
  tools: readonly ClinicalDocToolItem[]
}>()

const emit = defineEmits<{
  (e: 'select-tool', tool: ClinicalDocToolItem['key']): void
}>()
</script>

<style scoped src="../../styles/ai-clinical-doc.css"></style>
<style scoped src="../../styles/ward-assistant.css"></style>
