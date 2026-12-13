// 获取token,用户信息   存储token,存储用户信息    删除token,用户信息
const TOKEN_KEY = 'token'
const USER_KEY = 'userInfo'

export function getToken() {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(token) {
  localStorage.setItem(TOKEN_KEY, token)
}

export function removeToken() {
  localStorage.removeItem(TOKEN_KEY)
}

export function getUserInfo() {
  const str = localStorage.getItem(USER_KEY)
  if (!str) return null
  try {
    return JSON.parse(str)
  } catch {
    return null
  }
}

// 路由只认可真实登录结果：必须同时有 Token 和完整的用户资料。
export function getSession() {
  if (!getToken()) return null
  const user = getUserInfo()
  if (
    !user ||
    !Number.isSafeInteger(user.id) ||
    user.id <= 0 ||
    !['student', 'admin'].includes(user.role)
  ) {
    return null
  }
  return user
}

export function setUserInfo(userInfo) {
  localStorage.setItem(USER_KEY, JSON.stringify(userInfo))
}

export function removeUserInfo() {
  localStorage.removeItem(USER_KEY)
}

//登出
export function logout() {
  removeToken()
  removeUserInfo()
}
