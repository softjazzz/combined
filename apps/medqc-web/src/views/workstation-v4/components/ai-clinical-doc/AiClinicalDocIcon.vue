<script setup lang="ts">
export type ClinicalDocIconName = 'mdt' | 'ward-round' | 'discharge' | 'sparkles'

withDefaults(
  defineProps<{
    name: ClinicalDocIconName
    size?: number
  }>(),
  { size: 24 },
)
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    aria-hidden="true"
    class="ai-doc-svg-icon"
  >
    <!-- 多学科协作（MDT要点）：三位会诊协作节点与联结环 -->
    <template v-if="name === 'mdt'">
      <circle
        cx="12"
        cy="6.5"
        r="2.6"
        fill="currentColor"
        fill-opacity="0.16"
        stroke="currentColor"
        stroke-width="1.6"
      />
      <circle
        cx="5.8"
        cy="15.8"
        r="2.3"
        fill="currentColor"
        fill-opacity="0.16"
        stroke="currentColor"
        stroke-width="1.6"
      />
      <circle
        cx="18.2"
        cy="15.8"
        r="2.3"
        fill="currentColor"
        fill-opacity="0.16"
        stroke="currentColor"
        stroke-width="1.6"
      />
      <path
        d="M9.9 8.4 7.2 13.7M14.1 8.4l2.7 5.3M8.3 16.4h7.4"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        opacity="0.55"
      />
      <circle
        cx="12"
        cy="13.5"
        r="1.15"
        fill="currentColor"
      />
    </template>

    <!-- 听诊器查房（查房要点）：医疗听诊器与听诊头 -->
    <template v-else-if="name === 'ward-round'">
      <path
        d="M6.5 4.2v4.6a4.5 4.5 0 0 0 9 0V4.2"
        fill="currentColor"
        fill-opacity="0.14"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
      <path
        d="M5.2 4.2h2.4M14.4 4.2h2.4"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        opacity="0.55"
      />
      <path
        d="M11 13.3v2.3a4.2 4.2 0 0 0 8.4 0v-2.1"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
      <circle
        cx="19.4"
        cy="11.2"
        r="2.2"
        fill="currentColor"
        fill-opacity="0.16"
        stroke="currentColor"
        stroke-width="1.6"
      />
      <circle
        cx="19.4"
        cy="11.2"
        r="0.75"
        fill="currentColor"
      />
    </template>

    <!-- 医疗文书（出院记录）：结构化出院文书与核签标识 -->
    <template v-else-if="name === 'discharge'">
      <path
        d="M6.5 3.5h7.3l4.2 4.2v11.3a1.8 1.8 0 0 1-1.8 1.8H6.5a1.8 1.8 0 0 1-1.8-1.8V5.3a1.8 1.8 0 0 1 1.8-1.8z"
        fill="currentColor"
        fill-opacity="0.16"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linejoin="round"
      />
      <path
        d="M13.8 3.5v4.2H18"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
      <path
        d="M8.2 11.2h6.4M8.2 14.4h4.4"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        opacity="0.55"
      />
      <path
        d="m13.6 16.9 1.4 1.4 2.8-3"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
    </template>

    <!-- 星光（工作台辅助标徽） -->
    <template v-else>
      <path
        d="M12 3.5c.6 3.9 2.6 5.9 6.5 6.5-3.9.6-5.9 2.6-6.5 6.5-.6-3.9-2.6-5.9-6.5-6.5 3.9-.6 5.9-2.6 6.5-6.5z"
        fill="currentColor"
        fill-opacity="0.16"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linejoin="round"
      />
      <path
        d="M18.5 15.5v4M16.5 17.5h4"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        opacity="0.55"
      />
    </template>
  </svg>
</template>

<style scoped>
.ai-doc-svg-icon {
  display: block;
  flex-shrink: 0;
}
</style>
