<template>
  <div
    v-if="visible"
    class="qc-rc-toggle-root"
    :class="variant === 'card' ? 'qc-rc-toggle-root--card mq-inset' : 'qc-rc-toggle-root--compact'"
    data-testid="remediation-copy-toggle"
  >
    <template v-if="variant === 'card'">
      <div class="qc-rc-toggle-card-copy">
        <strong>质控结果修改建议与一键复制</strong>
        <p>
          开启后，在单病历质控结果中提供 52 条启用规则的修改位置、核对依据与受控一键复制辅助（仅写入剪贴板，不写回病历系统，不改变质控结论）；关闭后恢复基础修改建议展示。
        </p>
        <p class="qc-rc-toggle-card-meta" data-testid="remediation-copy-toggle-meta">
          当前状态：<strong>{{ setting.enabled.value ? '已开启' : '已关闭' }}</strong>，配置来源：{{
            setting.source.value === 'file' ? '后台设置' : '部署默认值'
          }}，配置版本 {{ setting.revision.value }}
        </p>
        <p
          v-if="feedbackMessage"
          class="qc-rc-toggle-feedback"
          :class="{ 'is-error': feedbackError }"
          data-testid="remediation-copy-toggle-feedback"
        >
          {{ feedbackMessage }}
        </p>
      </div>
      <div class="qc-rc-toggle-card-control">
        <button
          type="button"
          role="switch"
          class="qc-rc-switch-btn"
          :class="{ 'is-checked': setting.enabled.value }"
          :aria-checked="setting.enabled.value"
          aria-label="切换质控结果修改建议与一键复制功能"
          :disabled="setting.saving.value || setting.loading.value"
          data-testid="remediation-copy-switch-btn"
          @click="handleToggle"
        >
          <span class="qc-rc-switch-track" aria-hidden="true">
            <span class="qc-rc-switch-thumb" />
          </span>
          <span class="qc-rc-switch-text">{{
            setting.saving.value ? '保存中…' : setting.enabled.value ? '开启' : '关闭'
          }}</span>
        </button>
      </div>
    </template>

    <template v-else>
      <button
        type="button"
        role="switch"
        class="qc-rc-compact-btn"
        :class="{ 'is-checked': setting.enabled.value }"
        :aria-checked="setting.enabled.value"
        aria-label="切换修改建议与一键复制功能"
        :disabled="setting.saving.value || setting.loading.value"
        :title="
          setting.enabled.value
            ? '点击关闭修改建议与一键复制辅助'
            : '点击开启修改建议与一键复制辅助'
        "
        data-testid="remediation-copy-switch-btn"
        @click="handleToggle"
      >
        <span class="qc-rc-compact-label">复制辅助</span>
        <span class="qc-rc-switch-track qc-rc-switch-track--sm" aria-hidden="true">
          <span class="qc-rc-switch-thumb qc-rc-switch-thumb--sm" />
        </span>
        <span class="qc-rc-compact-state">{{
          setting.saving.value ? '保存中' : setting.enabled.value ? '开' : '关'
        }}</span>
      </button>
      <span
        v-if="feedbackError && feedbackMessage"
        class="qc-rc-compact-error"
        data-testid="remediation-copy-toggle-feedback"
      >
        {{ feedbackMessage }}
      </span>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRemediationCopySetting } from '@/composables/useRemediationCopySetting'

const props = withDefaults(
  defineProps<{
    variant?: 'compact' | 'card'
  }>(),
  {
    variant: 'compact',
  },
)

const setting = useRemediationCopySetting()
const feedbackMessage = ref('')
const feedbackError = ref(false)

const visible = computed(() => setting.loaded.value && setting.canManage.value)

async function handleToggle() {
  if (setting.saving.value || !setting.canManage.value) return
  feedbackMessage.value = ''
  feedbackError.value = false
  const next = !setting.enabled.value
  const result = await setting.setEnabled(next)
  if (result.success) {
    feedbackError.value = false
    feedbackMessage.value = next
      ? '已开启质控结果修改建议与一键复制功能。'
      : '已关闭质控结果修改建议与一键复制功能。'
    return
  }
  feedbackError.value = true
  feedbackMessage.value = result.message || '保存开关状态失败，请稍后重试。'
}

onMounted(() => {
  void setting.load()
})
</script>

<style scoped>
.qc-rc-toggle-root--card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  padding: 20px;
  margin-top: 16px;
}

.qc-rc-toggle-card-copy {
  display: grid;
  gap: 6px;
}

.qc-rc-toggle-card-copy p {
  margin: 0;
  color: var(--mq-text-secondary, #64748b);
  font-size: 13px;
  line-height: 1.6;
}

.qc-rc-toggle-card-meta {
  font-size: 12px;
}

.qc-rc-toggle-feedback {
  font-size: 12px;
  color: #166534;
}

.qc-rc-toggle-feedback.is-error,
.qc-rc-compact-error {
  color: #b42318;
  font-size: 12px;
}

.qc-rc-switch-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  white-space: nowrap;
  cursor: pointer;
}

.qc-rc-switch-btn:disabled,
.qc-rc-compact-btn:disabled {
  opacity: 0.6;
  cursor: wait;
}

.qc-rc-switch-track {
  position: relative;
  display: inline-flex;
  align-items: center;
  width: 42px;
  height: 24px;
  border-radius: 999px;
  background: #cbd5e1;
  transition: background-color 0.15s ease;
}

.qc-rc-switch-btn.is-checked .qc-rc-switch-track,
.qc-rc-compact-btn.is-checked .qc-rc-switch-track {
  background: #0a6cff;
}

.qc-rc-switch-thumb {
  position: absolute;
  top: 3px;
  left: 3px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: #ffffff;
  transition: transform 0.15s ease;
}

.qc-rc-switch-btn.is-checked .qc-rc-switch-thumb {
  transform: translateX(18px);
}

.qc-rc-toggle-root--compact {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.qc-rc-compact-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border: 1px solid rgba(15, 23, 42, 0.14);
  border-radius: 999px;
  background: #ffffff;
  color: #334155;
  font-size: 12px;
  line-height: 18px;
  cursor: pointer;
}

.qc-rc-compact-btn.is-checked {
  border-color: rgba(10, 108, 255, 0.35);
  background: #f5f9ff;
  color: #0a5fd6;
}

.qc-rc-switch-track--sm {
  width: 28px;
  height: 16px;
}

.qc-rc-switch-thumb--sm {
  top: 2px;
  left: 2px;
  width: 12px;
  height: 12px;
}

.qc-rc-compact-btn.is-checked .qc-rc-switch-thumb--sm {
  transform: translateX(12px);
}

.qc-rc-compact-state {
  font-weight: 600;
}

@media (max-width: 600px) {
  .qc-rc-toggle-root--card {
    flex-direction: column;
    align-items: flex-start;
  }
}
</style>
