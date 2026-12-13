import { createRouter, createWebHistory } from 'vue-router'
import { getSession } from '@/utils/auth'

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    { path: '/', redirect: '/manager/home' },
    {
      path: '/login',
      name: 'Login',
      component: () => import('@/views/AuthView.vue'),
      meta: { guest: true }
    },
    {
      path: '/register',
      name: 'Register',
      component: () => import('@/views/AuthView.vue'),
      meta: { guest: true }
    },
    {
      path: '/manager',
      component: () => import('@/views/ManagerLayout.vue'),
      meta: { auth: true },
      children: [
        { path: '', redirect: '/manager/home' },
        { path: 'home', name: 'Home', component: () => import('@/views/Home.vue') },
        { path: 'labs', name: 'Labs', component: () => import('@/views/LabsView.vue') },
        { path: 'bookings', name: 'Bookings', component: () => import('@/views/BookingsView.vue') },
        // 旧设备资源地址统一进入真实的实验室列表。
        { path: 'equipment', redirect: '/manager/labs' },
        { path: 'profile', name: 'Profile', component: () => import('@/views/ProfileView.vue') },
        {
          path: 'user',
          name: 'Users',
          component: () => import('@/views/UserView.vue'),
          meta: { admin: true }
        }, //meta.admin 是我们给路由加的标记
        {
          path: 'lab',
          name: 'LabManage',
          component: () => import('@/views/LabManageView.vue'),
          meta: { admin: true }
        },
        {
          path: 'equipment-manage',
          name: 'EquipmentManage',
          component: () => import('@/views/EquipmentManageView.vue'),
          meta: { admin: true }
        },
        {
          path: 'lab-equipment',
          name: 'LabEquipment',
          component: () => import('@/views/LabEquipmentView.vue')
        },
        {
          path: 'reservation-manage',
          name: 'ReservationManage',
          component: () => import('@/views/ReservationManageView.vue'),
          meta: { admin: true }
        },
        {
          path: 'ai',
          name: 'AiChat',
          component: () => import('@/views/AiChatView.vue')
        }
      ]
    },

    { path: '/:pathMatch(.*)*', redirect: '/' }
  ]
})

router.beforeEach((to) => {
  const session = getSession()
  if (to.matched.some((record) => record.meta.auth) && !session) {
    return { path: '/login', query: { redirect: to.fullPath } }
  }
  if (to.meta.admin && session?.role !== 'admin') {
    return '/manager/home'
  }
  if (to.meta.guest && session) return '/manager/home'
})

export default router
