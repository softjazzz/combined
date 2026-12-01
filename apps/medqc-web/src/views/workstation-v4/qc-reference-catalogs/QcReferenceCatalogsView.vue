<template>
  <section
    class="catalog-page"
    aria-label="质控资料目录配置"
  >
    <div class="catalog-page-inner">
      <header class="catalog-page-header">
        <div class="catalog-title-block">
          <div class="catalog-eyebrow mq-page-eyebrow">
            规则 · {{ canEdit ? '院区可配置' : '只读查看' }}
          </div>
          <h1 class="mq-page-title">
            质控资料目录配置
          </h1>
          <p>
            基于国家/系统内置基线维护本院质控参考目录（增量覆盖，不破坏基线升级）。变更仅对新发起的质控任务生效。
          </p>
        </div>
        <div class="catalog-page-actions">
          <div
            v-if="overview?.is_global_admin"
            class="institute-picker"
          >
            <span class="institute-label">目标院区</span>
            <a-select
              v-model:value="selectedInstituteId"
              allow-clear
              class="institute-select"
              placeholder="预览内置基线（选择院区可编辑）"
              data-testid="catalog-institute-select"
              @change="handleInstituteChange"
            >
              <a-select-option
                v-for="inst in overview.available_institutes"
                :key="inst"
                :value="inst"
              >
                {{ inst }}
              </a-select-option>
            </a-select>
          </div>
          <span
            v-else-if="effectiveInstituteId"
            class="institute-pill"
            data-testid="catalog-institute-badge"
          >
            院区：{{ effectiveInstituteId }}
          </span>

          <span
            class="catalog-version"
            :class="{ 'is-error': Boolean(loadError && !pageData) }"
            data-testid="catalog-version"
          >{{ versionBadgeText }}</span>

          <a-button
            data-testid="catalog-download-template"
            :loading="downloadingTemplate"
            @click="handleDownloadTemplate"
          >
            <Download :size="15" />下载模板
          </a-button>
          <a-button
            v-if="canEdit"
            data-testid="catalog-open-import"
            @click="openImportModal"
          >
            <Upload :size="15" />CSV 导入
          </a-button>
          <a-button
            v-if="canEdit"
            danger
            :disabled="currentOverrideCount === 0"
            data-testid="catalog-open-reset"
            @click="openResetModal"
          >
            <RotateCcw :size="15" />恢复默认
          </a-button>
        </div>
      </header>

      <nav
        class="catalog-tabs"
        role="tablist"
        aria-label="质控资料目录分类"
      >
        <button
          v-for="tab in catalogTabs"
          :key="tab.key"
          type="button"
          role="tab"
          class="catalog-tab"
          :class="{ active: activeCatalogKey === tab.key }"
          :aria-selected="activeCatalogKey === tab.key"
          :aria-pressed="activeCatalogKey === tab.key"
          :data-testid="`catalog-tab-${tab.key}`"
          @click="switchCatalog(tab.key)"
        >
          <span class="catalog-tab-title">{{ tab.title }}</span>
          <span class="catalog-tab-meta">
            <span>{{ tab.activeCount ?? '—' }} 条生效</span>
            <span
              v-if="tab.overrideCount > 0"
              class="catalog-tab-badge"
            >
              {{ tab.overrideCount }} 项变更
            </span>
          </span>
        </button>
      </nav>

      <section class="catalog-workbench">
        <div
          v-if="overview?.is_global_admin && !effectiveInstituteId"
          class="notice-strip is-info"
          data-testid="catalog-baseline-preview-banner"
        >
          <Info :size="17" />
          <span>当前处于<strong>内置基线只读预览</strong>模式；请在右上角选择具体院区后再进行增删改或 CSV 导入。</span>
        </div>

        <div
          v-if="pageData"
          class="policy-strip"
        >
          <ShieldCheck :size="18" />
          <div class="policy-body">
            <div class="policy-headline">
              <strong>{{ pageData.title }}判定口径</strong>
              <span
                v-for="rule in pageData.affected_rules"
                :key="rule"
                class="rule-chip"
              >{{ rule }}</span>
            </div>
            <p class="policy-text">
              {{ pageData.policy }}
            </p>
            <p class="policy-effective-note">
              生效范围：所有保存、导入与恢复操作仅对新发起的质控任务生效，历史任务仍按原冻结快照展示。
              <template v-if="pageData.updated_at">
                最近变更：{{ formatTime(pageData.updated_at) }}
                <template v-if="pageData.updated_by_name">（{{ pageData.updated_by_name }}）</template>
              </template>
            </p>
          </div>
        </div>

        <div
          v-if="activeCatalogKey === 'surgery_procedure'"
          class="summary-strip"
        >
          <button
            type="button"
            class="summary-item"
            :class="{ active: isAllFilter }"
            :aria-pressed="isAllFilter"
            data-testid="catalog-summary-all"
            @click="showAll"
          >
            <span>生效条目</span><strong>{{ pageData?.summary.active ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: filters.category === '手术' && !filters.level }"
            :aria-pressed="filters.category === '手术' && !filters.level"
            @click="showSurgeries"
          >
            <span>手术</span><strong>{{ pageData?.summary.surgery ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: isLevelFourFilter }"
            :aria-pressed="isLevelFourFilter"
            @click="showLevelFour"
          >
            <span>四级手术</span><strong>{{ pageData?.summary.level_four_surgery ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: filters.category === 'operation' }"
            :aria-pressed="filters.category === 'operation'"
            @click="showOperations"
          >
            <span>非手术/操作</span><strong>{{ pageData?.summary.operation ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: filters.source === 'modified' }"
            :aria-pressed="filters.source === 'modified'"
            data-testid="catalog-summary-modified"
            @click="showModified"
          >
            <span>本院变更</span><strong>{{ currentOverrideCount }}</strong>
          </button>
        </div>

        <div
          v-else
          class="summary-strip"
        >
          <button
            type="button"
            class="summary-item"
            :class="{ active: isAllFilter }"
            :aria-pressed="isAllFilter"
            data-testid="catalog-summary-all"
            @click="showAll"
          >
            <span>生效总数</span><strong>{{ pageData?.summary.active ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: filters.source === 'baseline' }"
            :aria-pressed="filters.source === 'baseline'"
            @click="filterBySource('baseline')"
          >
            <span>内置基线</span><strong>{{ pageData?.summary.baseline ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: filters.source === 'overridden' }"
            :aria-pressed="filters.source === 'overridden'"
            @click="filterBySource('overridden')"
          >
            <span>本院覆盖</span><strong>{{ pageData?.summary.overridden ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: filters.source === 'custom' }"
            :aria-pressed="filters.source === 'custom'"
            @click="filterBySource('custom')"
          >
            <span>本院新增</span><strong>{{ pageData?.summary.custom ?? '—' }}</strong>
          </button>
          <button
            type="button"
            class="summary-item"
            :class="{ active: filters.source === 'disabled' }"
            :aria-pressed="filters.source === 'disabled'"
            @click="filterBySource('disabled')"
          >
            <span>已停用</span><strong>{{ pageData?.summary.disabled ?? '—' }}</strong>
          </button>
        </div>

        <div class="filter-bar">
          <a-input
            v-model:value="filters.keyword"
            allow-clear
            class="catalog-search"
            :placeholder="searchPlaceholder"
            data-testid="catalog-keyword-input"
            @press-enter="applyFilters"
          >
            <template #prefix>
              <Search :size="15" />
            </template>
          </a-input>

          <a-select
            v-if="showCategoryFilter"
            v-model:value="filters.category"
            allow-clear
            class="catalog-select"
            placeholder="全部分类"
            @change="applyFilters"
          >
            <a-select-option
              v-for="item in categoryOptions"
              :key="item.value"
              :value="item.value"
            >
              {{ item.label }}
            </a-select-option>
          </a-select>

          <a-select
            v-if="activeCatalogKey === 'surgery_procedure'"
            v-model:value="filters.level"
            allow-clear
            class="catalog-select level-select"
            placeholder="全部等级"
            @change="applyFilters"
          >
            <a-select-option
              v-for="level in pageData?.filter_options.levels || []"
              :key="level"
              :value="level"
            >
              {{ level }}
            </a-select-option>
          </a-select>

          <a-select
            v-model:value="filters.source"
            allow-clear
            class="catalog-select source-select"
            placeholder="全部来源状态"
            data-testid="catalog-source-select"
            @change="applyFilters"
          >
            <a-select-option
              v-for="source in sourceFilterOptions"
              :key="source.value"
              :value="source.value"
            >
              {{ source.label }}
            </a-select-option>
          </a-select>

          <div class="filter-actions">
            <a-button
              type="primary"
              @click="applyFilters"
            >
              <Search :size="15" />查询
            </a-button>
            <a-button @click="resetFilters">
              <RefreshCw :size="15" />重置
            </a-button>
            <a-button
              v-if="canEdit"
              type="primary"
              class="add-item-btn"
              data-testid="catalog-add-item"
              @click="openCreateModal"
            >
              <Plus :size="15" />新增条目
            </a-button>
          </div>
        </div>

        <div class="catalog-table-wrap">
          <div
            v-if="loadError"
            class="catalog-error-banner"
            data-testid="catalog-load-error"
          >
            <span>{{ loadError }}</span>
            <a-button
              size="small"
              type="primary"
              data-testid="catalog-retry"
              @click="reloadAll"
            >
              重新加载
            </a-button>
          </div>

          <div class="catalog-table-meta">
            <span>当前筛选 <strong>{{ pageData?.total ?? 0 }}</strong> 条</span>
            <span>{{ tableHintText }}</span>
          </div>

          <a-table
            :columns="tableColumns"
            :data-source="pageData?.items || []"
            :loading="loading"
            :pagination="pagination"
            :row-key="(record: QcReferenceCatalogItem) => record.key"
            :scroll="{ x: 840 }"
            size="middle"
            table-layout="fixed"
            @change="handleTableChange"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'identity'">
                <div
                  class="catalog-identity"
                  :class="{ 'is-disabled': record.override_status === 'disabled' }"
                >
                  <code v-if="record.code">{{ record.code }}</code>
                  <div class="identity-text">
                    <strong>{{ record.name }}</strong>
                    <span
                      v-if="record.note"
                      class="item-note"
                    >{{ record.note }}</span>
                  </div>
                </div>
              </template>

              <template v-else-if="column.key === 'category'">
                <span
                  class="category-label"
                  :class="{ surgery: record.category === '手术' || record.category === '介入治疗' }"
                >
                  {{ record.category || '—' }}
                </span>
              </template>

              <template v-else-if="column.key === 'effective_level'">
                <span
                  v-if="record.effective_level"
                  class="level-label"
                  :class="levelClass(record.effective_level)"
                >
                  {{ record.effective_level }}
                </span>
                <span
                  v-else
                  class="muted-value"
                >不适用</span>
              </template>

              <template v-else-if="column.key === 'matching'">
                <div class="matching-cell">
                  <div
                    v-if="(record.aliases || []).length"
                    class="matching-row"
                  >
                    <span class="matching-label">别名</span>
                    <span class="matching-values">{{ (record.aliases || []).join('、') }}</span>
                  </div>
                  <div
                    v-if="(record.exclude_terms || []).length"
                    class="matching-row is-exclude"
                  >
                    <span class="matching-label">排除</span>
                    <span class="matching-values">{{ (record.exclude_terms || []).join('、') }}</span>
                  </div>
                  <span
                    v-if="!(record.aliases || []).length && !(record.exclude_terms || []).length"
                    class="muted-value"
                  >按通用名默认匹配</span>
                </div>
              </template>

              <template v-else-if="column.key === 'status'">
                <span
                  class="status-pill"
                  :class="`is-${record.override_status}`"
                >
                  {{ statusLabel(record.override_status) }}
                </span>
              </template>

              <template v-else-if="column.key === 'actions'">
                <div class="row-actions">
                  <a-button
                    type="link"
                    size="small"
                    :data-testid="`catalog-edit-${record.key}`"
                    @click="openEditModal(record as QcReferenceCatalogItem)"
                  >
                    编辑
                  </a-button>
                  <a-button
                    v-if="record.is_baseline && record.override_status !== 'disabled'"
                    type="link"
                    size="small"
                    danger
                    :data-testid="`catalog-disable-${record.key}`"
                    @click="handleItemStatusAction(record as QcReferenceCatalogItem, 'disable')"
                  >
                    停用
                  </a-button>
                  <a-button
                    v-if="record.is_baseline && (record.override_status === 'overridden' || record.override_status === 'disabled')"
                    type="link"
                    size="small"
                    :data-testid="`catalog-restore-${record.key}`"
                    @click="handleItemStatusAction(record as QcReferenceCatalogItem, 'restore')"
                  >
                    还原默认
                  </a-button>
                  <a-button
                    v-if="!record.is_baseline"
                    type="link"
                    size="small"
                    danger
                    :data-testid="`catalog-delete-${record.key}`"
                    @click="handleItemStatusAction(record as QcReferenceCatalogItem, 'delete_custom')"
                  >
                    删除
                  </a-button>
                </div>
              </template>
            </template>

            <template #emptyText>
              <a-empty :description="loadError ? '目录加载失败，请点击重试' : '没有符合当前筛选条件的目录条目'">
                <a-button
                  v-if="loadError"
                  size="small"
                  type="primary"
                  @click="reloadAll"
                >
                  重新加载
                </a-button>
              </a-empty>
            </template>
          </a-table>
        </div>
      </section>
    </div>

    <!-- 新增 / 编辑条目弹窗 -->
    <a-modal
      v-model:open="editModalOpen"
      :title="editModalTitle"
      :confirm-loading="savingItem"
      ok-text="保存变更"
      cancel-text="取消"
      width="560px"
      @ok="submitItemEdit"
    >
      <div class="modal-form">
        <div
          v-if="editError"
          class="modal-error-alert"
          data-testid="catalog-edit-error"
        >
          <span>{{ editError }}</span>
          <a-button
            v-if="editConflict"
            size="small"
            type="link"
            @click="refreshAfterConflict"
          >
            刷新最新版本
          </a-button>
        </div>

        <div
          v-if="requiresCodeField"
          class="form-field"
        >
          <label class="form-label required">{{ codeFieldLabel }}</label>
          <a-input
            v-model:value="editForm.code"
            :disabled="editMode === 'edit' && editingItem?.is_baseline"
            :placeholder="activeCatalogKey === 'surgery_procedure' ? '如 86.59 或 HOSP-001' : '如 P99'"
            data-testid="catalog-form-code"
          />
        </div>

        <div class="form-field">
          <label class="form-label required">{{ nameFieldLabel }}</label>
          <a-input
            v-model:value="editForm.name"
            :disabled="editMode === 'edit' && !requiresCodeField && editingItem?.is_baseline"
            placeholder="请输入规范名称"
            data-testid="catalog-form-name"
          />
        </div>

        <div
          v-if="activeCatalogKey === 'surgery_procedure'"
          class="form-row-2"
        >
          <div class="form-field">
            <label class="form-label required">操作分类</label>
            <a-select
              v-model:value="editForm.category"
              placeholder="选择分类"
              data-testid="catalog-form-category"
            >
              <a-select-option value="手术">手术</a-select-option>
              <a-select-option value="介入治疗">介入治疗</a-select-option>
              <a-select-option value="治疗性操作">治疗性操作</a-select-option>
              <a-select-option value="诊断性操作">诊断性操作</a-select-option>
            </a-select>
          </div>
          <div class="form-field">
            <label class="form-label">生效手术级别</label>
            <a-select
              v-model:value="editForm.effective_level"
              allow-clear
              :disabled="editForm.category !== '手术' && editForm.category !== '介入治疗'"
              placeholder="仅手术/介入治疗适用"
              data-testid="catalog-form-level"
            >
              <a-select-option value="四级">四级</a-select-option>
              <a-select-option value="三级">三级</a-select-option>
              <a-select-option value="二级">二级</a-select-option>
              <a-select-option value="一级">一级</a-select-option>
            </a-select>
          </div>
        </div>

        <div
          v-if="activeCatalogKey === 'key_antimicrobial'"
          class="form-field"
        >
          <label class="form-label required">药物类别</label>
          <a-input
            v-model:value="editForm.category"
            placeholder="如 碳青霉烯类、糖肽类、三代头孢菌素"
            data-testid="catalog-form-drug-category"
          />
        </div>

        <template v-if="isDrugCatalog">
          <div class="form-field">
            <label class="form-label">别名 / 商品名（逗号、竖线或换行分隔，字面安全匹配）</label>
            <a-textarea
              v-model:value="editForm.aliasesText"
              :rows="2"
              placeholder="如 美平|美罗培南针（严禁正则，系统自动做字面安全匹配）"
              data-testid="catalog-form-aliases"
            />
          </div>
          <div class="form-field">
            <label class="form-label">排除词（命中时跳过该药物）</label>
            <a-textarea
              v-model:value="editForm.excludeTermsText"
              :rows="2"
              placeholder="如 滴眼液|眼膏|外用"
              data-testid="catalog-form-excludes"
            />
          </div>
        </template>

        <div class="form-field">
          <label class="form-label">备注</label>
          <a-input
            v-model:value="editForm.note"
            placeholder="可选，记录院内发文依据或维护说明"
          />
        </div>

        <div class="form-field">
          <label class="form-label">变更说明</label>
          <a-input
            v-model:value="editForm.change_reason"
            placeholder="可选，记录本次修改原因（将写入审计记录）"
          />
        </div>
      </div>
    </a-modal>

    <!-- CSV 批量导入弹窗 -->
    <a-modal
      v-model:open="importModalOpen"
      :title="`CSV 批量导入 · ${currentCatalogTitle}`"
      :confirm-loading="importingCsv"
      ok-text="校验并导入"
      cancel-text="取消"
      width="600px"
      @ok="submitCsvImport"
    >
      <div class="modal-form">
        <div class="import-tip-box">
          <p>
            支持 UTF-8 / UTF-8 BOM / GBK 编码，最大 2MB，单次最多 2,000 行。任一行校验失败将整批回滚，不会产生半成品写入。
          </p>
          <a-button
            size="small"
            @click="handleDownloadTemplate"
          >
            <Download :size="14" />下载当前目录 CSV 模板
          </a-button>
        </div>

        <div class="form-field">
          <label class="form-label required">选择 CSV 文件</label>
          <input
            ref="fileInputRef"
            type="file"
            accept=".csv,text/csv"
            class="native-file-input"
            data-testid="catalog-import-file"
            @change="handleFilePicked"
          >
          <span
            v-if="importFile"
            class="picked-file-name"
          >
            已选择：{{ importFile.name }}（{{ Math.max(1, Math.round(importFile.size / 1024)) }} KB）
          </span>
        </div>

        <div class="form-field">
          <label class="form-label required">导入模式</label>
          <a-radio-group
            v-model:value="importMode"
            data-testid="catalog-import-mode"
          >
            <a-radio value="merge">
              增量合并（仅更新 CSV 涉及条目，保留本院其他覆盖）
            </a-radio>
            <a-radio value="replace_overrides">
              全量替换本院覆盖（清空本院历史覆盖后按 CSV 重建，保留内置基线）
            </a-radio>
          </a-radio-group>
        </div>

        <div class="form-field">
          <label class="form-label">变更说明</label>
          <a-input
            v-model:value="importReason"
            placeholder="可选，如：导入 2026 年医务科最新抗菌药物分级目录"
          />
        </div>

        <div
          v-if="importError"
          class="modal-error-alert"
          data-testid="catalog-import-error"
        >
          <div>
            <strong>{{ importError }}</strong>
            <ul
              v-if="importRowErrors.length"
              class="import-error-list"
            >
              <li
                v-for="(err, idx) in importRowErrors"
                :key="idx"
              >
                <span v-if="err.row">第 {{ err.row }} 行：</span>{{ err.message }}
              </li>
            </ul>
          </div>
        </div>
      </div>
    </a-modal>

    <!-- 恢复默认确认弹窗 -->
    <a-modal
      v-model:open="resetModalOpen"
      :title="`恢复默认基线 · ${currentCatalogTitle}`"
      :confirm-loading="resettingCatalog"
      ok-text="确认恢复默认"
      ok-type="danger"
      cancel-text="取消"
      width="480px"
      @ok="submitCatalogReset"
    >
      <div class="modal-form">
        <p class="reset-warning">
          确定清空本院在<strong>{{ currentCatalogTitle }}</strong>下的全部 {{ currentOverrideCount }} 项自定义新增、覆盖和停用记录，并恢复系统内置默认基线吗？
        </p>
        <p class="policy-effective-note">
          已完成的历史质控任务不会受影响；恢复仅对新发起的质控任务生效。
        </p>
        <div class="form-field">
          <label class="form-label">变更说明</label>
          <a-input
            v-model:value="resetReason"
            placeholder="可选，记录恢复默认原因"
          />
        </div>
        <div
          v-if="resetError"
          class="modal-error-alert"
        >
          {{ resetError }}
        </div>
      </div>
    </a-modal>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue'
import { message } from 'ant-design-vue'
import {
  Download,
  Info,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldCheck,
  Upload,
} from 'lucide-vue-next'
import {
  downloadReferenceCatalogTemplate,
  fetchReferenceCatalogItems,
  fetchReferenceCatalogSummaries,
  importReferenceCatalogCsv,
  parseCatalogApiError,
  resetReferenceCatalog,
  updateReferenceCatalogItemStatus,
  upsertReferenceCatalogItem,
  type CatalogOverrideStatus,
  type QcReferenceCatalogItem,
  type QcReferenceCatalogItemsPage,
  type QcReferenceCatalogKey,
  type QcReferenceCatalogOverview,
} from '@/services/qcReferenceCatalogService'

const CATALOG_ORDER: Array<{ key: QcReferenceCatalogKey; defaultTitle: string }> = [
  { key: 'surgery_procedure', defaultTitle: '手术分级目录' },
  { key: 'special_antimicrobial', defaultTitle: '特殊使用级抗菌药物' },
  { key: 'key_antimicrobial', defaultTitle: '重点抗菌药物' },
  { key: 'invasive_procedure', defaultTitle: '有创操作目录' },
]

const VALID_CATALOG_KEYS = new Set<string>(CATALOG_ORDER.map((item) => item.key))

const router = useRouter()
const route = (() => {
  try {
    return typeof useRoute === 'function' ? useRoute() : null
  } catch {
    return null
  }
})()

const activeCatalogKey = ref<QcReferenceCatalogKey>('surgery_procedure')
const selectedInstituteId = ref<string | undefined>(undefined)
const overview = ref<QcReferenceCatalogOverview | null>(null)
const pageData = ref<QcReferenceCatalogItemsPage | null>(null)
const loading = ref(false)
const loadError = ref('')
const downloadingTemplate = ref(false)

let requestSeq = 0
let activeAbortController: AbortController | null = null
let isApplyingRouteQuery = false

const filters = reactive({
  keyword: '',
  category: undefined as string | undefined,
  level: undefined as string | undefined,
  source: undefined as string | undefined,
  page: 1,
  pageSize: 20,
})

// Add / Edit modal state
const editModalOpen = ref(false)
const editMode = ref<'create' | 'edit'>('create')
const editingItem = ref<QcReferenceCatalogItem | null>(null)
const savingItem = ref(false)
const editError = ref('')
const editConflict = ref(false)
const editForm = reactive({
  code: '',
  name: '',
  category: '手术',
  effective_level: undefined as string | undefined,
  aliasesText: '',
  excludeTermsText: '',
  note: '',
  change_reason: '',
})

// Import modal state
const importModalOpen = ref(false)
const importMode = ref<'merge' | 'replace_overrides'>('merge')
const importFile = ref<File | null>(null)
const importReason = ref('')
const importingCsv = ref(false)
const importError = ref('')
const importRowErrors = ref<Array<{ row?: number; message: string }>>([])
const fileInputRef = ref<HTMLInputElement | null>(null)

// Reset modal state
const resetModalOpen = ref(false)
const resetReason = ref('')
const resettingCatalog = ref(false)
const resetError = ref('')

function readQueryText(value: unknown): string {
  if (Array.isArray(value)) return typeof value[0] === 'string' ? value[0] : ''
  return typeof value === 'string' ? value : ''
}

function parsePositiveInt(value: unknown, fallback: number): number {
  const parsed = Number.parseInt(readQueryText(value), 10)
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback
}

function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const candidate = error as { code?: unknown; name?: unknown }
  return (
    candidate.code === 'ERR_CANCELED' ||
    candidate.name === 'CanceledError' ||
    candidate.name === 'AbortError'
  )
}

const effectiveInstituteId = computed(
  () => pageData.value?.institute_id || overview.value?.institute_id || selectedInstituteId.value || '',
)

const canEdit = computed(() => Boolean(pageData.value?.can_edit ?? overview.value?.can_edit))

const currentCatalogSummary = computed(
  () => overview.value?.catalogs.find((c) => c.key === activeCatalogKey.value) || null,
)

const currentCatalogTitle = computed(
  () =>
    pageData.value?.title ||
    currentCatalogSummary.value?.title ||
    CATALOG_ORDER.find((c) => c.key === activeCatalogKey.value)?.defaultTitle ||
    '质控资料目录',
)

const currentOverrideCount = computed(() => {
  const counts = pageData.value?.summary || currentCatalogSummary.value?.summary
  if (!counts) return 0
  return (counts.overridden || 0) + (counts.custom || 0) + (counts.disabled || 0)
})

const catalogTabs = computed(() =>
  CATALOG_ORDER.map((entry) => {
    const summary = overview.value?.catalogs.find((item) => item.key === entry.key)
    return {
      key: entry.key,
      title: summary?.title || entry.defaultTitle,
      activeCount: summary?.summary.active,
      overrideCount: summary?.override_count || 0,
    }
  }),
)

const versionBadgeText = computed(() => {
  if (pageData.value) {
    if (pageData.value.revision > 0) {
      return `v${pageData.value.revision} · ${pageData.value.short_hash}`
    }
    return `内置基线 · ${pageData.value.short_hash}`
  }
  if (loading.value) return '目录加载中'
  if (loadError.value) return '目录加载失败'
  return '暂无目录版本'
})

const isDrugCatalog = computed(
  () =>
    activeCatalogKey.value === 'special_antimicrobial' ||
    activeCatalogKey.value === 'key_antimicrobial',
)

const requiresCodeField = computed(
  () =>
    activeCatalogKey.value === 'surgery_procedure' ||
    activeCatalogKey.value === 'invasive_procedure',
)

const codeFieldLabel = computed(() =>
  activeCatalogKey.value === 'surgery_procedure' ? '手术/操作编码 (ICD-9-CM-3 或院内编码)' : '操作编码',
)

const nameFieldLabel = computed(() => {
  if (activeCatalogKey.value === 'surgery_procedure') return '手术/操作名称'
  if (activeCatalogKey.value === 'invasive_procedure') return '有创操作名称'
  return '药物通用名'
})

const editModalTitle = computed(() => {
  const verb = editMode.value === 'create' ? '新增条目' : '编辑条目'
  return `${verb} · ${currentCatalogTitle.value}`
})

const showCategoryFilter = computed(
  () =>
    activeCatalogKey.value === 'surgery_procedure' ||
    activeCatalogKey.value === 'key_antimicrobial',
)

const categoryOptions = computed(() => {
  const categories = pageData.value?.filter_options.categories || []
  const mapped = categories.map((value) => ({ value, label: value }))
  if (activeCatalogKey.value === 'surgery_procedure') {
    return [...mapped, { value: 'operation', label: '全部非手术/操作' }]
  }
  return mapped
})

const sourceFilterOptions = computed(
  () =>
    pageData.value?.filter_options.sources || [
      { value: 'modified', label: '仅本院变更' },
      { value: 'baseline', label: '内置基线' },
      { value: 'overridden', label: '本院覆盖' },
      { value: 'custom', label: '本院新增' },
      { value: 'disabled', label: '已停用' },
    ],
)

const searchPlaceholder = computed(() => {
  if (activeCatalogKey.value === 'surgery_procedure') return '搜索手术操作编码、名称或备注'
  if (activeCatalogKey.value === 'invasive_procedure') return '搜索有创操作编码、名称或备注'
  return '搜索药物通用名、别名、排除词或备注'
})

const tableHintText = computed(() => {
  if (activeCatalogKey.value === 'surgery_procedure') {
    return '本院覆盖优先于内置基线；停用后不触发手术类规则'
  }
  if (isDrugCatalog.value) {
    return '别名与排除词均采用字面安全匹配，大小写不敏感'
  }
  return '本院新增与停用项同步生效于有创操作记录检出规则'
})

const tableColumns = computed<TableColumnsType<QcReferenceCatalogItem>>(() => {
  const actionCol = canEdit.value
    ? [{ title: '操作', key: 'actions', width: 170 }]
    : []
  if (activeCatalogKey.value === 'surgery_procedure') {
    return [
      { title: '编码与名称', key: 'identity', width: 340 },
      { title: '类型', key: 'category', width: 108 },
      { title: '生效等级', key: 'effective_level', width: 96 },
      { title: '来源状态', key: 'status', width: 112 },
      ...actionCol,
    ]
  }
  if (activeCatalogKey.value === 'key_antimicrobial') {
    return [
      { title: '通用名与备注', key: 'identity', width: 220 },
      { title: '药物类别', key: 'category', width: 136 },
      { title: '别名与排除词', key: 'matching', width: 240 },
      { title: '来源状态', key: 'status', width: 112 },
      ...actionCol,
    ]
  }
  if (activeCatalogKey.value === 'special_antimicrobial') {
    return [
      { title: '通用名与备注', key: 'identity', width: 260 },
      { title: '别名与排除词', key: 'matching', width: 300 },
      { title: '来源状态', key: 'status', width: 112 },
      ...actionCol,
    ]
  }
  return [
    { title: '操作编码与名称', key: 'identity', width: 460 },
    { title: '来源状态', key: 'status', width: 120 },
    ...actionCol,
  ]
})

const pagination = computed<TablePaginationConfig>(() => ({
  current: pageData.value?.page || filters.page,
  pageSize: pageData.value?.page_size || filters.pageSize,
  total: pageData.value?.total || 0,
  showSizeChanger: true,
  pageSizeOptions: ['20', '50', '100'],
  showTotal: (total: number) => `共 ${total} 条`,
  size: 'small',
}))

const isAllFilter = computed(
  () =>
    !filters.category &&
    !filters.level &&
    !filters.source &&
    !String(filters.keyword || '').trim(),
)

const isLevelFourFilter = computed(
  () =>
    activeCatalogKey.value === 'surgery_procedure' &&
    filters.category === '手术' &&
    filters.level === '四级',
)

function statusLabel(status: CatalogOverrideStatus): string {
  switch (status) {
    case 'overridden':
      return '本院覆盖'
    case 'custom':
      return '本院新增'
    case 'disabled':
      return '已停用'
    default:
      return '内置基线'
  }
}

function levelClass(level: string): string {
  switch (level) {
    case '四级':
      return 'level-four'
    case '三级':
      return 'level-three'
    case '二级':
      return 'level-two'
    case '一级':
      return 'level-one'
    default:
      return ''
  }
}

function formatTime(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('zh-CN', { hour12: false })
}

function splitTerms(text: string): string[] {
  return text
    .split(/[|｜;；,，、\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

function applyRouteQuery(): boolean {
  if (!route) return false
  const rawCatalog = readQueryText(route.query?.catalog)
  const nextCatalog: QcReferenceCatalogKey = VALID_CATALOG_KEYS.has(rawCatalog)
    ? (rawCatalog as QcReferenceCatalogKey)
    : 'surgery_procedure'
  const nextInst = readQueryText(route.query?.institute_id) || undefined
  const nextKeyword = readQueryText(route.query?.keyword)
  const nextCategory = readQueryText(route.query?.category) || undefined
  const nextLevel = readQueryText(route.query?.level) || undefined
  const nextSource = readQueryText(route.query?.source) || undefined
  const nextPage = parsePositiveInt(route.query?.page, 1)
  const nextPageSize = parsePositiveInt(route.query?.pageSize, 20)

  const changed =
    nextCatalog !== activeCatalogKey.value ||
    nextInst !== selectedInstituteId.value ||
    nextKeyword !== filters.keyword ||
    nextCategory !== filters.category ||
    nextLevel !== filters.level ||
    nextSource !== filters.source ||
    nextPage !== filters.page ||
    nextPageSize !== filters.pageSize

  isApplyingRouteQuery = true
  activeCatalogKey.value = nextCatalog
  selectedInstituteId.value = nextInst
  filters.keyword = nextKeyword
  filters.category = nextCategory
  filters.level = nextLevel
  filters.source = nextSource
  filters.page = nextPage
  filters.pageSize = nextPageSize
  isApplyingRouteQuery = false
  return changed
}

function syncFiltersToRoute(): void {
  if (!route || !router || typeof router.replace !== 'function' || isApplyingRouteQuery) return
  const nextQuery: Record<string, unknown> = { ...(route.query || {}) }
  delete nextQuery.catalog
  delete nextQuery.institute_id
  delete nextQuery.keyword
  delete nextQuery.category
  delete nextQuery.level
  delete nextQuery.source
  delete nextQuery.page
  delete nextQuery.pageSize

  if (activeCatalogKey.value !== 'surgery_procedure') nextQuery.catalog = activeCatalogKey.value
  if (selectedInstituteId.value) nextQuery.institute_id = selectedInstituteId.value
  if (filters.keyword.trim()) nextQuery.keyword = filters.keyword.trim()
  if (filters.category) nextQuery.category = filters.category
  if (filters.level) nextQuery.level = filters.level
  if (filters.source) nextQuery.source = filters.source
  if (filters.page > 1) nextQuery.page = String(filters.page)
  if (filters.pageSize !== 20) nextQuery.pageSize = String(filters.pageSize)

  const keys = ['catalog', 'institute_id', 'keyword', 'category', 'level', 'source', 'page', 'pageSize']
  const same = keys.every(
    (key) => readQueryText(route.query?.[key]) === readQueryText(nextQuery[key]),
  )
  if (same) return
  void router.replace({ query: nextQuery as typeof route.query })
}

async function loadOverview(signal?: AbortSignal): Promise<void> {
  const result = await fetchReferenceCatalogSummaries(selectedInstituteId.value, {
    signal,
    skipErrorToast: true,
  })
  overview.value = result
  if (result.is_global_admin && !selectedInstituteId.value && result.available_institutes.length === 1) {
    selectedInstituteId.value = result.available_institutes[0]
  }
}

async function loadItems(signal?: AbortSignal): Promise<void> {
  const result = await fetchReferenceCatalogItems(
    activeCatalogKey.value,
    {
      instituteId: selectedInstituteId.value,
      keyword: filters.keyword,
      category: filters.category,
      effectiveLevel: filters.level,
      source: filters.source,
      page: filters.page,
      pageSize: filters.pageSize,
    },
    { signal, skipErrorToast: true },
  )
  pageData.value = result
}

async function reloadAll(): Promise<void> {
  const seq = ++requestSeq
  activeAbortController?.abort()
  const controller = new AbortController()
  activeAbortController = controller
  loading.value = true
  loadError.value = ''
  try {
    await loadOverview(controller.signal)
    if (seq !== requestSeq) return
    await loadItems(controller.signal)
  } catch (error) {
    if (seq !== requestSeq || isAbortError(error)) return
    const parsed = parseCatalogApiError(error, '质控资料目录加载失败，请稍后重试')
    loadError.value = parsed.message
  } finally {
    if (seq === requestSeq) {
      loading.value = false
    }
  }
}

async function reloadItemsOnly(): Promise<void> {
  const seq = ++requestSeq
  activeAbortController?.abort()
  const controller = new AbortController()
  activeAbortController = controller
  loading.value = true
  loadError.value = ''
  try {
    await loadItems(controller.signal)
  } catch (error) {
    if (seq !== requestSeq || isAbortError(error)) return
    const parsed = parseCatalogApiError(error, '质控资料目录加载失败，请稍后重试')
    loadError.value = parsed.message
  } finally {
    if (seq === requestSeq) {
      loading.value = false
    }
  }
}

function switchCatalog(key: QcReferenceCatalogKey): void {
  if (activeCatalogKey.value === key) return
  activeCatalogKey.value = key
  filters.keyword = ''
  filters.category = undefined
  filters.level = undefined
  filters.source = undefined
  filters.page = 1
  syncFiltersToRoute()
  void reloadItemsOnly()
}

function handleInstituteChange(): void {
  filters.page = 1
  syncFiltersToRoute()
  void reloadAll()
}

function applyFilters(): void {
  filters.page = 1
  syncFiltersToRoute()
  void reloadItemsOnly()
}

function resetFilters(): void {
  filters.keyword = ''
  filters.category = undefined
  filters.level = undefined
  filters.source = undefined
  filters.page = 1
  syncFiltersToRoute()
  void reloadItemsOnly()
}

function showAll(): void {
  resetFilters()
}

function showSurgeries(): void {
  filters.category = '手术'
  filters.level = undefined
  filters.source = undefined
  applyFilters()
}

function showLevelFour(): void {
  filters.category = '手术'
  filters.level = '四级'
  filters.source = undefined
  applyFilters()
}

function showOperations(): void {
  filters.category = 'operation'
  filters.level = undefined
  filters.source = undefined
  applyFilters()
}

function showModified(): void {
  filters.category = undefined
  filters.level = undefined
  filters.source = 'modified'
  applyFilters()
}

function filterBySource(source: string): void {
  filters.source = source
  applyFilters()
}

function handleTableChange(nextPagination: TablePaginationConfig): void {
  filters.page = nextPagination.current || 1
  filters.pageSize = nextPagination.pageSize || 20
  syncFiltersToRoute()
  void reloadItemsOnly()
}

function openCreateModal(): void {
  editMode.value = 'create'
  editingItem.value = null
  editError.value = ''
  editConflict.value = false
  editForm.code = ''
  editForm.name = ''
  editForm.category = activeCatalogKey.value === 'surgery_procedure' ? '手术' : ''
  editForm.effective_level = activeCatalogKey.value === 'surgery_procedure' ? '四级' : undefined
  editForm.aliasesText = ''
  editForm.excludeTermsText = ''
  editForm.note = ''
  editForm.change_reason = ''
  editModalOpen.value = true
}

function openEditModal(item: QcReferenceCatalogItem): void {
  editMode.value = 'edit'
  editingItem.value = item
  editError.value = ''
  editConflict.value = false
  editForm.code = item.code || ''
  editForm.name = item.name || ''
  editForm.category = item.category || (activeCatalogKey.value === 'surgery_procedure' ? '手术' : '')
  editForm.effective_level = item.effective_level || undefined
  editForm.aliasesText = (item.aliases || []).join(' | ')
  editForm.excludeTermsText = (item.exclude_terms || []).join(' | ')
  editForm.note = item.note || ''
  editForm.change_reason = ''
  editModalOpen.value = true
}

async function submitItemEdit(): Promise<void> {
  editError.value = ''
  editConflict.value = false
  if (requiresCodeField.value && !editForm.code.trim()) {
    editError.value = `请填写${codeFieldLabel.value}`
    return
  }
  if (!editForm.name.trim()) {
    editError.value = `请填写${nameFieldLabel.value}`
    return
  }
  if (activeCatalogKey.value === 'key_antimicrobial' && !editForm.category.trim()) {
    editError.value = '请填写药物类别'
    return
  }
  savingItem.value = true
  try {
    await upsertReferenceCatalogItem(activeCatalogKey.value, {
      institute_id: effectiveInstituteId.value || undefined,
      code: requiresCodeField.value ? editForm.code.trim() : undefined,
      name: editForm.name.trim(),
      category:
        activeCatalogKey.value === 'surgery_procedure' ||
        activeCatalogKey.value === 'key_antimicrobial'
          ? editForm.category.trim()
          : undefined,
      effective_level:
        activeCatalogKey.value === 'surgery_procedure'
          ? editForm.effective_level || ''
          : undefined,
      aliases: isDrugCatalog.value ? splitTerms(editForm.aliasesText) : [],
      exclude_terms: isDrugCatalog.value ? splitTerms(editForm.excludeTermsText) : [],
      note: editForm.note.trim(),
      expected_revision: pageData.value?.revision,
      change_reason: editForm.change_reason.trim(),
    })
    message.success('目录条目已保存，仅对新发起质控任务生效')
    editModalOpen.value = false
    await reloadAll()
  } catch (error) {
    const parsed = parseCatalogApiError(error, '保存目录条目失败')
    editError.value = parsed.message
    editConflict.value = parsed.status === 409 || parsed.code === 'catalog_revision_conflict'
  } finally {
    savingItem.value = false
  }
}

async function refreshAfterConflict(): Promise<void> {
  editModalOpen.value = false
  await reloadAll()
}

async function handleItemStatusAction(
  item: QcReferenceCatalogItem,
  action: 'disable' | 'restore' | 'delete_custom',
): Promise<void> {
  try {
    await updateReferenceCatalogItemStatus(activeCatalogKey.value, {
      institute_id: effectiveInstituteId.value || undefined,
      item_key: item.key,
      action,
      expected_revision: pageData.value?.revision,
    })
    const successText =
      action === 'disable'
        ? `已停用“${item.name}”`
        : action === 'restore'
          ? `已将“${item.name}”还原为内置默认`
          : `已删除自定义条目“${item.name}”`
    message.success(successText)
    await reloadAll()
  } catch (error) {
    const parsed = parseCatalogApiError(error, '更新条目状态失败')
    message.error(parsed.message)
    if (parsed.status === 409) {
      await reloadAll()
    }
  }
}

function openImportModal(): void {
  importMode.value = 'merge'
  importFile.value = null
  importReason.value = ''
  importError.value = ''
  importRowErrors.value = []
  if (fileInputRef.value) {
    fileInputRef.value.value = ''
  }
  importModalOpen.value = true
}

function handleFilePicked(event: Event): void {
  const input = event.target as HTMLInputElement
  importFile.value = input.files?.[0] || null
  importError.value = ''
  importRowErrors.value = []
}

async function submitCsvImport(): Promise<void> {
  if (!importFile.value) {
    importError.value = '请先选择要导入的 CSV 文件'
    return
  }
  importingCsv.value = true
  importError.value = ''
  importRowErrors.value = []
  try {
    const result = await importReferenceCatalogCsv(activeCatalogKey.value, {
      file: importFile.value,
      mode: importMode.value,
      instituteId: effectiveInstituteId.value || undefined,
      expectedRevision: pageData.value?.revision,
      changeReason: importReason.value.trim(),
    })
    message.success(
      `CSV 导入成功：共 ${result.imported_rows ?? 0} 行（新增 ${result.added ?? 0}，更新 ${result.updated ?? 0}，停用 ${result.disabled ?? 0}）`,
    )
    importModalOpen.value = false
    await reloadAll()
  } catch (error) {
    const parsed = parseCatalogApiError(error, 'CSV 导入失败')
    importError.value = parsed.message
    importRowErrors.value = parsed.errors
  } finally {
    importingCsv.value = false
  }
}

function openResetModal(): void {
  resetReason.value = ''
  resetError.value = ''
  resetModalOpen.value = true
}

async function submitCatalogReset(): Promise<void> {
  resettingCatalog.value = true
  resetError.value = ''
  try {
    await resetReferenceCatalog(activeCatalogKey.value, {
      institute_id: effectiveInstituteId.value || undefined,
      expected_revision: pageData.value?.revision,
      change_reason: resetReason.value.trim(),
    })
    message.success('已恢复内置默认基线，仅对新发起质控任务生效')
    resetModalOpen.value = false
    await reloadAll()
  } catch (error) {
    const parsed = parseCatalogApiError(error, '恢复默认失败')
    resetError.value = parsed.message
  } finally {
    resettingCatalog.value = false
  }
}

async function handleDownloadTemplate(): Promise<void> {
  downloadingTemplate.value = true
  try {
    const { blob, filename } = await downloadReferenceCatalogTemplate(
      activeCatalogKey.value,
      effectiveInstituteId.value || undefined,
    )
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
  } catch (error) {
    const parsed = parseCatalogApiError(error, '下载模板失败')
    message.error(parsed.message)
  } finally {
    downloadingTemplate.value = false
  }
}

onMounted(() => {
  applyRouteQuery()
  void reloadAll()
})

if (route) {
  watch(
    () => route.query,
    () => {
      if (applyRouteQuery()) {
        void reloadAll()
      }
    },
  )
}

onBeforeUnmount(() => {
  activeAbortController?.abort()
})
</script>

<style scoped>
.catalog-page {
  min-height: 100%;
  padding: 20px 24px 36px;
}

.catalog-page-inner {
  width: 100%;
  max-width: 100%;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.catalog-page-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.catalog-title-block p {
  margin: 6px 0 0;
  color: var(--mq-text-secondary);
  font-size: 13.5px;
}

.catalog-page-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.institute-picker {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.institute-label {
  font-size: 12.5px;
  color: var(--mq-text-secondary);
  white-space: nowrap;
}

.institute-select {
  min-width: 210px;
}

.institute-pill {
  padding: 5px 12px;
  border-radius: 999px;
  background: var(--mq-glass-bg, rgba(255, 255, 255, 0.72));
  border: 1px solid var(--mq-border-subtle, rgba(0, 0, 0, 0.08));
  color: var(--mq-text-secondary);
  font-size: 12.5px;
}

.catalog-version {
  padding: 5px 12px;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.08);
  color: var(--mq-brand, #0071e3);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  font-weight: 600;
}

.catalog-version.is-error {
  background: rgba(217, 48, 37, 0.1);
  color: #b3261e;
}

.catalog-tabs {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.catalog-tab {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  padding: 12px 16px;
  border-radius: 14px;
  border: 1px solid var(--mq-border-subtle, rgba(15, 23, 42, 0.1));
  background: var(--mq-glass-bg, rgba(255, 255, 255, 0.72));
  color: var(--mq-text-primary);
  cursor: pointer;
  text-align: left;
  transition: border-color 0.16s ease, box-shadow 0.16s ease, background-color 0.16s ease;
}

.catalog-tab:hover {
  border-color: rgba(0, 113, 227, 0.45);
}

.catalog-tab.active {
  border-color: var(--mq-brand, #0071e3);
  background: rgba(0, 113, 227, 0.08);
  box-shadow: 0 2px 10px rgba(0, 113, 227, 0.12);
}

.catalog-tab-title {
  font-size: 14.5px;
  font-weight: 600;
  color: var(--mq-text-primary);
}

.catalog-tab-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--mq-text-tertiary);
}

.catalog-tab-badge {
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.14);
  color: var(--mq-brand, #0071e3);
  font-weight: 600;
}

.catalog-workbench {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 18px;
  border-radius: 18px;
  background: var(--mq-glass-bg, rgba(255, 255, 255, 0.78));
  border: 1px solid var(--mq-border-subtle, rgba(15, 23, 42, 0.08));
}

.notice-strip {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-radius: 12px;
  font-size: 13px;
}

.notice-strip.is-info {
  background: rgba(0, 113, 227, 0.08);
  color: var(--mq-text-primary);
}

.policy-strip {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 12px;
  background: rgba(15, 23, 42, 0.03);
  color: var(--mq-text-secondary);
}

.policy-body {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.policy-headline {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.policy-headline strong {
  color: var(--mq-text-primary);
  font-size: 13.5px;
}

.rule-chip {
  padding: 1px 8px;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.1);
  color: var(--mq-brand, #0071e3);
  font-size: 11.5px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.policy-text {
  margin: 0;
  font-size: 13px;
  color: var(--mq-text-secondary);
}

.policy-effective-note {
  margin: 0;
  font-size: 12px;
  color: var(--mq-text-tertiary);
}

.summary-strip {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
}

.summary-item {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  padding: 11px 14px;
  border-radius: 12px;
  border: 1px solid var(--mq-border-subtle, rgba(15, 23, 42, 0.08));
  background: var(--mq-bg-surface, #ffffff);
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.summary-item span {
  font-size: 12.5px;
  color: var(--mq-text-secondary);
}

.summary-item strong {
  font-size: 18px;
  font-weight: 700;
  color: var(--mq-text-primary);
}

.summary-item.active {
  border-color: var(--mq-brand, #0071e3);
  background: rgba(0, 113, 227, 0.06);
}

.filter-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.catalog-search {
  flex: 1 1 240px;
  min-width: 200px;
}

.catalog-select {
  width: 156px;
}

.level-select {
  width: 124px;
}

.source-select {
  width: 148px;
}

.filter-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.filter-bar :deep(.ant-btn) {
  border-radius: 999px;
}

.catalog-table-wrap {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.catalog-error-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(217, 48, 37, 0.08);
  color: #b3261e;
  font-size: 13px;
}

.catalog-table-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  font-size: 12.5px;
  color: var(--mq-text-tertiary);
}

.catalog-identity {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.catalog-identity.is-disabled {
  opacity: 0.6;
  text-decoration: line-through;
}

.catalog-identity code {
  padding: 2px 7px;
  border-radius: 6px;
  background: rgba(15, 23, 42, 0.06);
  color: var(--mq-text-primary);
  font-size: 12px;
  white-space: nowrap;
}

.identity-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.identity-text strong {
  color: var(--mq-text-primary);
  font-weight: 600;
}

.item-note {
  font-size: 12px;
  color: var(--mq-text-tertiary);
}

.category-label {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  background: rgba(15, 23, 42, 0.06);
  color: var(--mq-text-secondary);
}

.category-label.surgery {
  background: rgba(0, 113, 227, 0.1);
  color: var(--mq-brand, #0071e3);
}

.level-label {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
}

.level-four {
  background: rgba(217, 48, 37, 0.12);
  color: #b3261e;
}

.level-three {
  background: rgba(234, 88, 12, 0.12);
  color: #c2410c;
}

.level-two {
  background: rgba(0, 113, 227, 0.1);
  color: var(--mq-brand, #0071e3);
}

.level-one {
  background: rgba(16, 185, 129, 0.12);
  color: #047857;
}

.muted-value {
  color: var(--mq-text-tertiary);
  font-size: 12.5px;
}

.matching-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.matching-row {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 12.5px;
}

.matching-label {
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(0, 113, 227, 0.1);
  color: var(--mq-brand, #0071e3);
  font-size: 11px;
  white-space: nowrap;
}

.matching-row.is-exclude .matching-label {
  background: rgba(217, 48, 37, 0.1);
  color: #b3261e;
}

.matching-values {
  color: var(--mq-text-secondary);
  word-break: break-word;
}

.status-pill {
  display: inline-block;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
}

.status-pill.is-baseline {
  background: rgba(15, 23, 42, 0.06);
  color: var(--mq-text-secondary);
}

.status-pill.is-overridden {
  background: rgba(0, 113, 227, 0.12);
  color: var(--mq-brand, #0071e3);
}

.status-pill.is-custom {
  background: rgba(16, 185, 129, 0.14);
  color: #047857;
}

.status-pill.is-disabled {
  background: rgba(217, 48, 37, 0.12);
  color: #b3261e;
}

.row-actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-wrap: wrap;
}

.modal-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.modal-error-alert {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 10px;
  background: rgba(217, 48, 37, 0.08);
  color: #b3261e;
  font-size: 13px;
}

.form-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.form-row-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.form-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--mq-text-primary);
}

.form-label.required::after {
  content: ' *';
  color: #b3261e;
}

.import-tip-box {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 10px;
  background: rgba(0, 113, 227, 0.06);
  font-size: 12.5px;
  color: var(--mq-text-secondary);
}

.import-tip-box p {
  margin: 0;
}

.native-file-input {
  font-size: 13px;
}

.picked-file-name {
  font-size: 12.5px;
  color: var(--mq-text-secondary);
}

.import-error-list {
  margin: 6px 0 0;
  padding-left: 18px;
  max-height: 180px;
  overflow-y: auto;
  font-size: 12.5px;
}

.reset-warning {
  margin: 0;
  color: var(--mq-text-primary);
  font-size: 14px;
}

@media (max-width: 1360px) {
  .catalog-tabs {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .summary-strip {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 768px) {
  .catalog-tabs,
  .summary-strip,
  .form-row-2 {
    grid-template-columns: 1fr;
  }
}
</style>
