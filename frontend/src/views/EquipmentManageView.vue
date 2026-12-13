<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import request from '@/utils/request'

const equipmentList = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(10)
const loading = ref(false)
const filters = reactive({ keywords: '', labId: undefined })
const labOptions = ref([])
const labsLoading = ref(false)
const dialogVisible = ref(false)
const saving = ref(false)
const uploading = ref(false)
const deletingId = ref(null)
const imageInput = ref(null)
const busy = computed(() => saving.value || uploading.value)
let listRequestId = 0

function emptyForm() {
  return {
    id: null,
    lab_id: null,
    name: '',
    description: '',
    img: '',
    spec: '',
    quantity: 1,
    status: 1
  }
}
const form = reactive(emptyForm())

function imageUrl(path) {
  if (!path) return ''
  try {
    return new URL(path, import.meta.env.VITE_API_BASE_URL || window.location.origin).href
  } catch {
    return ''
  }
}

async function loadLabOptions() {
  labsLoading.value = true
  try {
    // 分页读取所有实验室，避免下拉框只显示前 100 间。
    const options = []
    let labPage = 1
    let labTotal = 0
    do {
      const result = await request.get('/api/lab/list', {
        params: { page: labPage, page_size: 100 }
      })
      options.push(...result.data.list)
      labTotal = result.data.total
      if (!result.data.list.length) break
      labPage += 1
    } while (options.length < labTotal)
    labOptions.value = options
    return true
  } catch (error) {
    ElMessage.error('加载实验室失败：' + error.message)
    return false
  } finally {
    labsLoading.value = false
  }
}

async function loadEquipment() {
  const requestId = ++listRequestId
  loading.value = true
  try {
    const result = await request.get('/api/equipment/list', {
      params: {
        page: page.value,
        page_size: pageSize.value,
        lab_id: filters.labId || undefined,
        keywords: filters.keywords.trim()
      }
    })
    if (requestId !== listRequestId) return
    total.value = result.data.total
    const lastPage = Math.max(1, Math.ceil(total.value / pageSize.value))
    if (page.value > lastPage) {
      page.value = lastPage
      return
    }
    equipmentList.value = result.data.list
  } catch (error) {
    if (requestId === listRequestId) ElMessage.error(error.message)
  } finally {
    if (requestId === listRequestId) loading.value = false
  }
}

function handleSearch() {
  if (page.value !== 1) page.value = 1
  else return loadEquipment()
}

function resetSearch() {
  filters.keywords = ''
  filters.labId = undefined
  return handleSearch()
}

async function openCreate() {
  if (busy.value || labsLoading.value) return
  if (!(await loadLabOptions())) return
  if (!labOptions.value.length) {
    ElMessage.warning('请先在实验室管理中新增实验室')
    return
  }
  Object.assign(form, emptyForm(), { lab_id: filters.labId || null })
  dialogVisible.value = true
}

async function openEdit(row) {
  if (busy.value || labsLoading.value) return
  if (!(await loadLabOptions())) return
  // 复制这一行的资料，取消编辑不会改变表格中的原始数据。
  Object.assign(form, emptyForm(), {
    id: row.id,
    lab_id: row.lab_id,
    name: row.name,
    description: row.description || '',
    img: row.img || '',
    spec: row.spec || '',
    quantity: row.quantity,
    status: row.status
  })
  dialogVisible.value = true
}

async function uploadImage(event) {
  const input = event.target
  const file = input.files?.[0]
  input.value = ''
  if (!file || busy.value) return
  if (!/\.(jpe?g|png|gif|webp)$/i.test(file.name)) {
    ElMessage.error('请选择 JPG、PNG、GIF 或 WEBP 图片')
    return
  }
  if (file.size > 100 * 1024 * 1024) {
    ElMessage.error('图片不能超过 100 MB')
    return
  }
  const formData = new FormData()
  formData.append('file', file)
  uploading.value = true
  try {
    const result = await request.post('/files/upload', formData)
    if (!result.data?.url) throw new Error('上传结果缺少图片地址，请重试')
    form.img = result.data.url
    ElMessage.success('图片已上传，请保存设备资料')
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    uploading.value = false
  }
}

async function saveEquipment() {
  if (busy.value) return
  if (!Number.isInteger(form.lab_id) || !labOptions.value.some((lab) => lab.id === form.lab_id)) {
    ElMessage.error('请选择有效的所属实验室')
    return
  }
  const name = form.name.trim()
  if (!name || name.length > 50) {
    ElMessage.error('设备名称需为 1～50 个字符')
    return
  }
  if (!Number.isInteger(form.quantity) || form.quantity < 0) {
    ElMessage.error('数量必须是大于或等于 0 的整数')
    return
  }
  if (![0, 1].includes(form.status)) {
    ElMessage.error('请选择有效的设备状态')
    return
  }
  const data = {
    lab_id: form.lab_id,
    name,
    description: form.description.trim(),
    img: form.img,
    spec: form.spec.trim(),
    quantity: form.quantity,
    status: form.status
  }
  const isEdit = form.id !== null
  saving.value = true
  try {
    const result = isEdit
      ? await request.put(`/api/equipment/${form.id}`, data)
      : await request.post('/api/equipment', data)
    ElMessage.success(result.message)
    dialogVisible.value = false
    if (isEdit) await loadEquipment()
    else {
      // 新增后定位到该实验室和设备，方便立即查看保存结果。
      filters.labId = result.data.lab_id
      filters.keywords = result.data.name
      await handleSearch()
    }
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    saving.value = false
  }
}

async function deleteEquipment(row) {
  if (deletingId.value !== null) return
  deletingId.value = row.id
  try {
    try {
      await ElMessageBox.confirm(`确定删除“${row.lab_name}”中的设备“${row.name}”吗？`, '删除设备', {
        confirmButtonText: '确认删除',
        cancelButtonText: '取消',
        type: 'warning'
      })
    } catch {
      return
    }
    const result = await request.delete(`/api/equipment/${row.id}`)
    ElMessage.success(result.message)
    await loadEquipment()
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    deletingId.value = null
  }
}

// 页码变化（包括删空最后一页后回退）时重新查询。
watch([page, pageSize], loadEquipment)
onMounted(() => Promise.all([loadLabOptions(), loadEquipment()]))
</script>

<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">EQUIPMENT MANAGEMENT</span>
        <h1>设备管理</h1>
        <p>管理各实验室的设备资料、数量和使用状态。共 {{ total }} 条设备记录。</p>
      </div>
      <button
        type="button"
        class="primary-button"
        :disabled="labsLoading || busy"
        @click="openCreate"
      >
        新增设备
      </button>
    </div>

    <div class="surface-card equipment-manage-card">
      <div class="equipment-filters">
        <el-select
          v-model="filters.labId"
          placeholder="全部实验室"
          clearable
          filterable
          :loading="labsLoading"
          style="width: 240px; max-width: 100%"
          @change="handleSearch"
        >
          <el-option v-for="lab in labOptions" :key="lab.id" :label="lab.name" :value="lab.id" />
        </el-select>
        <el-input
          v-model="filters.keywords"
          placeholder="请输入设备名称"
          clearable
          style="width: 240px; max-width: 100%"
          @keyup.enter="handleSearch"
          @clear="handleSearch"
        />
        <button type="button" class="primary-button" @click="handleSearch">搜索</button>
        <button type="button" class="secondary-button" @click="resetSearch">重置</button>
      </div>

      <el-table v-loading="loading" :data="equipmentList" empty-text="暂无符合条件的设备">
        <el-table-column prop="lab_name" label="所属实验室" min-width="170" show-overflow-tooltip />
        <el-table-column prop="name" label="设备名称" min-width="160" show-overflow-tooltip />
        <el-table-column label="图片" width="108">
          <template #default="{ row }">
            <el-image
              v-if="row.img"
              class="device-thumbnail"
              :src="imageUrl(row.img)"
              :alt="row.name"
              fit="cover"
              :preview-src-list="[imageUrl(row.img)]"
              preview-teleported
            >
              <template #error><span class="image-note">图片不可用</span></template>
            </el-image>
            <span v-else class="image-note">暂无图片</span>
          </template>
        </el-table-column>
        <el-table-column prop="spec" label="型号规格" min-width="160" show-overflow-tooltip />
        <el-table-column prop="quantity" label="数量" width="80" />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <span class="status-pill" :class="{ maintenance: row.status === 0 }">
              {{ row.status === 1 ? '正常' : '维修' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="description" label="说明" min-width="180" show-overflow-tooltip />
        <el-table-column label="操作" width="220" fixed="right">
          <template #default="{ row }">
            <div class="device-actions">
              <button
                type="button"
                class="secondary-button"
                :disabled="labsLoading || busy"
                @click="openEdit(row)"
              >
                编辑
              </button>
              <button
                type="button"
                class="secondary-button delete-button"
                :disabled="deletingId !== null"
                @click="deleteEquipment(row)"
              >
                {{ deletingId === row.id ? '删除中…' : '删除' }}
              </button>
            </div>
          </template>
        </el-table-column>
      </el-table>

      <div class="equipment-pagination">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="[2, 5, 10, 20]"
          :total="total"
          layout="total, sizes, prev, pager, next"
          background
          @size-change="page = 1"
        />
      </div>
    </div>

    <el-dialog
      v-model="dialogVisible"
      :title="form.id === null ? '新增设备' : '编辑设备'"
      width="560px"
      :close-on-click-modal="!busy"
      :close-on-press-escape="!busy"
      :show-close="!busy"
    >
      <el-form :model="form" label-width="90px" :disabled="busy" @submit.prevent="saveEquipment">
        <el-form-item label="所属实验室" required>
          <el-select
            v-model="form.lab_id"
            placeholder="请选择实验室"
            filterable
            style="width: 100%"
          >
            <el-option
              v-for="lab in labOptions"
              :key="lab.id"
              :value="lab.id"
              :label="lab.status === 1 ? lab.name : `${lab.name}（已关闭）`"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="设备名称" required>
          <el-input v-model="form.name" placeholder="例如：RTX4090" maxlength="50" />
        </el-form-item>
        <el-form-item label="型号规格">
          <el-input v-model="form.spec" placeholder="例如：24GB 显存" maxlength="100" />
        </el-form-item>
        <el-form-item label="数量" required>
          <el-input-number v-model="form.quantity" :min="0" :precision="0" />
        </el-form-item>
        <el-form-item label="状态" required>
          <el-select v-model="form.status" style="width: 100%">
            <el-option label="正常" :value="1" />
            <el-option label="维修" :value="0" />
          </el-select>
        </el-form-item>
        <el-form-item label="说明">
          <el-input
            v-model="form.description"
            type="textarea"
            :rows="3"
            maxlength="500"
            show-word-limit
          />
        </el-form-item>
        <el-form-item label="图片">
          <div class="device-image-field">
            <el-image
              v-if="form.img"
              class="device-preview"
              :src="imageUrl(form.img)"
              alt="设备图片预览"
              fit="cover"
            >
              <template #error><span class="image-note">图片不可用，请重新上传</span></template>
            </el-image>
            <input
              ref="imageInput"
              type="file"
              accept=".jpg,.jpeg,.png,.gif,.webp"
              hidden
              :disabled="busy"
              @change="uploadImage"
            />
            <div class="device-actions">
              <button
                type="button"
                class="secondary-button"
                :disabled="busy"
                @click="imageInput?.click()"
              >
                {{ uploading ? '上传中…' : form.img ? '更换图片' : '上传图片' }}
              </button>
              <button
                v-if="form.img"
                type="button"
                class="secondary-button"
                :disabled="busy"
                @click="form.img = ''"
              >
                移除图片
              </button>
            </div>
            <p class="image-help">支持 JPG、PNG、GIF、WEBP，最大 100 MB。上传后请保存。</p>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <div class="dialog-actions">
          <button
            type="button"
            class="secondary-button"
            :disabled="busy"
            @click="dialogVisible = false"
          >
            取消
          </button>
          <button type="button" class="primary-button" :disabled="busy" @click="saveEquipment">
            {{ saving ? '保存中…' : '保存' }}
          </button>
        </div>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.equipment-manage-card {
  padding: 24px;
}
.equipment-filters,
.device-actions,
.dialog-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.equipment-filters {
  margin-bottom: 20px;
}
.equipment-pagination {
  margin-top: 20px;
  overflow-x: auto;
}
.dialog-actions {
  justify-content: flex-end;
}
.delete-button {
  color: #d65b65;
}
.device-image-field {
  display: flex;
  flex-direction: column;
  gap: 10px;
  width: 100%;
  min-width: 0;
}
.device-thumbnail {
  display: flex;
  width: 80px;
  height: 56px;
  border-radius: 8px;
  background: #f5f7fc;
}
.device-preview {
  width: 100%;
  height: 160px;
  border: 1px solid #e5eaf5;
  border-radius: 12px;
  background: #f5f7fc;
}
.image-note,
.image-help {
  color: #8d9ab4;
  font-size: 12px;
}
.image-help {
  margin: 0;
  line-height: 1.6;
}
.secondary-button:disabled,
.primary-button:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
@media (max-width: 600px) {
  .equipment-manage-card {
    padding: 16px;
  }
}
</style>
