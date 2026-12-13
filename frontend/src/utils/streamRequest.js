import { getToken } from '@/utils/auth'
import { clearLoginData } from '@/utils/user'
import router from '@/router'

const baseURL = import.meta.env.VITE_API_BASE_URL || ''

async function post(url, data, options = {}) {
  const token = getToken()

  const headers = {
    'Content-Type': 'application/json',
    Accept: 'text/event-stream'
  }

  if (token) {
    headers.Authorization = `Bearer ${token}`
  }

  const response = await fetch(`${baseURL}${url}`, {
    method: 'POST',
    headers: headers,
    body: JSON.stringify(data),
    signal: options.signal
  })

  if (response.status === 401) {
    clearLoginData()
    router.replace('/login')
    throw new Error('登录状态已失效，请重新登录')
  }

  if (!response.ok) {
    throw new Error(`请求失败，HTTP状态码：${response.status}`)
  }

  const contentType = response.headers.get('content-type') || ''

  if (!contentType.includes('text/event-stream')) {
    throw new Error('接口没有返回SSE事件流')
  }

  if (!response.body) {
    throw new Error('未收到响应数据流')
  }

  return response
}
// 读取后端不断发送的 SSE 事件
async function readEvents(response, onEvent) {
  // reader：从响应中一段一段地读取数据
  const reader = response.body.getReader()

  // 后端传来的是字节，需要转换成文字
  const decoder = new TextDecoder('utf-8')

  // 暂存还没有接收完整的内容
  let buffer = ''

  try {
    while (true) {
      const { value, done } = await reader.read()

      if (done) {
        throw new Error('连接已结束，但没有收到回答完成的通知')
      }

      // 把这次收到的文字拼到暂存区
      buffer += decoder.decode(value, { stream: true })

      // 后端用一个空行分隔不同事件
      const frames = buffer.split(/\r?\n\r?\n/)

      // 最后一段可能还不完整，留到下一次继续拼接
      buffer = frames.pop()

      for (const frame of frames) {
        const dataLines = []

        for (const line of frame.split(/\r?\n/)) {
          if (line.startsWith('data:')) {
            dataLines.push(line.slice(5).trimStart())
          }
        }

        // 跳过没有正文的事件，例如心跳注释
        if (dataLines.length === 0) continue

        // 把 JSON 文字转换成 JavaScript 对象
        const event = JSON.parse(dataLines.join('\n'))

        // 把事件交给聊天页面处理
        await onEvent(event)

        if (event.type === 'error') {
          throw new Error(event.message || 'AI 处理失败')
        }

        if (event.type === 'done') {
          return
        }
      }
    }
  } finally {
    try {
      await reader.cancel()
    } catch {
      // 连接已经关闭时，无需再次处理清理异常
    }

    reader.releaseLock()
  }
}
// post()       → 发起请求，取得响应
// readEvents() → 持续读取响应，解析事件
export default {
  post,
  readEvents
}
