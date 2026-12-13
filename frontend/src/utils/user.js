import { ref } from 'vue'
import { getSession, setToken, setUserInfo, logout } from './auth.js'

// ref(...)：Vue 提供的一个“会通知页面更新的盒子”。盒子中的数据通过 .value 读取或修改。
// 改了 .value，使用它的页面就会更新
const userInfo = ref(getSession())

// 手动退出和登录过期共用，浏览器记录和页面状态一起清空。
export function clearLoginData() {
  logout()
  userInfo.value = null
}

export function getAvatarUrl(avatar) {
  if (!avatar) return ''
  try {
    return new URL(avatar, import.meta.env.VITE_API_BASE_URL || window.location.origin).href
  } catch {
    return ''
  }
}

export function useUser() {
  function saveLoginData(data) {
    if (
      typeof data?.token !== 'string' ||
      !data.token.trim() ||
      !Number.isSafeInteger(data.user?.id) ||
      data.user.id <= 0 ||
      !['student', 'admin'].includes(data.user.role)
    ) {
      throw new Error('登录结果不完整，请重试')
    }
    //把token保存在浏览器中
    setToken(data.token)
    //把用户资料保存在浏览器中
    setUserInfo(data.user)
    //更新页面上的用户信息
    userInfo.value = data.user
  }
  //用户资料变了，修改用户
  function updateUser(user) {
    setUserInfo(user)
    userInfo.value = user
  }
  //从浏览器里再读一遍重新读取用户
  function reloadUser() {
    userInfo.value = getSession()
  }
  return {
    userInfo,
    saveLoginData,
    updateUser,
    reloadUser,
    clearLoginData
  }
}
