<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import request from '@/utils/request'
import { getAvatarUrl, useUser } from '@/utils/user'

const { userInfo, updateUser } = useUser()
const user = userInfo
const bookingCount = ref(null)
const bookingCountLoading = ref(false)
const bookingCountError = ref('')
const form = reactive({ name: '', email: '', phone: '', avatar: '' })
const passwordForm = reactive({ oldPassword: '', newPassword: '', confirmPassword: '' })
const loading = ref(true)
const saving = ref(false)
const passwordSaving = ref(false)
const uploading = ref(false)
const loadError = ref('')
const avatarInput = ref(null)
const avatarFailed = ref(false)
const avatarUrl = computed(() => getAvatarUrl(form.avatar))
const editingDisabled = computed(
  () => loading.value || saving.value || uploading.value || Boolean(loadError.value)
)

function fillForm(profile) {
  form.name = profile?.name || ''
  form.email = profile?.email || ''
  form.phone = profile?.phone || ''
  form.avatar = profile?.avatar || ''
}

fillForm(user.value)
watch(avatarUrl, () => {
  avatarFailed.value = false
})

async function loadProfile() {
  loading.value = true
  loadError.value = ''
  try {
    const result = await request.get('/api/user/info')
    updateUser(result.data)
    fillForm(result.data)
  } catch (error) {
    loadError.value = error.message
  } finally {
    loading.value = false
  }
}

async function loadBookingCount() {
  if (bookingCountLoading.value) return
  bookingCountLoading.value = true
  bookingCountError.value = ''
  try {
    // 只取一条记录即可得到当前用户所有预约的 total，无须下载整个列表。
    const result = await request.get('/api/reservation/my', {
      params: { page: 1, page_size: 1 }
    })
    bookingCount.value = result.data.total
  } catch (error) {
    bookingCount.value = null
    bookingCountError.value = error.message || '暂时无法读取预约统计'
  } finally {
    bookingCountLoading.value = false
  }
}

function chooseAvatar() {
  avatarInput.value?.click()
}

async function handleFileChange(event) {
  const file = event.target.files[0]
  if (!file || editingDisabled.value) return
  event.target.value = ''
  if (!/\.(jpe?g|png|gif|webp)$/i.test(file.name)) {
    ElMessage.error('头像请选择 JPG、PNG、GIF 或 WEBP 图片')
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
    // 上传只得到文件地址，点击“保存资料”后才更新用户的头像字段。
    form.avatar = result.data.url
    ElMessage.success('头像已上传，请保存资料使其生效')
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    uploading.value = false
  }
}

async function saveProfile() {
  if (editingDisabled.value) return
  const data = {
    name: form.name.trim(),
    email: form.email.trim(),
    phone: form.phone.trim(),
    avatar: form.avatar
  }
  if (!data.name || data.name.length > 50) {
    ElMessage.error('姓名需为 1～50 个字符')
    return
  }
  if (data.email && (data.email.length > 50 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(data.email))) {
    ElMessage.error('请输入有效的邮箱地址，最多 50 个字符')
    return
  }
  if (data.phone && !/^1[3-9]\d{9}$/.test(data.phone)) {
    ElMessage.error('请输入有效的 11 位手机号')
    return
  }

  saving.value = true
  try {
    const result = await request.put('/api/user/update', data)
    // 用后端保存后的资料同步浏览器记录和页面显示。
    updateUser(result.data)
    fillForm(result.data)
    ElMessage.success('个人资料已保存')
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    saving.value = false
  }
}
async function submitPassword() {
  if (passwordSaving.value || editingDisabled.value) return
  if (!passwordForm.oldPassword || !passwordForm.newPassword || !passwordForm.confirmPassword) {
    ElMessage.error('请填写原密码、新密码和确认新密码')
    return
  }

  if (passwordForm.newPassword.length < 6) {
    ElMessage.error('新密码至少需要 6 个字符')
    return
  }

  if (passwordForm.newPassword === passwordForm.oldPassword) {
    ElMessage.error('新密码不能与原密码相同')
    return
  }

  if (passwordForm.newPassword !== passwordForm.confirmPassword) {
    ElMessage.error('两次输入的新密码不一致')
    return
  }
  passwordSaving.value = true
  try {
    const result = await request.put('/api/user/password', {
      old_password: passwordForm.oldPassword,
      new_password: passwordForm.newPassword
    })
    ElMessage.success(result.message)
    Object.assign(passwordForm, { oldPassword: '', newPassword: '', confirmPassword: '' })
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    passwordSaving.value = false
  }
}
onMounted(() => Promise.all([loadProfile(), loadBookingCount()]))
</script>

<template>
  <div>
    <div class="page-heading profile-page-heading">
      <div>
        <span class="section-kicker">MY PROFILE</span>
        <h1>个人中心</h1>
        <p>管理你的头像、联系方式与个人资料。</p>
      </div>
    </div>
    <div class="profile-layout">
      <div class="surface-card profile-card">
        <span class="profile-avatar">
          <img
            v-if="avatarUrl && !avatarFailed"
            :src="avatarUrl"
            alt="头像预览"
            @error="avatarFailed = true"
          />
          <template v-else>{{ user?.name?.slice(0, 1) }}</template>
        </span>
        <h2>{{ user?.name }}</h2>
        <span class="profile-role">{{ user?.role }}</span>
        <input
          ref="avatarInput"
          type="file"
          accept=".jpg,.jpeg,.png,.gif,.webp"
          hidden
          @change="handleFileChange"
        />
        <button
          type="button"
          class="secondary-button profile-avatar-button"
          :disabled="editingDisabled"
          @click="chooseAvatar"
        >
          {{ uploading ? '上传中…' : '更换头像' }}
        </button>
        <p class="profile-avatar-help">支持 JPG、PNG、GIF、WEBP，最大 100 MB。更换后请保存资料。</p>
        <div class="profile-stat">
          <strong>{{ bookingCount ?? '—' }}</strong
          ><span>{{ bookingCountLoading ? '读取中…' : '累计预约' }}</span>
        </div>
        <div v-if="bookingCountError" class="profile-stat-error" role="alert">
          <span>预约统计暂不可用</span>
          <button type="button" class="text-link" @click="loadBookingCount">重试</button>
        </div>
      </div>
      <div class="surface-card profile-details" :aria-busy="loading || saving">
        <div class="card-heading">
          <div>
            <span class="section-kicker">ACCOUNT</span>
            <h2>个人资料</h2>
          </div>
        </div>
        <div v-if="loadError" class="profile-load-error" role="alert">
          <span>读取个人资料失败：{{ loadError }}</span>
          <button type="button" class="secondary-button" @click="loadProfile">重新加载</button>
        </div>
        <form @submit.prevent="saveProfile" novalidate>
          <div v-if="user?.username" class="detail-row">
            <span>账号</span><strong>{{ user.username }}</strong>
          </div>
          <div class="detail-row profile-edit-row">
            <label for="profile-name">姓名</label>
            <el-input
              id="profile-name"
              v-model="form.name"
              class="profile-field-input"
              placeholder="请输入姓名"
              maxlength="50"
              :disabled="editingDisabled"
            />
          </div>
          <div class="detail-row profile-edit-row">
            <label for="profile-email">邮箱地址</label>
            <el-input
              id="profile-email"
              v-model="form.email"
              class="profile-field-input"
              type="email"
              placeholder="选填，例如 name@example.com"
              maxlength="50"
              :disabled="editingDisabled"
            />
          </div>
          <div class="detail-row profile-edit-row">
            <label for="profile-phone">手机号</label>
            <el-input
              id="profile-phone"
              v-model="form.phone"
              class="profile-field-input"
              type="tel"
              placeholder="选填，11 位手机号"
              maxlength="11"
              :disabled="editingDisabled"
            />
          </div>
          <div class="detail-row">
            <span>账号角色</span><strong>{{ user?.role }}</strong>
          </div>
          <div class="profile-form-actions">
            <span>{{ loading ? '正在读取资料…' : '姓名必填，邮箱与手机号选填。' }}</span>
            <button type="submit" class="primary-button" :disabled="editingDisabled">
              {{ saving ? '保存中…' : '保存资料' }}
            </button>
          </div>
        </form>
        <div class="profile-hint">
          <el-icon><InfoFilled /></el-icon><span>保存后，头像与个人资料会同步更新。</span>
        </div>
      </div>
    </div>
    <div class="surface-card profile-details" style="margin-top: 24px">
      <div class="card-heading">
        <h2>修改密码</h2>
      </div>

      <div class="detail-row profile-edit-row">
        <label for="old-password">原密码</label>
        <el-input
          id="old-password"
          v-model="passwordForm.oldPassword"
          class="profile-field-input"
          type="password"
          show-password
          autocomplete="current-password"
          placeholder="请输入原密码"
          :disabled="editingDisabled || passwordSaving"
        />
      </div>

      <div class="detail-row profile-edit-row">
        <label for="new-password">新密码</label>
        <el-input
          id="new-password"
          v-model="passwordForm.newPassword"
          class="profile-field-input"
          type="password"
          show-password
          autocomplete="new-password"
          placeholder="请输入新密码"
          :disabled="editingDisabled || passwordSaving"
        />
      </div>

      <div class="detail-row profile-edit-row">
        <label for="confirm-password">确认新密码</label>
        <el-input
          id="confirm-password"
          v-model="passwordForm.confirmPassword"
          class="profile-field-input"
          type="password"
          show-password
          autocomplete="new-password"
          placeholder="请再次输入新密码"
          :disabled="editingDisabled || passwordSaving"
        />
      </div>

      <div class="profile-form-actions">
        <button
          type="button"
          class="primary-button"
          :disabled="editingDisabled || passwordSaving"
          @click="submitPassword"
        >
          {{ passwordSaving ? '保存中…' : '修改密码' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.profile-edit-row > label {
  flex-shrink: 0;
  color: #98a4b5;
}

.profile-field-input {
  max-width: 380px;
  min-width: 0;
}

.profile-avatar {
  overflow: hidden;
  flex-shrink: 0;
}

.profile-avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.profile-avatar-button {
  margin-top: 22px;
}

.profile-avatar-help {
  margin-top: 12px;
  color: #94a0b2;
  font-size: 11px;
  line-height: 1.8;
}

.profile-stat-error {
  display: flex;
  justify-content: center;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  color: #be5260;
  font-size: 12px;
}

.profile-stat-error button {
  border: 0;
  background: transparent;
  cursor: pointer;
}

.profile-form-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-top: 24px;
}

.profile-form-actions > span {
  color: #94a0b2;
  font-size: 12px;
}

.profile-load-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  color: #be5260;
  padding: 14px;
  background: #fff3f4;
  border-radius: 9px;
}

.profile-avatar-button:disabled {
  opacity: 0.65;
  cursor: not-allowed;
}

@media (max-width: 480px) {
  .profile-edit-row {
    flex-wrap: wrap;
  }

  .profile-field-input {
    max-width: none;
  }

  .profile-form-actions {
    align-items: stretch;
    flex-direction: column;
  }
}
</style>
