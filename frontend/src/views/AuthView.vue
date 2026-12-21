<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { loginApi, registerApi } from '@/api/auth'
import { useUser } from '@/utils/user'

const route = useRoute()
const router = useRouter()
const { saveLoginData } = useUser()
const isRegister = computed(() => route.name === 'Register')
const form = reactive({ name: '', username: '', email: '', password: '', confirm: '' })
const loading = ref(false)
const error = ref('')
const showPassword = ref(false)
watch(
  () => route.name,
  () => {
    error.value = ''
    form.password = ''
    form.confirm = ''
  }
)

async function submit() {
  if (loading.value) return
  error.value = ''
  if (isRegister.value && !form.name.trim()) return (error.value = '请输入姓名')
  if (isRegister.value && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(form.email.trim()))
    return (error.value = '请输入有效的邮箱地址')
  if (!form.username.trim()) return (error.value = '请输入账号')
  if (!form.password || (isRegister.value && form.password.length < 6))
    return (error.value = isRegister.value ? '密码至少需要 6 位' : '请输入密码')
  if (isRegister.value && form.password !== form.confirm)
    return (error.value = '两次输入的密码不一致')
  loading.value = true
  let registered = false
  try {
    if (isRegister.value) {
      const credentials = { username: form.username.trim(), password: form.password }
      await registerApi({ ...credentials, name: form.name.trim(), email: form.email.trim() })
      registered = true
      const res = await loginApi(credentials)
      saveLoginData(res.data)
      ElMessage.success('注册成功，欢迎加入')
    } else {
      const res = await loginApi({ username: form.username.trim(), password: form.password })
      saveLoginData(res.data)
      ElMessage.success('登录成功')
    }
    const redirect =
      typeof route.query.redirect === 'string' && route.query.redirect.startsWith('/manager/')
        ? route.query.redirect
        : '/manager/home'
    await router.replace(redirect)
  } catch (err) {
    error.value = registered
      ? `注册成功，但自动登录失败：${err.message || '请前往登录页重试'}`
      : err.message || '操作失败，请重试'
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <main class="auth-centered-page">
    <div class="auth-centered-shell">
      <router-link class="auth-top-brand" to="/login">
        <span class="brand-mark">
          <el-icon :size="17"><Grid /></el-icon>
        </span>
        <span>智研 LabSpace</span>
      </router-link>

      <section class="auth-card">
        <div class="auth-card-head">
          <h1>{{ isRegister ? '创建账号' : '欢迎回来' }}</h1>
          <p>
            {{
              isRegister
                ? '创建你的实验室账号，开始使用智能预约与调度助手。'
                : '登录智研 LabSpace，管理你的实验室预约与 AI 助手。'
            }}
          </p>
        </div>

        <form class="auth-form" @submit.prevent="submit">
          <label v-if="isRegister" class="field-label">
            姓名
            <input
              v-model="form.name"
              type="text"
              autocomplete="name"
              placeholder="请输入姓名"
              maxlength="30"
            />
          </label>
          <label class="field-label">
            账号
            <input
              v-model="form.username"
              type="text"
              autocomplete="username"
              :placeholder="isRegister ? '设置登录账号' : '请输入账号'"
              maxlength="50"
            />
          </label>
          <label v-if="isRegister" class="field-label">
            邮箱地址
            <input
              v-model="form.email"
              type="email"
              autocomplete="email"
              placeholder="name@example.com"
            />
          </label>
          <label class="field-label">
            密码
            <span class="password-input">
              <input
                v-model="form.password"
                :type="showPassword ? 'text' : 'password'"
                :autocomplete="isRegister ? 'new-password' : 'current-password'"
                :placeholder="isRegister ? '至少 6 位密码' : '请输入密码'"
              />
              <button
                type="button"
                @click="showPassword = !showPassword"
                :aria-label="showPassword ? '隐藏密码' : '显示密码'"
              >
                <el-icon><View v-if="!showPassword" /><Hide v-else /></el-icon>
              </button>
            </span>
          </label>
          <label v-if="isRegister" class="field-label">
            确认密码
            <input
              v-model="form.confirm"
              type="password"
              autocomplete="new-password"
              placeholder="再次输入密码"
            />
          </label>
          <p v-if="error" class="form-error" role="alert">{{ error }}</p>
          <button class="primary-button auth-submit" type="submit" :disabled="loading">
            {{ loading ? '请稍候…' : isRegister ? '注册并进入' : '登录' }}
            <el-icon><Right /></el-icon>
          </button>
        </form>

        <p class="auth-switch">
          {{ isRegister ? '已有账号？' : '还没有账号？' }}
          <router-link :to="isRegister ? '/login' : '/register'">
            {{ isRegister ? '立即登录' : '免费注册' }}
          </router-link>
        </p>
      </section>

      <div class="auth-footer-meta">
        <span>智能约束规划</span>
        <span>·</span>
        <span>多模态排期理解</span>
        <span>·</span>
        <span>主动提醒与审批闭环</span>
      </div>
    </div>
  </main>
</template>
