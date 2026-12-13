<script setup>
import { reactive, ref, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import request from '@/utils/request'
const labs = ref([])

const createDialogVisible = ref(false)
const createForm = reactive({
  name: '',
  location: '',
  capacity: 1,
  open_time: '08:00',
  close_time: '18:00',
  description: '',
  img: '',
  status: 1
})
const creating = ref(false)
const editing = ref(false)
const coverUploading = reactive({ create: false, edit: false })
const createCoverInput = ref(null)
const editCoverInput = ref(null)

function getCoverUrl(path) {
  if (!path) return ''
  try {
    return new URL(path, import.meta.env.VITE_API_BASE_URL || window.location.origin).href
  } catch {
    return ''
  }
}

function openCreateLab() {
  if (creating.value || coverUploading.create) return
  Object.assign(createForm, {
    name: '',
    location: '',
    capacity: 1,
    open_time: '08:00',
    close_time: '18:00',
    description: '',
    img: '',
    status: 1
  })
  createDialogVisible.value = true
}

async function handleCoverChange(event, mode) {
  const input = event.target
  const file = input.files?.[0]
  input.value = ''
  if (!file || coverUploading[mode] || (mode === 'create' ? creating.value : editing.value)) return

  if (!/\.(jpe?g|png|gif|webp)$/i.test(file.name)) {
    ElMessage.error('封面请选择 JPG、PNG、GIF 或 WEBP 图片')
    return
  }
  if (file.size > 100 * 1024 * 1024) {
    ElMessage.error('图片不能超过 100 MB')
    return
  }

  const form = mode === 'create' ? createForm : editForm
  const formData = new FormData()
  formData.append('file', file)
  coverUploading[mode] = true
  try {
    const result = await request.post('/files/upload', formData)
    if (!result.data?.url) throw new Error('上传结果缺少图片地址，请重试')
    // 上传只得到地址，点击弹窗的“保存”后才写入实验室资料。
    form.img = result.data.url
    ElMessage.success('封面已上传，请点击保存使其生效')
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    coverUploading[mode] = false
  }
}

const page = ref(1)
const page_size = ref(10)
const total = ref(0)

const keywords = ref('')
const deletingLabId = ref(null)

async function handleDeleteLab(lab) {
  if (deletingLabId.value !== null) return

  deletingLabId.value = lab.id
  try {
    try {
      await ElMessageBox.confirm(
        `确定删除实验室“${lab.name}”吗？`,
        '删除实验室',
        {
          confirmButtonText: '确认删除',
          cancelButtonText: '取消',
          type: 'warning'
        }
      )
    } catch {
      return
    }

    const result = await request.delete(`/api/lab/${lab.id}`)
    ElMessage.success(result.message)

    // 删掉本页最后一条时回到上一页，由分页事件重新查询。
    if (labs.value.length === 1 && page.value > 1) {
      page.value -= 1
    } else {
      await LoadLabs()
    }
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    deletingLabId.value = null
  }
}

const editDialogVisible = ref(false)
const editForm = reactive({
  id: null,
  name: '',
  location: '',
  capacity: 1,
  open_time: '',
  close_time: '',
  description: '',
  img: '',
  status: 1
})

async function submitEditLab() {
  if (editing.value || coverUploading.edit) return
  const name = editForm.name.trim()
  if (!name) {
    ElMessage.error('请输入实验室名称')
    return
  }
  if (!Number.isInteger(editForm.capacity) || editForm.capacity < 1) {
    ElMessage.error('容纳人数必须是大于 0 的整数')
    return
  }

  if (!editForm.open_time || !editForm.close_time) {
    ElMessage.error('请选择完整的开放时间')
    return
  }

  if (editForm.close_time <= editForm.open_time) {
    ElMessage.error('结束时间必须晚于开始时间')
    return
  }
  editing.value = true
  try {
    const result = await request.put(`/api/lab/${editForm.id}`, {
      name: name,
      location: editForm.location,
      capacity: editForm.capacity,
      open_time: editForm.open_time,
      close_time: editForm.close_time,
      description: editForm.description,
      img: editForm.img,
      status: editForm.status
    })
    ElMessage.success(result.message)
    editDialogVisible.value = false
    await LoadLabs()
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    editing.value = false
  }
}
function openEditLab(lab) {
  if (editing.value || coverUploading.edit) return
  editForm.id = lab.id
  editForm.name = lab.name
  editForm.location = lab.location || ''
  editForm.capacity = lab.capacity
  editForm.open_time = lab.open_time || ''
  editForm.close_time = lab.close_time || ''
  editForm.description = lab.description || ''
  editForm.img = lab.img || ''
  editForm.status = lab.status

  editDialogVisible.value = true
}
//这个搜索函数很妙啊：当前页面如果不是第一页的话。就把page改到第一页，当执行这个修改的过程中，就会触发@change="LoadLabs"，这样会自动向后端请求列表并刷新显示；
//而如果当前就在第一页的话，就直接去执行LoadLabs()函数去刷新页面
async function handleSearch() {
  if (page.value !== 1) {
    page.value = 1
  } else {
    await LoadLabs()
  }
}
async function LoadLabs() {
  try {
    const result = await request.get('/api/lab/list', {
      params: {
        page: page.value,
        page_size: page_size.value,
        keywords: keywords.value.trim()
      }
    })
    labs.value = result.data.list
    total.value = result.data.total
  } catch (error) {
    ElMessage.error(error.message)
  }
}

async function submitCreateLab() {
  if (creating.value || coverUploading.create) return
  const name = createForm.name.trim()
  if (!name) {
    ElMessage.error('请输入实验室名称')
    return
  }
  if (!Number.isInteger(createForm.capacity) || createForm.capacity < 1) {
    ElMessage.error('容纳人数必须是大于 0 的整数')
    return
  }

  if (!createForm.open_time || !createForm.close_time) {
    ElMessage.error('请选择完整的开放时间')
    return
  }

  if (createForm.close_time <= createForm.open_time) {
    ElMessage.error('结束时间必须晚于开始时间')
    return
  }

  creating.value = true
  try {
    //{...createForm,name: name}  ->  ...createForm：复制表单里的所有字段,name: name：用处理后的名称覆盖刚复制的 name 字段
    const result = await request.post('/api/lab', { ...createForm, name: name })
    ElMessage.success(result.message)
    createDialogVisible.value = false
    await LoadLabs()
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    creating.value = false
  }
}
onMounted(LoadLabs)
</script>

//@size-change="page=1" -> 表示用户修改“每页显示几条”时，把当前页码改成第一页 //onMounted(loadLabs)
-> 该页面组件首次显示出来后，自动执行一次loadLabs函数
<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">LAB MANAGERING</span>
        <h1>实验室管理</h1>
        <p>管理实验室资料和开放状态。</p>
      </div>
    </div>

    <div class="surface-card" style="padding: 24px">
      <div style="display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 20px">
        <el-input
          v-model="keywords"
          placeholder="请输入实验室名称或位置"
          clearable
          style="width: 260px; max-width: 100%"
          @keyup.enter="handleSearch"
        />

        <button type="button" class="primary-button" @click="handleSearch">搜索</button>

        <button type="button" class="primary-button" @click="openCreateLab">
          新增实验室
        </button>
      </div>
      <el-table :data="labs">
        <el-table-column label="封面" width="112">
          <template #default="{ row }">
            <el-image
              v-if="row.img"
              class="table-cover"
              :src="getCoverUrl(row.img)"
              :alt="`${row.name}封面`"
              fit="cover"
              :preview-src-list="[getCoverUrl(row.img)]"
              preview-teleported
            >
              <template #error><span class="cover-empty">图片不可用</span></template>
            </el-image>
            <span v-else class="cover-empty">暂无封面</span>
          </template>
        </el-table-column>
        <el-table-column prop="name" label="实验室名称" />
        <el-table-column prop="location" label="位置" />
        <el-table-column prop="capacity" label="容纳人数" />
        <el-table-column prop="open_time" label="开放开始时间" />
        <el-table-column prop="close_time" label="开放结束时间" />
        <el-table-column prop="status" label="状态" />
        <el-table-column label="操作" width="220">
          <template #default="{ row }">
            <button type="button" class="secondary-button" @click="openEditLab(row)">编辑</button>
            <button
              type="button"
              class="secondary-button"
              style="margin-left: 8px; color: #d65b65"
              :disabled="deletingLabId !== null"
              @click="handleDeleteLab(row)"
            >
              {{ deletingLabId === row.id ? '删除中…' : '删除' }}
            </button>
          </template>
        </el-table-column>
      </el-table>
      <div style="margin-top: 20px; overflow-x: auto">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="page_size"
          :page-sizes="[2, 5, 10, 20]"
          :total="total"
          layout="total, sizes, prev, pager, next"
          background
          @size-change="page = 1"
          @change="LoadLabs"
        />
      </div>
    </div>
    <el-dialog
      v-model="createDialogVisible"
      title="新增实验室"
      width="520px"
      :close-on-click-modal="!coverUploading.create && !creating"
      :close-on-press-escape="!coverUploading.create && !creating"
      :show-close="!coverUploading.create && !creating"
    >
      <el-form :model="createForm" label-width="90px" :disabled="coverUploading.create || creating">
        <el-form-item label="实验室名称">
          <el-input v-model="createForm.name" placeholder="例如：人工智能实验室" maxlength="50" />
        </el-form-item>

        <el-form-item label="位置">
          <el-input v-model="createForm.location" placeholder="例如：实验楼 A301" maxlength="100" />
        </el-form-item>

        <el-form-item label="容纳人数">
          <el-input-number v-model="createForm.capacity" :min="1" :precision="0" />
        </el-form-item>
        <el-form-item label="开放时间">
          <el-time-picker
            v-model="createForm.open_time"
            format="HH:mm"
            value-format="HH:mm"
            placeholder="选择开始时间"
            style="width: 100%"
          />
        </el-form-item>

        <el-form-item label="结束时间">
          <el-time-picker
            v-model="createForm.close_time"
            format="HH:mm"
            value-format="HH:mm"
            placeholder="选择结束时间"
            style="width: 100%"
          />
        </el-form-item>

        <el-form-item label="简介">
          <el-input
            v-model="createForm.description"
            type="textarea"
            :rows="3"
            maxlength="500"
            show-word-limit
            placeholder="介绍实验室的用途、设施等"
          />
        </el-form-item>

        <el-form-item label="封面">
          <div class="cover-field">
            <el-image
              v-if="createForm.img"
              class="cover-preview"
              :src="getCoverUrl(createForm.img)"
              alt="实验室封面预览"
              fit="cover"
            >
              <template #error><span class="cover-empty">图片不可用，请重新上传</span></template>
            </el-image>
            <input
              ref="createCoverInput"
              type="file"
              accept=".jpg,.jpeg,.png,.gif,.webp"
              hidden
              :disabled="coverUploading.create || creating"
              @change="handleCoverChange($event, 'create')"
            />
            <div class="cover-actions">
              <button
                type="button"
                class="secondary-button"
                :disabled="coverUploading.create || creating"
                @click="createCoverInput?.click()"
              >
                {{ coverUploading.create ? '上传中…' : createForm.img ? '更换封面' : '上传封面' }}
              </button>
              <button
                v-if="createForm.img"
                type="button"
                class="secondary-button"
                :disabled="coverUploading.create || creating"
                @click="createForm.img = ''"
              >
                移除封面
              </button>
            </div>
            <p class="cover-help">支持 JPG、PNG、GIF、WEBP，最大 100 MB。上传后请保存。</p>
          </div>
        </el-form-item>

        <el-form-item label="状态">
          <el-select v-model="createForm.status" style="width: 100%">
            <el-option label="开放" :value="1" />
            <el-option label="关闭" :value="0" />
          </el-select>
        </el-form-item>
      </el-form>

      <template #footer>
        <button
          type="button"
          class="secondary-button"
          :disabled="coverUploading.create || creating"
          @click="createDialogVisible = false"
        >
          取消
        </button>
        <button
          type="button"
          class="primary-button"
          style="margin-left: 10px"
          :disabled="coverUploading.create || creating"
          @click="submitCreateLab"
        >
          {{ creating ? '保存中…' : '保存' }}
        </button>
      </template>
    </el-dialog>
    <el-dialog
      v-model="editDialogVisible"
      title="编辑实验室"
      width="520px"
      :close-on-click-modal="!coverUploading.edit && !editing"
      :close-on-press-escape="!coverUploading.edit && !editing"
      :show-close="!coverUploading.edit && !editing"
    >
      <el-form :model="editForm" label-width="90px" :disabled="coverUploading.edit || editing">
        <el-form-item label="实验室名称">
          <el-input v-model="editForm.name" maxlength="50" />
        </el-form-item>

        <el-form-item label="位置">
          <el-input v-model="editForm.location" maxlength="100" />
        </el-form-item>

        <el-form-item label="容纳人数">
          <el-input-number v-model="editForm.capacity" :min="1" :precision="0" />
        </el-form-item>

        <el-form-item label="开放时间">
          <el-time-picker
            v-model="editForm.open_time"
            format="HH:mm"
            value-format="HH:mm"
            style="width: 100%"
          />
        </el-form-item>

        <el-form-item label="结束时间">
          <el-time-picker
            v-model="editForm.close_time"
            format="HH:mm"
            value-format="HH:mm"
            style="width: 100%"
          />
        </el-form-item>

        <el-form-item label="简介">
          <el-input
            v-model="editForm.description"
            type="textarea"
            :rows="3"
            maxlength="500"
            show-word-limit
          />
        </el-form-item>

        <el-form-item label="封面">
          <div class="cover-field">
            <el-image
              v-if="editForm.img"
              class="cover-preview"
              :src="getCoverUrl(editForm.img)"
              alt="实验室封面预览"
              fit="cover"
            >
              <template #error><span class="cover-empty">图片不可用，请重新上传</span></template>
            </el-image>
            <input
              ref="editCoverInput"
              type="file"
              accept=".jpg,.jpeg,.png,.gif,.webp"
              hidden
              :disabled="coverUploading.edit || editing"
              @change="handleCoverChange($event, 'edit')"
            />
            <div class="cover-actions">
              <button
                type="button"
                class="secondary-button"
                :disabled="coverUploading.edit || editing"
                @click="editCoverInput?.click()"
              >
                {{ coverUploading.edit ? '上传中…' : editForm.img ? '更换封面' : '上传封面' }}
              </button>
              <button
                v-if="editForm.img"
                type="button"
                class="secondary-button"
                :disabled="coverUploading.edit || editing"
                @click="editForm.img = ''"
              >
                移除封面
              </button>
            </div>
            <p class="cover-help">支持 JPG、PNG、GIF、WEBP，最大 100 MB。上传后请保存。</p>
          </div>
        </el-form-item>

        <el-form-item label="状态">
          <el-select v-model="editForm.status" style="width: 100%">
            <el-option label="开放" :value="1" />
            <el-option label="关闭" :value="0" />
          </el-select>
        </el-form-item>
      </el-form>

      <template #footer>
        <button
          type="button"
          class="secondary-button"
          :disabled="coverUploading.edit || editing"
          @click="editDialogVisible = false"
        >
          取消
        </button>
        <button
          type="button"
          class="primary-button"
          style="margin-left: 10px"
          :disabled="coverUploading.edit || editing"
          @click="submitEditLab"
        >
          {{ editing ? '保存中…' : '保存' }}
        </button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.cover-field {
  display: flex;
  flex-direction: column;
  gap: 10px;
  width: 100%;
  min-width: 0;
}

.cover-preview {
  width: 100%;
  height: 160px;
  border: 1px solid #e5eaf5;
  border-radius: 12px;
  background: #f5f7fc;
}

.cover-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}

.cover-help {
  margin: 0;
  color: #8d9ab4;
  font-size: 12px;
  line-height: 1.6;
}

.table-cover {
  display: flex;
  width: 88px;
  height: 56px;
  border-radius: 8px;
  background: #f5f7fc;
}

.cover-empty {
  color: #8d9ab4;
  font-size: 12px;
}

.secondary-button:disabled,
.primary-button:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
</style>
