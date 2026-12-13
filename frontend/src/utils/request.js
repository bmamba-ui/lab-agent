import axios from 'axios'
import { getToken } from './auth'
import { clearLoginData } from './user'
import router from '@/router'

const service = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL,
  timeout: 30000
})

service.interceptors.request.use((config) => {
  const token = getToken()
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

service.interceptors.response.use(
  (res) => {
    const data = res.data
    if (data?.code !== 200) {
      return Promise.reject(new Error(data?.message || '请求失败'))
    }
    return data
  },
  (err) => {
    if (err.response?.status === 401) {
      clearLoginData()
      router.replace('/login')
    }
    return Promise.reject(
      new Error(
        err.response?.data?.message || (err.response ? '请求失败' : '网络异常，请检查后端服务')
      )
    )
  }
)

export default service
