<script setup>
import { ref, onMounted, reactive } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import request from '@/utils/request'

const route = useRoute()
const equipmentList = ref([])

const keywords = ref('')
const page = ref(1)
const pageSize = ref(10)
const total = ref(0)

const lab = ref(null)

const reserveVisible = ref(false)
const submitting = ref(false)
const currentEquipment = ref(null)

const reserveForm = reactive({
  date: '',
  start_time: '09:00',
  end_time: '11:00',
  min_capacity: null,
  remark: ''
})

async function submitReservation() {
  if (submitting.value) return
  //检查是否选择了日期
  if (!reserveForm.date) {
    ElMessage.error('请选择预约日期')
    return
  }
  //检查是否选择了开始，结束日期
  if (!reserveForm.start_time || !reserveForm.end_time) {
    ElMessage.error('请选择完整的预约时间')
    return
  }
  if (reserveForm.end_time <= reserveForm.start_time) {
    ElMessage.error('结束时间必须晚于开始时间')
    return
  }
  const startDateTime = new Date(reserveForm.date + 'T' + reserveForm.start_time)
  if (Number.isNaN(startDateTime.getTime()) || startDateTime <= new Date()) {
    ElMessage.error('请选择有效的未来预约时间')
    return
  }
  const data = {
    lab_id: lab.value.id,
    equipment_id: currentEquipment.value ? currentEquipment.value.id : null,
    date: reserveForm.date,
    start_time: reserveForm.start_time,
    end_time: reserveForm.end_time,
    min_capacity: reserveForm.min_capacity ?? null,
    remark: reserveForm.remark.trim()
  }
  submitting.value = true
  try {
    const result = await request.post('/api/reservation', data)
    ElMessage.success(result.message)
    //只有预约成功才关闭弹窗
    reserveVisible.value = false
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    submitting.value = false
  }
}
function resetReserveForm() {
  reserveForm.date = ''
  reserveForm.start_time = '09:00'
  reserveForm.end_time = '11:00'
  reserveForm.min_capacity = null
  reserveForm.remark = ''
}
function getImageUrl(path) {
  if (!path) return ''

  return new URL(path, import.meta.env.VITE_API_BASE_URL).href
}
function reserveLab() {
  if (!lab.value || lab.value.status !== 1) {
    return
  }

  currentEquipment.value = null
  reserveVisible.value = true
}
async function loadLab() {
  const labId = Number(route.query.lab_id)

  if (!Number.isSafeInteger(labId) || labId <= 0) {
    ElMessage.error('实验室 ID 无效，请从实验室列表重新进入')
    return
  }

  try {
    const result = await request.get(`/api/lab/${labId}`)

    lab.value = result.data
  } catch (error) {
    ElMessage.error(error.message)
  }
}
function reserveEquipment(equipment) {
  if (!lab.value || lab.value.status !== 1) {
    return
  }
  if (equipment.status !== 1 || equipment.quantity < 1) {
    return
  }
  currentEquipment.value = equipment
  reserveVisible.value = true
}

async function loadEquipment() {
  const labId = Number(route.query.lab_id)

  if (!Number.isSafeInteger(labId) || labId <= 0) {
    ElMessage.error('实验室 ID 无效，请从实验室列表重新进入')
    return
  }
  try {
    const result = await request('/api/equipment/list', {
      params: {
        lab_id: labId,
        keywords: keywords.value.trim(),
        page: page.value,
        page_size: pageSize.value
      }
    })
    equipmentList.value = result.data.list
    total.value = result.data.total
  } catch (error) {
    ElMessage.error(error.message)
  }
}

function handleSearch() {
  if (page.value !== 1) {
    page.value = 1
  } else {
    loadEquipment()
  }
}

onMounted(async () => {
  await loadLab()

  if (lab.value) {
    await loadEquipment()
  }
})
</script>

<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">LAB EQUIPMENT</span>
        <h1>
          {{ lab ? lab.name + '设备列表' : '实验室设备列表' }}
        </h1>
        <p>查看所选实验室的设备资源。</p>
      </div>

      <div style="display: flex; flex-wrap: wrap; gap: 10px">
        <button
          type="button"
          class="primary-button"
          :disabled="!lab || lab.status !== 1"
          @click="reserveLab"
        >
          预约实验室
        </button>

        <router-link to="/manager/labs" class="secondary-button"> 返回实验室列表 </router-link>
      </div>
    </div>

    <div class="surface-card" style="padding: 24px">
      <div style="display: flex; gap: 10px; margin-bottom: 20px">
        <el-input
          v-model="keywords"
          placeholder="请输入设备名称"
          clearable
          style="width: 260px"
          @keyup.enter="handleSearch"
        />

        <button type="button" class="primary-button" @click="handleSearch">搜索</button>
      </div>
      <el-table :data="equipmentList">
        <el-table-column prop="name" label="设备名称" />
        <el-table-column label="图片" width="120">
          <template #default="{ row }">
            <img
              v-if="row.img"
              :src="getImageUrl(row.img)"
              :alt="row.name"
              class="equipment-image"
            />

            <span v-else>暂无图片</span>
          </template>
        </el-table-column>
        <el-table-column prop="spec" label="型号规格" />
        <el-table-column prop="quantity" label="数量" />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <span class="status-pill" :class="{ maintenance: row.status === 0 }">
              {{ row.status === 1 ? '正常' : '维修' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="140">
          <template #default="{ row }">
            <button
              type="button"
              class="secondary-button"
              :disabled="row.status !== 1 || row.quantity < 1"
              @click="reserveEquipment(row)"
            >
              预约设备
            </button>
          </template>
        </el-table-column>
      </el-table>
      <div style="margin-top: 20px; overflow-x: auto">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="[2, 5, 10, 20]"
          :total="total"
          layout="total, sizes, prev, pager, next"
          background
          @change="loadEquipment"
          @size-change="page = 1"
        />
      </div>
    </div>
  </div>
  <el-dialog
    v-model="reserveVisible"
    :title="currentEquipment ? '预约设备' : '预约实验室'"
    width="520px"
    @open="resetReserveForm"
  >
    <p v-if="lab">实验室：{{ lab.name }}</p>

    <p v-if="currentEquipment">设备：{{ currentEquipment.name }}</p>
    <el-form :model="reserveForm" label-width="90px">
      <el-form-item label="预约日期">
        <el-date-picker
          v-model="reserveForm.date"
          type="date"
          value-format="YYYY-MM-DD"
          placeholder="请选择日期"
          style="width: 100%"
        />
      </el-form-item>

      <el-form-item label="开始时间">
        <el-time-picker
          v-model="reserveForm.start_time"
          format="HH:mm"
          value-format="HH:mm"
          placeholder="请选择开始时间"
          style="width: 100%"
        />
      </el-form-item>

      <el-form-item label="结束时间">
        <el-time-picker
          v-model="reserveForm.end_time"
          format="HH:mm"
          value-format="HH:mm"
          placeholder="请选择结束时间"
          style="width: 100%"
        />
      </el-form-item>

      <el-form-item label="使用人数">
        <el-input-number v-model="reserveForm.min_capacity" :min="1" :precision="0" placeholder="选填" />
      </el-form-item>

      <el-form-item label="备注">
        <el-input
          v-model="reserveForm.remark"
          type="textarea"
          :rows="3"
          maxlength="500"
          show-word-limit
          placeholder="例如：做课程实验"
        />
      </el-form-item>
    </el-form>
    <template #footer>
      <button type="button" class="secondary-button" @click="reserveVisible = false">取消</button>
      <button
        type="button"
        class="primary-button"
        style="margin-left: 10px"
        :disabled="submitting"
        @click="submitReservation"
      >
        {{ submitting ? '正在提交…' : '提交预约' }}
      </button>
    </template>
  </el-dialog>
</template>
<style scoped>
.equipment-image {
  width: 88px;
  height: 60px;
  object-fit: cover;
  border-radius: 8px;
  display: block;
}
</style>
