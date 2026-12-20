<script setup>
import { ref, onMounted, reactive } from 'vue'
import { ElMessage } from 'element-plus'
import request from '@/utils/request'
import { useRouter } from 'vue-router'
const router = useRouter()

const labs = ref([])

const keywords = ref('')
const page = ref(1)
const pageSize = ref(8)
const total = ref(0)

//预约弹窗是否打开
const reserveVisible = ref(false)
//当前准备预约哪间实验室
const currentLab = ref(null)
const reserveForm = reactive({
  date: '',
  start_time: '09:00',
  end_time: '11:00',
  min_capacity: null,
  remark: ''
})
const submitting = ref(false)
async function submitReservation() {
  if (submitting.value) return
  if (!currentLab.value || currentLab.value.status !== 1) {
    ElMessage.error('请先选择开放中的实验室')
    return
  }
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
    lab_id: currentLab.value.id,
    equipment_id: null,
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
    //只有提交预约成功了才能关闭弹窗
    reserveVisible.value = false
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    //不管提交预约成功或者不成功都表示本次提交已经完成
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
function reserveLab(lab) {
  currentLab.value = lab
  reserveVisible.value = true
}

function getImageUrl(path) {
  if (!path) return ''

  return new URL(path, import.meta.env.VITE_API_BASE_URL).href
}
async function loadLabs() {
  try {
    const result = await request('/api/lab/list', {
      params: {
        keywords: keywords.value.trim(),
        page: page.value,
        page_size: pageSize.value,
        status: 1
      }
    })
    labs.value = result.data.list
    total.value = result.data.total
  } catch (error) {
    ElMessage.error(error.message)
  }
}
function handleSearch() {
  if (page.value !== 1) {
    page.value = 1
  } else {
    loadLabs()
  }
}

function viewEquipment(lab) {
  router.push({
    path: '/manager/lab-equipment',
    query: {
      lab_id: lab.id
    }
  })
}
onMounted(loadLabs)
</script>

<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">LABORATORIES</span>
        <h1>实验室列表</h1>
        <p>查看开放中的实验室，了解各实验室的设备资源。</p>
      </div>
    </div>
    <div class="filter-bar" style="justify-content: flex-start">
      <el-input
        v-model="keywords"
        placeholder="请输入实验室名称或位置"
        clearable
        style="width: 260px"
        @keyup.enter="handleSearch"
      />

      <button type="button" class="primary-button" @click="handleSearch">搜索</button>
    </div>

    <div class="lab-grid">
      <article v-for="lab in labs" :key="lab.id" class="lab-card">
        <div class="lab-card-top indigo">
          <img v-if="lab.img" :src="getImageUrl(lab.img)" :alt="lab.name" class="lab-cover" />

          <div v-else class="lab-illustration">
            <el-icon :size="48">
              <OfficeBuilding />
            </el-icon>
          </div>
        </div>

        <div class="lab-card-body">
          <h2>{{ lab.name }}</h2>

          <p>{{ lab.description || '暂无简介' }}</p>

          <div class="lab-meta">
            <span>位置：{{ lab.location }}</span>
            <span>容纳人数：{{ lab.capacity }} 人</span>
          </div>

          <div class="lab-meta">
            <span> 开放时间：{{ lab.open_time }}～{{ lab.close_time }} </span>
          </div>
          <button type="button" class="primary-button" @click="reserveLab(lab)">预约实验室</button>
          <button type="button" class="card-action" @click="viewEquipment(lab)">
            查看设备
            <el-icon><ArrowRight /></el-icon>
          </button>
        </div>
      </article>
    </div>

    <div v-if="!labs.length" class="empty-state">暂无实验室资料</div>
    <div style="margin-top: 24px; overflow-x: auto">
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :page-sizes="[4, 8, 12, 20]"
        :total="total"
        layout="total, sizes, prev, pager, next"
        background
        @change="loadLabs"
        @size-change="page = 1"
      />
    </div>
    <el-dialog v-model="reserveVisible" title="预约实验室" width="520px" @open="resetReserveForm">
      <p v-if="currentLab">实验室：{{ currentLab.name }}</p>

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
  </div>
</template>
<style scoped>
.lab-cover {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
</style>
