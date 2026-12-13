<script setup>
import { ref, onMounted, reactive } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import request from '@/utils/request'
import { el } from 'element-plus/es/locales.mjs'

const users = ref([])
const total = ref(0)
const keywords = ref('')
const loading = ref(false)
const page = ref(1)
const pageSize = ref(10)

const createDialogVisible = ref(false) //false 表示弹窗关闭，`true` 表示打开。
const createForm = reactive({
  username: '',
  name: '',
  password: ''
})
const creating = ref(false)

const editDialogVisible = ref(false)
const editForm = reactive({
  id: null,
  username: '',
  name: '',
  email: '',
  phone: '',
  role: 'student',
  status: 1
})
const editing = ref(false)

//点击删除，弹出确认框，显示该用户的姓名和账号
//点击取消，进入catch，结束函数
//点击确认，继续执行后面的提示
async function handleDeleteUser(user) {
  try {
    await ElMessageBox.confirm(`确定删除用户“${user.name}”（${user.username}）吗？`, '删除用户', {
      confirmButtonText: '确认删除',
      cancelButtonText: '取消',
      type: 'warning'
    })
  } catch {
    return
  }

  try {
    const result = await request.delete(`api/user/${user.id}`)

    ElMessage.success(result.message)

    //重新获取列表;当这一页不是第一页，而且只有一个用户，就让oage跳到page-1页，跳到前面的页码
    if (users.value.length == 1 && page.value > 1) {
      page.value = page.value - 1
    } else {
      await loadUsers()
    }
  } catch (error) {
    ElMessage.error(error.message)
  }
}

async function submitEditerUser() {
  if (editing.value) {
    return
  }
  if (!Number.isInteger(editForm.id) || editForm.id <= 0) {
    ElMessage.error('未找到要编辑的用户，请重新打开编辑窗口')
    return
  }
  const name = editForm.name.trim()
  const email = editForm.email.trim()
  const phone = editForm.phone.trim()
  if (!name || name.length > 50) {
    ElMessage.error('姓名需为 1～50 个字符')
    return
  }
  if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    ElMessage.error('请输入有效的邮箱地址')
    return
  }

  if (phone && !/^1[3-9]\d{9}$/.test(phone)) {
    ElMessage.error('请输入有效的 11 位手机号')
    return
  }
  editing.value = true
  try {
    const result = await request.put(`/api/user/${editForm.id}`, {
      name: name,
      email: email,
      phone: phone,
      role: editForm.role,
      status: editForm.status
    })
    ElMessage.success(result.message)
    editDialogVisible.value = false
    await loadUsers()
  } catch (error) {
    ElMessage.error('保存失败：' + error.message)
  } finally {
    editing.value = false
  }
}

//前面的赋值是在复制这一行的资料到编辑表单，最后一行才打开弹窗。因此，在弹窗中输入时，表格里的资料不会提前改变。
function openEditUser(user) {
  editForm.id = user.id
  editForm.username = user.username
  editForm.name = user.name
  editForm.email = user.email || ''
  editForm.phone = user.phone || ''
  editForm.role = user.role
  editForm.status = user.status

  editDialogVisible.value = true
}
function resetCreateForm() {
  createForm.username = ''
  createForm.name = ''
  createForm.password = ''
}
async function submitCreaterUser() {
  if (creating.value) {
    return
  }
  if (!createForm.username.trim()) {
    ElMessage.error('请输入账号')
    return
  }
  if (!createForm.name.trim()) {
    ElMessage.error('请输入姓名')
    return
  }
  if (createForm.password.length < 6) {
    ElMessage.error('密码至少需要6个字符')
    return
  }
  creating.value = true
  try {
    const result = await request.post('api/user', {
      username: createForm.username.trim(),
      name: createForm.name.trim(),
      password: createForm.password
    })
    ElMessage.success(result.message)
    createDialogVisible.value = false
    keywords.value = result.data.username
    handleSearch()
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    creating.value = false
  }
}
//搜索新关键词时，应从第一页看,
async function handleSearch() {
  if (page.value !== 1) {
    page.value = 1
  } else {
    loadUsers()
  }
}

async function loadUsers() {
  loading.value = true //正在请求后端，加载中

  try {
    const result = await request.get('/api/user/list', {
      ///api/user/list?keywords=张
      params: { keywords: keywords.value.trim(), page: page.value, page_size: pageSize.value }
    }) //请求后端,params 表示把这些内容放到网址的查询参数里

    users.value = result.data.list
    total.value = result.data.total
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    loading.value = false //请求结束（成功 / 失败都算），加载完毕
  }
}

onMounted(loadUsers) //页面挂载（`onMounted`）自动执行 `loadUsers()`
</script>

//Vue 的 template 本质就是 HTML , div 就是盒子
<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">USERS</span>
        <h1>用户管理</h1>
        <p>共 {{ total }} 位用户，本页显示 {{ users.length }} 位。</p>
      </div>
    </div>

    <div class="surface-card" style="padding: 24px">
      <div style="display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 20px">
        <!-- 搜索输入框：v-model="keywords"->双向绑定keywords，支持一键清空 -->
        <el-input
          v-model="keywords"
          placeholder="请输入账号或姓名"
          clearable
          style="width: 260px; max-width: 100%"
          @keyup.enter="handleSearch"
        />

        <button type="button" class="primary-button" @click="handleSearch">搜索</button>
        <button type="button" class="primary-button" @click="createDialogVisible = true">
          新增用户
        </button>
      </div>
      <el-table :data="users">
        //“用 users 数组里的数据画表格”
        <el-table-column prop="id" label="ID" width="80" />
        <el-table-column prop="username" label="账号" />
        <el-table-column prop="name" label="姓名" /> //这一列的标题叫‘姓名’，每一行取对应用户的 name
        字段
        <el-table-column prop="role" label="角色" />
        <el-table-column label="操作" width="200">
          <template #default="{ row }">
            <button type="button" class="secondary-button" @click="openEditUser(row)">编辑</button>

            <button
              type="button"
              class="secondary-button"
              style="margin-left: 8px; color: #d65b65"
              @click="handleDeleteUser(row)"
            >
              删除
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
          @change="loadUsers"
          @size-change="page = 1"
        />
      </div>
    </div>
    <!-- el-dialog 是 Element Plus 提供的弹窗。它通过 v-model 与变量连接 -->
    <el-dialog
      v-model="createDialogVisible"
      title="新增用户"
      width="520px"
      @closed="resetCreateForm"
    >
      <el-form :model="createForm" label-width="70px">
        <el-form-item label="账号" prop="username">
          <el-input v-model="createForm.username" placeholder="请输入登录账号" maxlength="50" />
        </el-form-item>

        <el-form-item label="姓名" prop="name">
          <el-input v-model="createForm.name" placeholder="请输入姓名" maxlength="50" />
        </el-form-item>

        <el-form-item label="密码" prop="password">
          <el-input
            v-model="createForm.password"
            type="password"
            show-password
            autocomplete="new-password"
            placeholder="请设置初始密码"
          />
        </el-form-item>
      </el-form>

      <div style="display: flex; justify-content: flex-end; gap: 10px">
        <button type="button" class="secondary-button" @click="createDialogVisible = false">
          取消
        </button>
        <button
          type="button"
          class="primary-button"
          :disabled="creating"
          @click="submitCreaterUser"
        >
          保存
        </button>
      </div>
    </el-dialog>
    <el-dialog v-model="editDialogVisible" title="编辑用户" width="520px">
      <el-form :model="editForm" label-width="70px">
        <el-form-item label="账号">
          <el-input v-model="editForm.username" disabled />
        </el-form-item>

        <el-form-item label="姓名" prop="name">
          <el-input v-model="editForm.name" maxlength="50" @keyup.enter="submitEditerUser" />
        </el-form-item>

        <el-form-item label="邮箱" prop="email">
          <el-input v-model="editForm.email" maxlength="50" @keyup.enter="submitEditerUser" />
        </el-form-item>

        <el-form-item label="手机号" prop="phone">
          <el-input v-model="editForm.phone" maxlength="11" @keyup.enter="submitEditerUser" />
        </el-form-item>

        <el-form-item label="角色" prop="role">
          <el-select v-model="editForm.role">
            <el-option label="学生" value="student" />
            <el-option label="管理员" value="admin" />
          </el-select>
        </el-form-item>

        <el-form-item label="状态" prop="status">
          <el-select v-model="editForm.status">
            <el-option label="启用" :value="1" />
            <el-option label="禁用" :value="0" />
          </el-select>
        </el-form-item>
      </el-form>

      <div style="display: flex; justify-content: flex-end; gap: 10px">
        <button type="button" class="secondary-button" @click="editDialogVisible = false">
          取消
        </button>

        <button type="button" class="primary-button" :disabled="editing" @click="submitEditerUser">
          {{ editing ? '保存中…' : '保存' }}
        </button>
      </div>
    </el-dialog>
  </div>
</template>
