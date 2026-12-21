<script setup>
import { ref, onMounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import request from '@/utils/request'
import { ElMessage, ElMessageBox } from 'element-plus'
//这是页面跳转工具
const router = useRouter()

// 保存后端返回的当前页预约记录。
const reservations = ref([])
const selectedStatus = ref('')
const loading = ref(false)
const cancellingId = ref(null)
let latestRequest = 0

const statusText = {
  0: '待审核',
  1: '已通过',
  2: '已拒绝',
  3: '已取消'
}

const page = ref(1)
const pageSize = ref(10)

// 当前登录用户符合筛选条件的预约总数。
const total = ref(0)

async function cancelReservation(reservation) {
  if (cancellingId.value !== null) return
  cancellingId.value = reservation.id
  try {
    await ElMessageBox.confirm(
      `确定取消 ${reservation.lab_name} 在 ${reservation.date} 的预约吗？`,
      '取消预约',
      {
        confirmButtonText: '确认取消',
        cancelButtonText: '保留预约',
        type: 'warning'
      }
    )
    const result = await request.put(`/api/reservation/${reservation.id}/cancel`)
    ElMessage.success(result.message)
    await loadReservations()
  } catch (error) {
    // Element Plus 在用户取消或关闭时会让它进入 catch，所以我们单独处理这两种情况，不显示错误提示
    if (error === 'cancel' || error === 'close') {
      return
    }
    ElMessage.error(error.message || '操作失败')
  } finally {
    cancellingId.value = null
  }
}
async function loadReservations() {
  const requestId = ++latestRequest
  loading.value = true
  const params = { page: page.value, page_size: pageSize.value }
  if (selectedStatus.value !== '') params.status = selectedStatus.value

  try {
    const result = await request.get('/api/reservation/my', { params })
    // 快速切换状态时，避免旧请求覆盖新筛选结果。
    if (requestId !== latestRequest) return
    total.value = result.data.total

    // 筛选中的预约取消后可能少一页，自动回到仍然存在的最后一页。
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

async function handleStatusChange() {
  if (page.value !== 1) {
    page.value = 1
  } else {
    await loadReservations()
  }
}

watch([page, pageSize], loadReservations)
onMounted(loadReservations)
</script>

<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">MY BOOKINGS</span>
        <h1>我的预约</h1>
        <p>查看已提交的预约及审核状态。</p>
      </div>

      <button type="button" class="primary-button" @click="router.push('/manager/labs')">
        新建预约
      </button>
    </div>

    <div class="surface-card" style="padding: 24px">
      <div style="margin-bottom: 20px">
        <el-select
          v-model="selectedStatus"
          placeholder="全部状态"
          aria-label="预约状态"
          style="width: 160px"
          :disabled="cancellingId !== null"
          @change="handleStatusChange"
        >
          <el-option label="全部状态" value="" />
          <el-option label="待审核" :value="0" />
          <el-option label="已通过" :value="1" />
          <el-option label="已拒绝" :value="2" />
          <el-option label="已取消" :value="3" />
        </el-select>
      </div>

      <el-table
        v-loading="loading"
        :data="reservations"
        :empty-text="
          selectedStatus === '' ? '暂无预约记录' : `暂无${statusText[selectedStatus]}预约`
        "
      >
        <el-table-column prop="lab_name" label="实验室" />

        <el-table-column label="设备">
          <template #default="{ row }">
            {{ row.equipment_name || '仅预约实验室' }}
          </template>
        </el-table-column>

        <el-table-column prop="date" label="预约日期" />

        <el-table-column label="预约时段">
          <template #default="{ row }"> {{ row.start_time }}～{{ row.end_time }} </template>
        </el-table-column>

        <el-table-column label="状态">
          <template #default="{ row }">
            {{ statusText[row.status] }}
          </template>
        </el-table-column>

        <el-table-column prop="remark" label="备注" show-overflow-tooltip />
        <el-table-column label="审核意见" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">
            {{ row.review_remark || '—' }}
          </template>
        </el-table-column>
        <el-table-column label="操作" width="140">
          <template #default="{ row }">
            <button
              v-if="row.can_cancel"
              type="button"
              class="secondary-button"
              :disabled="cancellingId !== null"
              @click="cancelReservation(row)"
            >
              {{ cancellingId === row.id ? '正在取消…' : '取消预约' }}
            </button>
          </template>
        </el-table-column>
      </el-table>
      <div style="margin-top: 20px; overflow-x: auto">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="[5, 10, 20]"
          :total="total"
          :disabled="cancellingId !== null"
          layout="total, sizes, prev, pager, next"
          background
          @size-change="page = 1"
        />
      </div>
    </div>
  </div>
</template>
