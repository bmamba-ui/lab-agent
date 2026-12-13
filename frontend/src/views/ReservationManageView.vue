<script setup>
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import request from '@/utils/request'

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
    // 快速切换筛选或页码时，只使用最后一次请求的结果。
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

async function reviewReservation(reservation, status) {
  if (reviewingId.value !== null || reservation.status !== 0) return
  reviewingId.value = reservation.id
  const action = status === 1 ? '通过' : '拒绝'

  try {
    await ElMessageBox.confirm(
      `确定${action}${reservation.user_name || reservation.username}在 ${reservation.date} ` +
        `${reservation.start_time}～${reservation.end_time} 对“${reservation.lab_name}”` +
        `${reservation.equipment_name ? `内设备“${reservation.equipment_name}”` : ''}的预约吗？`,
      `${action}预约`,
      {
        confirmButtonText: `确认${action}`,
        cancelButtonText: '取消',
        type: 'warning'
      }
    )

    const result = await request.put(`/api/reservation/${reservation.id}/review`, { status })
    ElMessage.success(result.message)
    await loadReservations()
  } catch (error) {
    if (error === 'cancel' || error === 'close') return
    ElMessage.error(error.message || '审核失败')
  } finally {
    reviewingId.value = null
  }
}

// 页码、每页条数变化时重新查询；同步变化会合并为一次查询。
watch([page, pageSize], loadReservations)
onMounted(loadReservations)
</script>

<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">RESERVATION MANAGEMENT</span>
        <h1>预约管理</h1>
        <p>查看用户提交的实验室与设备预约，处理待审核申请。</p>
      </div>
    </div>

    <div class="surface-card reservation-card">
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
        <el-table-column prop="id" label="编号" width="80" />
        <el-table-column label="预约人" min-width="150">
          <template #default="{ row }">
            <div class="applicant-name">{{ row.user_name || row.username }}</div>
            <div class="applicant-account">{{ row.username }}</div>
          </template>
        </el-table-column>
        <el-table-column prop="lab_name" label="实验室" min-width="160" show-overflow-tooltip />
        <el-table-column label="设备" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">{{ row.equipment_name || '仅预约实验室' }}</template>
        </el-table-column>
        <el-table-column prop="date" label="预约日期" width="125" />
        <el-table-column label="预约时段" width="145">
          <template #default="{ row }">{{ row.start_time }}～{{ row.end_time }}</template>
        </el-table-column>
        <el-table-column label="状态" width="105">
          <template #default="{ row }">
            <span class="review-status" :class="`status-${row.status}`">
              {{ statusText[row.status] }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="remark" label="预约备注" min-width="180" show-overflow-tooltip />
        <el-table-column label="审核操作" width="170" fixed="right">
          <template #default="{ row }">
            <span v-if="reviewingId === row.id" class="processed-text">正在处理…</span>
            <div v-else-if="row.status === 0" class="review-actions">
              <button
                type="button"
                class="primary-button"
                :disabled="reviewingId !== null"
                @click="reviewReservation(row, 1)"
              >
                通过
              </button>
              <button
                type="button"
                class="secondary-button reject-button"
                :disabled="reviewingId !== null"
                @click="reviewReservation(row, 2)"
              >
                拒绝
              </button>
            </div>
            <span v-else class="processed-text">无需审核</span>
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
  </div>
</template>

<style scoped>
.reservation-card {
  padding: 24px;
}
.reservation-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}
.keyword-input {
  width: 320px;
  max-width: 100%;
}
.status-select {
  width: 150px;
}
.result-count,
.applicant-account,
.processed-text {
  color: #8795ae;
  font-size: 13px;
}
.result-count {
  margin: 20px 0 12px;
}
.applicant-name {
  color: #243451;
  font-weight: 600;
}
.review-status {
  display: inline-block;
  border-radius: 8px;
  padding: 4px 10px;
  font-size: 13px;
  white-space: nowrap;
}
.status-0 {
  color: #a56b19;
  background: #fff5e5;
}
.status-1 {
  color: #27815a;
  background: #eaf8f0;
}
.status-2 {
  color: #be4d5b;
  background: #fff0f2;
}
.status-3 {
  color: #78859c;
  background: #f0f3f8;
}
.review-actions {
  display: flex;
  gap: 8px;
}
.review-actions button {
  min-height: 34px;
  padding: 6px 12px;
  font-size: 13px;
}
.reject-button {
  color: #be4d5b;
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
