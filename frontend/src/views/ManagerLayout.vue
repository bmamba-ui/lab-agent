<script setup>
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { getAvatarUrl, useUser } from '@/utils/user'

const route = useRoute()
const router = useRouter()
const { userInfo: session, clearLoginData } = useUser()
const avatarUrl = computed(() => getAvatarUrl(session.value?.avatar))
const avatarFailed = ref(false)
watch(avatarUrl, () => {
  avatarFailed.value = false
})
const menuOpen = ref(false)
const active = computed(() => route.path)
const isFullBleedAgent = computed(() => route.name === 'AiChat')
const pageTitle = computed(
  () =>
    ({
      Home: '工作台',
      Labs: '实验室列表',
      Bookings: '我的预约',
      Profile: '个人中心',
      Users: '用户管理',
      LabManage: '实验室管理',
      EquipmentManage: '设备管理',
      LabEquipment: '实验室设备',
      ReservationManage: '预约与协调管理',
      AiChat: 'AI 助手'
    })[route.name] || '工作台'
)
const nav = [
  { path: '/manager/home', label: '工作台', icon: 'House' },
  { path: '/manager/ai', label: 'AI 助手', icon: 'ChatDotRound' },
  { path: '/manager/labs', label: '实验室列表', icon: 'OfficeBuilding' },
  { path: '/manager/bookings', label: '我的预约', icon: 'Calendar' }
]
const adminNav = [
  { path: '/manager/reservation-manage', label: '预约与协调', icon: 'Calendar' },
  { path: '/manager/lab', label: '实验室管理', icon: 'OfficeBuilding' },
  { path: '/manager/equipment-manage', label: '设备管理', icon: 'Monitor' },
  { path: '/manager/user', label: '用户管理', icon: 'User' }
]
function logout() {
  clearLoginData()
  router.replace('/login')
}
</script>

<template>
  <div class="app-shell">
    <div v-if="menuOpen" class="mobile-overlay" @click="menuOpen = false"></div>
    <aside class="sidebar" :class="{ 'sidebar-open': menuOpen }">
      <router-link to="/manager/home" class="sidebar-brand" @click="menuOpen = false">
        <span class="brand-mark">
          <el-icon :size="16"><Grid /></el-icon>
        </span>
        <span>
          <strong>LabSpace</strong>
          <small>智能实验室平台</small>
        </span>
      </router-link>

      <div class="sidebar-section-label">工作空间</div>
      <nav class="sidebar-nav" aria-label="主导航">
        <router-link
          v-for="item in nav"
          :key="item.path"
          :to="item.path"
          :class="{ active: active === item.path }"
          @click="menuOpen = false"
        >
          <el-icon :size="16"><component :is="item.icon" /></el-icon>
          <span>{{ item.label }}</span>
        </router-link>
      </nav>

      <template v-if="session?.role === 'admin'">
        <div class="sidebar-section-label">管理后台</div>
        <nav class="sidebar-nav" aria-label="管理导航">
          <router-link
            v-for="item in adminNav"
            :key="item.path"
            :to="item.path"
            :class="{ active: active === item.path }"
            @click="menuOpen = false"
          >
            <el-icon :size="16"><component :is="item.icon" /></el-icon>
            <span>{{ item.label }}</span>
          </router-link>
        </nav>
      </template>

      <div class="sidebar-bottom">
        <router-link to="/manager/profile" class="sidebar-profile" @click="menuOpen = false">
          <span class="avatar">
            <img
              v-if="avatarUrl && !avatarFailed"
              :src="avatarUrl"
              alt="个人头像"
              @error="avatarFailed = true"
            />
            <template v-else>{{ session?.name?.slice(0, 1) }}</template>
          </span>
          <span>
            <strong>{{ session?.name }}</strong>
            <small>{{ session?.role === 'admin' ? '管理员' : '学生' }}</small>
          </span>
          <el-icon><ArrowRight /></el-icon>
        </router-link>
      </div>
    </aside>

    <div class="main-area">
      <header class="topbar">
        <button class="menu-toggle" aria-label="打开菜单" @click="menuOpen = true">
          <el-icon :size="20"><Menu /></el-icon>
        </button>
        <div class="breadcrumb">
          <span>LabSpace</span>
          <el-icon><ArrowRight /></el-icon>
          <strong>{{ pageTitle }}</strong>
        </div>
        <div class="topbar-right">
          <span class="today-date">{{
            new Intl.DateTimeFormat('zh-CN', {
              year: 'numeric',
              month: 'long',
              day: 'numeric'
            }).format(new Date())
          }}</span>
          <router-link to="/manager/profile" class="top-avatar" :title="session?.name">
            <img
              v-if="avatarUrl && !avatarFailed"
              :src="avatarUrl"
              alt="个人头像"
              @error="avatarFailed = true"
            />
            <template v-else>{{ session?.name?.slice(0, 1) }}</template>
          </router-link>
          <button class="logout-button" @click="logout" title="退出登录">
            <el-icon :size="15"><SwitchButton /></el-icon>
            <span>退出</span>
          </button>
        </div>
      </header>
      <main class="page-content" :class="{ 'page-content--flush': isFullBleedAgent }">
        <router-view />
      </main>
    </div>
  </div>
</template>

<style scoped>
.avatar,
.top-avatar {
  overflow: hidden;
}

.avatar img,
.top-avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
</style>
