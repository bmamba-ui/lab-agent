<script setup>
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import request from '@/utils/request'

// 顶部标签页：reservations（预约审核） | coordinations（资源协调申请）
const activeTab = ref('reservations')

// ---------- 预约审核状态 ----------
const reservations = ref([])
const page = ref(1)
const pageSize = ref(10)
const total = ref(0)
const loading = ref(false)
const reviewingId = ref(null)
// 默认先显示待审核；空字符串表示全部状态，数字 0 也必须传给后端。
const filters = reactive({ keywords: '', status: 0 })
const statusText = { 0: '待审核', 1: '已通过', 2: '已拒绝', 3: '已取消' }
let latestRequest = 0

// 预约审核意见弹窗
const reviewDialog = reactive({
  visible: false,
  reservation: null,
  status: 1,
  remark: '',
  submitting: false
})

// ---------- 资源协调申请状态 ----------
const coordinations = ref([])
const coordPage = ref(1)
const coordPageSize = ref(10)
const coordTotal = ref(0)
const pendingCoordCount = ref(0)
const coordLoading = ref(false)
const handlingCoordId = ref(null)
const coordFilters = reactive({ keywords: '', status: 0 })
const coordStatusText = { 0: '待处理', 1: '已同意', 2: '已拒绝', 3: '已撤回' }
const coordTypeText = {
  equipment_swap: '故障换机',
  time_coordination: '时段协调',
  special_permission: '特殊权限',
  other: '其他协调'
}
let latestCoordRequest = 0

// 协调申请处理弹窗
const coordDialog = reactive({
  visible: false,
  item: null,
  status: 1,
  adminReply: '',
  submitting: false
})

async function loadReservations() {
  const requestId = ++latestRequest
  loading.value = true
  const params = {
    page: page.value,
    page_size: pageSize.value,
    keywords: filters.keywords.trim()
  }
  if (filters.status !== '') params.status = filters.status

  try {
    const result = await request.get('/api/reservation/list', { params })
    if (requestId !== latestRequest) return

    total.value = result.data.total
    const lastPage = Math.max(1, Math.ceil(total.value / pageSize.value))
    if (page.value > lastPage) {
      page.value = lastPage
      return
    }
    reservations.value = result.data.list
  } catch (error) {
    if (requestId === latestRequest) ElMessage.error(error.message)
  } finally {
    if (requestId === latestRequest) loading.value = false
  }
}

async function handleSearch() {
  if (page.value !== 1) {
    page.value = 1
  } else {
    await loadReservations()
  }
}

function resetFilters() {
  filters.keywords = ''
  filters.status = 0
  handleSearch()
}

function openReviewDialog(reservation, status) {
  if (reviewingId.value !== null || reservation.status !== 0) return
  reviewDialog.reservation = reservation
  reviewDialog.status = status
  reviewDialog.remark = ''
  reviewDialog.visible = true
}

async function submitReview() {
  const reservation = reviewDialog.reservation
  if (!reservation || reviewDialog.submitting) return
  reviewDialog.submitting = true
  reviewingId.value = reservation.id
  try {
    const payload = { status: reviewDialog.status }
    const cleanRemark = reviewDialog.remark.trim()
    if (cleanRemark) payload.review_remark = cleanRemark

    const result = await request.put(`/api/reservation/${reservation.id}/review`, payload)
    ElMessage.success(result.message)
    reviewDialog.visible = false
    await loadReservations()
  } catch (error) {
    ElMessage.error(error.message || '审核失败')
  } finally {
    reviewDialog.submitting = false
    reviewingId.value = null
  }
}

async function loadPendingCoordCount() {
  try {
    const res = await request.get('/api/reservation/coordination/list', {
      params: { status: 0, page: 1, page_size: 1 }
    })
    pendingCoordCount.value = res.data.total || 0
  } catch {
    // 徽标计数失败不影响主页面
  }
}

async function loadCoordinations() {
  const requestId = ++latestCoordRequest
  coordLoading.value = true
  const params = {
    page: coordPage.value,
    page_size: coordPageSize.value,
    keywords: coordFilters.keywords.trim()
  }
  if (coordFilters.status !== '') params.status = coordFilters.status

  try {
    const result = await request.get('/api/reservation/coordination/list', { params })
    if (requestId !== latestCoordRequest) return

    coordTotal.value = result.data.total
    if (coordFilters.status === 0 && !coordFilters.keywords.trim()) {
      pendingCoordCount.value = result.data.total || 0
    }
    const lastPage = Math.max(1, Math.ceil(coordTotal.value / coordPageSize.value))
    if (coordPage.value > lastPage) {
      coordPage.value = lastPage
      return
    }
    coordinations.value = result.data.list
  } catch (error) {
    if (requestId === latestCoordRequest) ElMessage.error(error.message)
  } finally {
    if (requestId === latestCoordRequest) coordLoading.value = false
  }
}

async function handleCoordSearch() {
  if (coordPage.value !== 1) {
    coordPage.value = 1
  } else {
    await loadCoordinations()
  }
}

function resetCoordFilters() {
  coordFilters.keywords = ''
  coordFilters.status = 0
  handleCoordSearch()
}

function openCoordDialog(item, status) {
  if (handlingCoordId.value !== null || item.status !== 0) return
  coordDialog.item = item
  coordDialog.status = status
  coordDialog.adminReply = ''
  coordDialog.visible = true
}

async function submitCoordHandle() {
  const item = coordDialog.item
  if (!item || coordDialog.submitting) return
  coordDialog.submitting = true
  handlingCoordId.value = item.id
  try {
    const payload = { status: coordDialog.status }
    const cleanReply = coordDialog.adminReply.trim()
    if (cleanReply) payload.admin_reply = cleanReply

    const result = await request.put(`/api/reservation/coordination/${item.id}/handle`, payload)
    ElMessage.success(result.message)
    coordDialog.visible = false
    await Promise.all([loadCoordinations(), loadPendingCoordCount()])
  } catch (error) {
    ElMessage.error(error.message || '处理协调申请失败')
  } finally {
    coordDialog.submitting = false
    handlingCoordId.value = null
  }
}

function switchTab(tab) {
  activeTab.value = tab
  if (tab === 'coordinations') {
    loadCoordinations()
  } else {
    loadReservations()
  }
}

watch([page, pageSize], loadReservations)
watch([coordPage, coordPageSize], loadCoordinations)
onMounted(() => {
  loadReservations()
  loadPendingCoordCount()
})
</script>

<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">RESERVATION MANAGEMENT</span>
        <h1>预约与协调管理</h1>
        <p>审核实验室与设备预约、填写审核意见，并处理学生提交的资源协调与特殊权限申请。</p>
      </div>
    </div>

    <div class="manage-tabs">
      <button
        type="button"
        class="tab-button"
        :class="{ active: activeTab === 'reservations' }"
        @click="switchTab('reservations')"
      >
        预约审核
      </button>
      <button
        type="button"
        class="tab-button"
        :class="{ active: activeTab === 'coordinations' }"
        @click="switchTab('coordinations')"
      >
        资源协调申请
        <span v-if="pendingCoordCount > 0" class="tab-badge">{{ pendingCoordCount }}</span>
      </button>
    </div>

    <!-- Tab 1: 预约审核 -->
    <div v-show="activeTab === 'reservations'" class="surface-card reservation-card">
      <div class="reservation-filters">
        <el-input
          v-model="filters.keywords"
          class="keyword-input"
          placeholder="搜索账号、姓名、实验室或设备"
          maxlength="100"
          clearable
          :disabled="reviewingId !== null"
          @keyup.enter="handleSearch"
          @clear="handleSearch"
        />
        <el-select
          v-model="filters.status"
          class="status-select"
          placeholder="全部状态"
          aria-label="预约状态"
          :disabled="reviewingId !== null"
          @change="handleSearch"
        >
          <el-option label="全部状态" value="" />
          <el-option
            v-for="(label, value) in statusText"
            :key="value"
            :label="label"
            :value="Number(value)"
          />
        </el-select>
        <button
          type="button"
          class="primary-button"
          :disabled="reviewingId !== null"
          @click="handleSearch"
        >
          搜索
        </button>
        <button
          type="button"
          class="secondary-button"
          :disabled="reviewingId !== null"
          @click="resetFilters"
        >
          重置
        </button>
      </div>

      <p class="result-count">共 {{ total }} 条符合条件的预约</p>

      <el-table
        v-loading="loading"
        :data="reservations"
        row-key="id"
        empty-text="暂无符合条件的预约"
      >
        <el-table-column prop="id" label="编号" width="76" />
        <el-table-column label="预约人" min-width="140">
          <template #default="{ row }">
            <div class="applicant-name">{{ row.user_name || row.username }}</div>
            <div class="applicant-account">{{ row.username }}</div>
          </template>
        </el-table-column>
        <el-table-column prop="lab_name" label="实验室" min-width="150" show-overflow-tooltip />
        <el-table-column label="设备" min-width="140" show-overflow-tooltip>
          <template #default="{ row }">{{ row.equipment_name || '仅预约实验室' }}</template>
        </el-table-column>
        <el-table-column prop="date" label="预约日期" width="120" />
        <el-table-column label="预约时段" width="136">
          <template #default="{ row }">{{ row.start_time }}～{{ row.end_time }}</template>
        </el-table-column>
        <el-table-column label="状态" width="96">
          <template #default="{ row }">
            <span class="review-status" :class="`status-${row.status}`">
              {{ statusText[row.status] }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="remark" label="预约备注" min-width="150" show-overflow-tooltip />
        <el-table-column label="审核意见" min-width="150" show-overflow-tooltip>
          <template #default="{ row }">{{ row.review_remark || '—' }}</template>
        </el-table-column>
        <el-table-column label="审核操作" width="164" fixed="right">
          <template #default="{ row }">
            <span v-if="reviewingId === row.id" class="processed-text">正在处理…</span>
            <div v-else-if="row.status === 0" class="review-actions">
              <button
                type="button"
                class="primary-button"
                :disabled="reviewingId !== null"
                @click="openReviewDialog(row, 1)"
              >
                通过
              </button>
              <button
                type="button"
                class="secondary-button reject-button"
                :disabled="reviewingId !== null"
                @click="openReviewDialog(row, 2)"
              >
                拒绝
              </button>
            </div>
            <span v-else class="processed-text">已处理</span>
          </template>
        </el-table-column>
      </el-table>

      <div class="reservation-pagination">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="[5, 10, 20, 50]"
          :total="total"
          :disabled="reviewingId !== null"
          layout="total, sizes, prev, pager, next"
          background
          @size-change="page = 1"
        />
      </div>
    </div>

    <!-- Tab 2: 资源协调申请 -->
    <div v-show="activeTab === 'coordinations'" class="surface-card reservation-card">
      <div class="reservation-filters">
        <el-input
          v-model="coordFilters.keywords"
          class="keyword-input"
          placeholder="搜索申请人、协调标题或原因"
          maxlength="100"
          clearable
          :disabled="handlingCoordId !== null"
          @keyup.enter="handleCoordSearch"
          @clear="handleCoordSearch"
        />
        <el-select
          v-model="coordFilters.status"
          class="status-select"
          placeholder="全部状态"
          aria-label="协调申请状态"
          :disabled="handlingCoordId !== null"
          @change="handleCoordSearch"
        >
          <el-option label="全部状态" value="" />
          <el-option
            v-for="(label, value) in coordStatusText"
            :key="value"
            :label="label"
            :value="Number(value)"
          />
        </el-select>
        <button
          type="button"
          class="primary-button"
          :disabled="handlingCoordId !== null"
          @click="handleCoordSearch"
        >
          搜索
        </button>
        <button
          type="button"
          class="secondary-button"
          :disabled="handlingCoordId !== null"
          @click="resetCoordFilters"
        >
          重置
        </button>
      </div>

      <p class="result-count">共 {{ coordTotal }} 条符合条件的资源协调申请</p>

      <el-table
        v-loading="coordLoading"
        :data="coordinations"
        row-key="id"
        empty-text="暂无符合条件的资源协调申请"
      >
        <el-table-column prop="id" label="编号" width="76" />
        <el-table-column label="申请人" min-width="135">
          <template #default="{ row }">
            <div class="applicant-name">{{ row.user_name || row.username }}</div>
            <div class="applicant-account">{{ row.username }}</div>
          </template>
        </el-table-column>
        <el-table-column label="申请类型" width="110">
          <template #default="{ row }">
            <span class="coord-type-tag">
              {{ row.request_type_name || coordTypeText[row.request_type] || row.request_type }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="申请内容" min-width="240">
          <template #default="{ row }">
            <div class="applicant-name">{{ row.title }}</div>
            <div class="coord-detail">{{ row.reason }}</div>
            <div v-if="row.desired_change" class="coord-desired">
              期望方案：{{ row.desired_change }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="关联预约" min-width="180">
          <template #default="{ row }">
            <div v-if="row.reservation_summary">
              <div class="applicant-name">
                #{{ row.reservation_summary.id }} {{ row.reservation_summary.lab_name }}
              </div>
              <div class="applicant-account">
                {{ row.reservation_summary.date }} {{ row.reservation_summary.start_time }}～{{
                  row.reservation_summary.end_time
                }}
              </div>
            </div>
            <span v-else class="processed-text">无关联预约</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="96">
          <template #default="{ row }">
            <span class="review-status" :class="`status-${row.status}`">
              {{ row.status_name || coordStatusText[row.status] }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="管理员回复" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">{{ row.admin_reply || '—' }}</template>
        </el-table-column>
        <el-table-column label="处理操作" width="164" fixed="right">
          <template #default="{ row }">
            <span v-if="handlingCoordId === row.id" class="processed-text">正在处理…</span>
            <div v-else-if="row.status === 0" class="review-actions">
              <button
                type="button"
                class="primary-button"
                :disabled="handlingCoordId !== null"
                @click="openCoordDialog(row, 1)"
              >
                同意
              </button>
              <button
                type="button"
                class="secondary-button reject-button"
                :disabled="handlingCoordId !== null"
                @click="openCoordDialog(row, 2)"
              >
                拒绝
              </button>
            </div>
            <span v-else class="processed-text">已处理</span>
          </template>
        </el-table-column>
      </el-table>

      <div class="reservation-pagination">
        <el-pagination
          v-model:current-page="coordPage"
          v-model:page-size="coordPageSize"
          :page-sizes="[5, 10, 20, 50]"
          :total="coordTotal"
          :disabled="handlingCoordId !== null"
          layout="total, sizes, prev, pager, next"
          background
          @size-change="coordPage = 1"
        />
      </div>
    </div>

    <!-- 预约审核弹窗（支持填写审核意见 review_remark） -->
    <el-dialog
      v-model="reviewDialog.visible"
      :title="reviewDialog.status === 1 ? '通过预约审核' : '拒绝预约审核'"
      width="480px"
      :close-on-click-modal="false"
    >
      <div v-if="reviewDialog.reservation" class="dialog-summary">
        <p>
          <strong>申请人：</strong>
          {{ reviewDialog.reservation.user_name || reviewDialog.reservation.username }}
        </p>
        <p>
          <strong>资源：</strong>
          {{ reviewDialog.reservation.lab_name }}
          {{
            reviewDialog.reservation.equipment_name
              ? ` · ${reviewDialog.reservation.equipment_name}`
              : '（仅预约实验室）'
          }}
        </p>
        <p>
          <strong>时段：</strong>
          {{ reviewDialog.reservation.date }} {{ reviewDialog.reservation.start_time }}～{{
            reviewDialog.reservation.end_time
          }}
        </p>
      </div>
      <div class="dialog-field">
        <label class="field-label">
          审核意见（{{ reviewDialog.status === 2 ? '建议填写拒绝原因' : '可选' }}）
        </label>
        <el-input
          v-model="reviewDialog.remark"
          type="textarea"
          :rows="3"
          maxlength="500"
          show-word-limit
          :placeholder="
            reviewDialog.status === 1
              ? '例如：同意使用，请按时到场并遵守安全规范'
              : '例如：该时段临时安排设备维护，请改期或调整实验室'
          "
        />
      </div>
      <template #footer>
        <button
          type="button"
          class="secondary-button"
          :disabled="reviewDialog.submitting"
          @click="reviewDialog.visible = false"
        >
          取消
        </button>
        <button
          type="button"
          class="primary-button"
          :class="{ 'danger-confirm': reviewDialog.status === 2 }"
          :disabled="reviewDialog.submitting"
          @click="submitReview"
        >
          {{
            reviewDialog.submitting
              ? '提交中…'
              : reviewDialog.status === 1
                ? '确认通过'
                : '确认拒绝'
          }}
        </button>
      </template>
    </el-dialog>

    <!-- 协调申请处理弹窗（填写 admin_reply 并通过 Outbox 通知用户） -->
    <el-dialog
      v-model="coordDialog.visible"
      :title="coordDialog.status === 1 ? '同意资源协调申请' : '拒绝资源协调申请'"
      width="500px"
      :close-on-click-modal="false"
    >
      <div v-if="coordDialog.item" class="dialog-summary">
        <p>
          <strong>申请人：</strong>
          {{ coordDialog.item.user_name || coordDialog.item.username }}
        </p>
        <p>
          <strong>类型与标题：</strong>
          [{{ coordDialog.item.request_type_name || coordTypeText[coordDialog.item.request_type] }}]
          {{ coordDialog.item.title }}
        </p>
        <p><strong>申请说明：</strong>{{ coordDialog.item.reason }}</p>
        <p v-if="coordDialog.item.desired_change">
          <strong>期望方案：</strong>{{ coordDialog.item.desired_change }}
        </p>
      </div>
      <div class="dialog-field">
        <label class="field-label">管理员处理意见（将自动发送站内通知给申请人）</label>
        <el-input
          v-model="coordDialog.adminReply"
          type="textarea"
          :rows="3"
          maxlength="500"
          show-word-limit
          :placeholder="
            coordDialog.status === 1
              ? '例如：已为您协调至同类备用设备，请于预约前联系值班老师领取'
              : '例如：当前暂无可调配备用设备，建议改期至下周二下午'
          "
        />
      </div>
      <template #footer>
        <button
          type="button"
          class="secondary-button"
          :disabled="coordDialog.submitting"
          @click="coordDialog.visible = false"
        >
          取消
        </button>
        <button
          type="button"
          class="primary-button"
          :class="{ 'danger-confirm': coordDialog.status === 2 }"
          :disabled="coordDialog.submitting"
          @click="submitCoordHandle"
        >
          {{
            coordDialog.submitting
              ? '提交中…'
              : coordDialog.status === 1
                ? '确认同意'
                : '确认拒绝'
          }}
        </button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.manage-tabs {
  display: inline-flex;
  gap: 4px;
  padding: 4px;
  border-radius: 10px;
  background: #f1eee8;
  border: 1px solid #e6e1d7;
  margin-bottom: 16px;
}
.tab-button {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 7px 14px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: transparent;
  color: #57534e;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.14s ease;
}
.tab-button:hover {
  color: #1c1917;
}
.tab-button.active {
  background: #ffffff;
  border-color: #e4dfd6;
  color: #1c1917;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(28, 25, 23, 0.05);
}
.tab-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: 999px;
  background: #dc2626;
  color: #ffffff;
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.reservation-card {
  padding: 22px;
}
.reservation-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.keyword-input {
  width: 300px;
  max-width: 100%;
}
.status-select {
  width: 140px;
}
.result-count,
.applicant-account,
.processed-text {
  color: #8a8a93;
  font-size: 12.5px;
}
.result-count {
  margin: 16px 0 10px;
}
.applicant-name {
  color: #111113;
  font-weight: 600;
}
.coord-type-tag {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 6px;
  background: #f3f1ec;
  border: 1px solid #e7e2d8;
  color: #2c2925;
  font-size: 12px;
  font-weight: 500;
}
.coord-detail {
  color: #57534e;
  font-size: 12.5px;
  margin-top: 2px;
}
.coord-desired {
  color: #a64d2e;
  font-size: 12px;
  margin-top: 3px;
}
.review-status {
  display: inline-block;
  border-radius: 999px;
  padding: 2px 9px;
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  border: 1px solid transparent;
}
.status-0 {
  color: #b45309;
  background: #fffbeb;
  border-color: #fef3c7;
}
.status-1 {
  color: #067647;
  background: #ecfdf5;
  border-color: #d1fae5;
}
.status-2 {
  color: #b91c1c;
  background: #fef2f2;
  border-color: #fee2e2;
}
.status-3 {
  color: #71717a;
  background: #f4f4f5;
  border-color: #e4e4e7;
}
.review-actions {
  display: flex;
  gap: 6px;
}
.review-actions button {
  min-height: 30px;
  padding: 4px 11px;
  font-size: 12.5px;
}
.reject-button {
  color: #b91c1c;
}
.dialog-summary {
  background: #fafafa;
  border: 1px solid #ececef;
  border-radius: 9px;
  padding: 12px 14px;
  margin-bottom: 14px;
  font-size: 13px;
  color: #3f3f46;
  line-height: 1.6;
}
.dialog-summary p {
  margin: 2px 0;
}
.dialog-field {
  margin-top: 8px;
}
.field-label {
  display: block;
  font-size: 13px;
  font-weight: 500;
  color: #27272a;
  margin-bottom: 6px;
}
.danger-confirm {
  background: #b91c1c;
  border-color: #b91c1c;
}
.danger-confirm:hover:not(:disabled) {
  background: #991b1b;
}
.reservation-pagination {
  margin-top: 20px;
  overflow-x: auto;
}
@media (max-width: 600px) {
  .reservation-card {
    padding: 16px;
  }
  .keyword-input {
    width: 100%;
  }
}
</style>
