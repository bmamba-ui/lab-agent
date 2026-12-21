<script setup>
import { computed, onMounted, reactive, ref, watch, nextTick } from 'vue'
import request from '@/utils/request'
import { ElMessage, ElMessageBox } from 'element-plus'
import MarkdownIt from 'markdown-it'
import DOMPurify from 'dompurify'
import streamRequest from '@/utils/streamRequest'

const markdown = new MarkdownIt({
  html: false,
  breaks: true
})

function renderMarkdown(content) {
  const html = markdown.render(content || '')
  return DOMPurify.sanitize(html)
}

// 会话列表与当前会话
const sessions = ref([])
const loadingSessions = ref(false)
const currentSessionId = ref(null)

// 聊天消息与输入框
const inputText = ref('')
const chatMessages = ref([])
const chatContainer = ref(null)

// 流式与提交状态
const sending = ref(false)
const submittingReservation = ref(false)
const submittingCancellation = ref(false)
const submittingCoordination = ref(false)
const selectingRecommendation = ref(false)
const uploadingAttachments = ref(false)
const draggingFiles = ref(false)
const fileInputRef = ref(null)
const pendingAttachments = ref([])
let abortController = null

const API_BASE = (import.meta.env.VITE_API_BASE_URL || '').replace(/\/$/, '')
const ATTACHMENT_ACCEPT =
  '.pdf,.doc,.docx,.ppt,.pptx,.xls,.xlsx,.md,.txt,.csv,.jpg,.jpeg,.png,.webp,.gif'

function resolveAssetUrl(url) {
  if (!url) return ''
  if (/^https?:\/\//i.test(url)) return url
  return `${API_BASE}${url}`
}

function formatFileSize(bytes) {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function triggerFilePicker() {
  if (isBusy()) return
  fileInputRef.value?.click()
}

async function uploadFiles(fileList) {
  const files = Array.from(fileList || []).filter(Boolean)
  if (!files.length) return
  const remainingSlots = 5 - pendingAttachments.value.length
  if (remainingSlots <= 0) {
    ElMessage.warning('单次对话最多附带 5 个文件或图片')
    return
  }
  const toUpload = files.slice(0, remainingSlots)
  if (files.length > remainingSlots) {
    ElMessage.warning(`单次最多附带 5 个附件，已截取前 ${remainingSlots} 个`)
  }
  uploadingAttachments.value = true
  try {
    for (const file of toUpload) {
      const formData = new FormData()
      formData.append('file', file)
      if (inputText.value.trim()) {
        formData.append('hint', inputText.value.trim().slice(0, 200))
      }
      const res = await request.post('/api/ai/attachments/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: 60000
      })
      if (res.data) {
        pendingAttachments.value.push(res.data)
        if (res.data.parseStatus === 'error' || res.data.parseStatus === 'unsupported') {
          ElMessage.warning(res.data.errorMessage || `${file.name} 解析不完整`)
        }
      }
    }
  } catch (error) {
    ElMessage.error(error.message || '附件上传失败')
  } finally {
    uploadingAttachments.value = false
    if (fileInputRef.value) fileInputRef.value.value = ''
  }
}

function handleFileInputChange(event) {
  uploadFiles(event.target?.files)
}

function handlePasteFiles(event) {
  const items = event.clipboardData?.items
  if (!items?.length) return
  const pastedFiles = []
  for (const item of items) {
    if (item.kind === 'file') {
      const f = item.getAsFile()
      if (f) pastedFiles.push(f)
    }
  }
  if (pastedFiles.length) {
    event.preventDefault()
    uploadFiles(pastedFiles)
  }
}

function handleDropFiles(event) {
  draggingFiles.value = false
  if (isBusy()) return
  const files = event.dataTransfer?.files
  if (files?.length) {
    uploadFiles(files)
  }
}

async function removePendingAttachment(att) {
  if (uploadingAttachments.value) return
  pendingAttachments.value = pendingAttachments.value.filter((a) => a.id !== att.id)
  try {
    await request.delete(`/api/ai/attachments/${att.id}`)
  } catch {
    // 忽略已删除或网络抖动
  }
}

// 待确认草稿及其关联的 MySQL 消息 ID（用于跨刷新恢复和状态回写）
const pendingReservation = ref(null)
const pendingCancellation = ref(null)
const pendingCoordination = ref(null)
const pendingMessageId = ref(null)
const activePlanId = ref(null)
const retryingOriginal = computed(() => !!pendingMessageId.value && chatMessages.value.some(
  (m) => m.planning?.recovery?.draftMessageId === pendingMessageId.value
))

function closeRecovery(draftId) {
  const current = chatMessages.value.find((m) => m.id === activePlanId.value)
  if (current?.planning?.recovery?.draftMessageId === draftId) activePlanId.value = null
}

function showRecovery(error) {
  const reply = error?.data?.recoveryMessage
  if (!reply?.id || !reply.planning?.recovery) return false
  if (!chatMessages.value.some((m) => m.id === reply.id)) {
    chatMessages.value.push({ ...reply, progressText: '', failed: false })
  }
  activePlanId.value = reply.recommendations?.length ? reply.id : null
  nextTick(() => {
    chatContainer.value?.querySelector('[data-recovery="' + reply.id + '"]')
      ?.scrollIntoView({ block: 'nearest' })
  })
  ElMessage.warning(reply.recommendations?.length ? '原方案未提交，请核对备选' : '原方案未提交，请调整条件')
  return true
}

// 跨会话长期记忆抽屉状态
const memoryDrawerVisible = ref(false)
const loadingMemory = ref(false)
const savingMemory = ref(false)

// 主动式后台任务与站内通知抽屉状态
const proactiveDrawerVisible = ref(false)
const proactiveTab = ref('notifications')
const loadingProactive = ref(false)
const proactiveTasks = ref([])
const proactiveNotifications = ref([])
const unreadNotificationCount = ref(0)

async function refreshProactiveData(silent = false) {
  if (!silent) loadingProactive.value = true
  try {
    const [tasksRes, notifRes] = await Promise.all([
      request.get('/api/ai/tasks'),
      request.get('/api/ai/notifications')
    ])
    proactiveTasks.value = tasksRes.data?.list || []
    proactiveNotifications.value = notifRes.data?.list || []
    unreadNotificationCount.value = notifRes.data?.unreadCount || 0
  } catch (error) {
    if (!silent) ElMessage.error(error.message || '加载后台任务与提醒失败')
  } finally {
    if (!silent) loadingProactive.value = false
  }
}

async function openProactiveDrawer() {
  proactiveDrawerVisible.value = true
  await refreshProactiveData(false)
}

async function operateProactiveTask(taskId, action) {
  try {
    const res = await request.post(`/api/ai/tasks/${taskId}/${action}`)
    ElMessage.success(res.message || '操作成功')
    await refreshProactiveData(false)
  } catch (error) {
    ElMessage.error(error.message || '操作后台任务失败')
  }
}

async function markNotificationAsRead(notificationId) {
  try {
    await request.post(`/api/ai/notifications/${notificationId}/read`)
    await refreshProactiveData(false)
  } catch (error) {
    ElMessage.error(error.message || '标记已读失败')
  }
}

async function markAllNotificationsAsRead() {
  try {
    const res = await request.post('/api/ai/notifications/read-all')
    ElMessage.success(res.message || '已全部标记为已读')
    await refreshProactiveData(false)
  } catch (error) {
    ElMessage.error(error.message || '操作失败')
  }
}
const memoryForm = reactive({
  enabled: true,
  auto_learn: true,
  preferred_lab: '',
  preferred_equipment: '',
  preferred_period: '',
  usual_duration: null,
  default_remark: '',
  custom_notes: ''
})

async function openMemoryDrawer() {
  memoryDrawerVisible.value = true
  loadingMemory.value = true
  try {
    const res = await request.get('/api/ai/memory')
    const d = res.data || {}
    memoryForm.enabled = d.enabled ?? true
    memoryForm.auto_learn = d.autoLearn ?? true
    memoryForm.preferred_lab = d.preferredLab || ''
    memoryForm.preferred_equipment = d.preferredEquipment || ''
    memoryForm.preferred_period = d.preferredPeriod || ''
    memoryForm.usual_duration = d.usualDuration ?? null
    memoryForm.default_remark = d.defaultRemark || ''
    memoryForm.custom_notes = d.customNotes || ''
  } catch (error) {
    ElMessage.error(error.message || '加载偏好记忆失败')
  } finally {
    loadingMemory.value = false
  }
}

async function saveMemoryForm() {
  savingMemory.value = true
  try {
    await request.put('/api/ai/memory', {
      enabled: memoryForm.enabled,
      auto_learn: memoryForm.auto_learn,
      preferred_lab: memoryForm.preferred_lab || null,
      preferred_equipment: memoryForm.preferred_equipment || null,
      preferred_period: memoryForm.preferred_period || null,
      usual_duration: memoryForm.usual_duration ? Number(memoryForm.usual_duration) : null,
      default_remark: memoryForm.default_remark || null,
      custom_notes: memoryForm.custom_notes || null
    })
    ElMessage.success('偏好记忆已保存')
    memoryDrawerVisible.value = false
  } catch (error) {
    ElMessage.error(error.message || '保存失败')
  } finally {
    savingMemory.value = false
  }
}

async function clearMemoryForm() {
  try {
    await ElMessageBox.confirm('确定清空你的全部跨会话预约偏好吗？', '清空偏好记忆', {
      confirmButtonText: '清空',
      cancelButtonText: '取消',
      type: 'warning'
    })
    savingMemory.value = true
    await request.delete('/api/ai/memory')
    memoryForm.preferred_lab = ''
    memoryForm.preferred_equipment = ''
    memoryForm.preferred_period = ''
    memoryForm.usual_duration = null
    memoryForm.default_remark = ''
    memoryForm.custom_notes = ''
    ElMessage.success('偏好记忆已清空')
    for (const msg of chatMessages.value) msg.requiresMemoryClearConfirmation = false
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(error?.message || '未能清空偏好，请稍后重试')
    }
  } finally {
    savingMemory.value = false
  }
}

function isBusy() {
  return (
    sending.value ||
    submittingReservation.value ||
    submittingCancellation.value ||
    submittingCoordination.value ||
    selectingRecommendation.value ||
    uploadingAttachments.value
  )
}

// 加载当前登录用户的历史会话列表
async function loadSessions(autoSelectFirst = false) {
  loadingSessions.value = true
  try {
    const res = await request.get('/api/ai/sessions')
    sessions.value = res.data || []
    if (autoSelectFirst && sessions.value.length > 0 && !currentSessionId.value) {
      await selectSession(sessions.value[0].id)
    }
  } catch (error) {
    ElMessage.error(error.message || '加载历史会话失败')
  } finally {
    loadingSessions.value = false
  }
}

// 点击切换历史会话，并从 MySQL 还原气泡和未处理的待确认卡片
async function selectSession(sessionId) {
  if (isBusy()) return
  try {
    const res = await request.get(`/api/ai/sessions/${sessionId}/messages`)
    currentSessionId.value = sessionId
    const list = res.data?.messages || []
    chatMessages.value = list.map((m) => ({
      id: m.id,
      role: m.role,
      content: m.content,
      sources: m.sources || [],
      toolSteps: m.toolSteps || [],
      recommendations: m.recommendations || [],
      charts: m.charts || [],
      attachments: m.attachments || [],
      planning: m.planning,
      progressText: '',
      failed: false
    }))

    const latestPlanOrDraft = list.findLast((m) => m.recommendationsUpdated || m.draftStatus)
    activePlanId.value = latestPlanOrDraft?.recommendations?.length ? latestPlanOrDraft.id : null

    // 查找会话中最新一条待确认（pending）草稿卡片，避免普通追问后刷新丢失
    pendingReservation.value = null
    pendingCancellation.value = null
    pendingCoordination.value = null
    pendingMessageId.value = null
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const m = list[i]
      if (m && m.role === 'assistant' && m.draftStatus === 'pending') {
        pendingReservation.value = m.reservationDraft || null
        pendingCancellation.value = m.cancellationDraft || null
        pendingCoordination.value = m.coordinationDraft || null
        pendingMessageId.value = m.id
        break
      }
    }
  } catch (error) {
    ElMessage.error(error.message || '加载会话记录失败')
  }
}

// 重命名会话
async function renameSession(session) {
  if (isBusy()) return
  try {
    const { value } = await ElMessageBox.prompt('请输入新的会话标题', '重命名会话', {
      inputValue: session.title,
      confirmButtonText: '确定',
      cancelButtonText: '取消',
      inputValidator: (val) => (val && val.trim() ? true : '标题不能为空')
    })
    const newTitle = value.trim()
    await request.put(`/api/ai/sessions/${session.id}`, { title: newTitle })
    session.title = newTitle
    ElMessage.success('已重命名')
  } catch {
    // 用户取消弹窗，不做处理
  }
}

// 删除会话（同步清理 MySQL 和 PostgreSQL 存档）
async function removeSession(session) {
  if (isBusy()) return
  try {
    await ElMessageBox.confirm(`确定删除会话「${session.title}」吗？删除后无法恢复。`, '删除会话', {
      confirmButtonText: '删除',
      cancelButtonText: '取消',
      type: 'warning'
    })
    await request.delete(`/api/ai/sessions/${session.id}`)
    sessions.value = sessions.value.filter((s) => s.id !== session.id)
    if (currentSessionId.value === session.id) {
      startNewChat()
    }
    ElMessage.success('会话已删除')
  } catch {
    // 用户取消或报错
  }
}

async function dismissDraft() {
  if (isBusy()) return
  const msgId = pendingMessageId.value
  try {
    if (msgId) {
      await request.post(`/api/ai/messages/${msgId}/dismiss-draft`)
      closeRecovery(msgId)
    }
    pendingReservation.value = null
    pendingCancellation.value = null
    pendingCoordination.value = null
    pendingMessageId.value = null
  } catch (error) {
    ElMessage.error(error.message || '取消草稿失败')
  }
}

function handleStreamEvent(event, assistantMessage) {
  if (event.type === 'status') {
    assistantMessage.progressText = event.message
  } else if (event.type === 'token') {
    assistantMessage.content += event.content
    assistantMessage.progressText = ''
  } else if (event.type === 'tool_start') {
    // 若模型在调用工具前吐出了中间过渡语，工具启动时清空正文，确保气泡只保留最终回答
    assistantMessage.content = ''
    assistantMessage.progressText = event.message
    assistantMessage.toolSteps.push(event.message)
  } else if (event.type === 'tool_end') {
    assistantMessage.progressText = event.message
    assistantMessage.toolSteps.push(event.message)
  } else if (event.type === 'done') {
    if (typeof event.content === 'string' && event.content) {
      assistantMessage.content = event.content
    }
    assistantMessage.progressText = ''
    assistantMessage.sources = event.sources || []
    assistantMessage.toolSteps = event.toolSteps || []
    assistantMessage.recommendations = event.recommendations || []
    assistantMessage.charts = event.charts || []
    assistantMessage.planning = event.planning
    if (event.planning?.replan) {
      pendingReservation.value = null
      pendingCancellation.value = null
      pendingCoordination.value = null
      pendingMessageId.value = null
    }
    assistantMessage.id = event.messageId || null
    assistantMessage.requiresMemoryClearConfirmation = !!event.requiresMemoryClearConfirmation
    if (
      event.recommendationsUpdated ||
      event.reservationDraft ||
      event.cancellationDraft ||
      event.coordinationDraft
    ) {
      activePlanId.value = event.recommendations?.length ? event.messageId : null
    }

    if (event.sessionId) {
      currentSessionId.value = event.sessionId
    }

    if (event.reservationDraft || event.cancellationDraft || event.coordinationDraft) {
      pendingReservation.value = event.reservationDraft || null
      pendingCancellation.value = event.cancellationDraft || null
      pendingCoordination.value = event.coordinationDraft || null
      pendingMessageId.value = event.messageId || null
    }
  }
}

async function confirmCancellation() {
  if (!pendingCancellation.value || !pendingMessageId.value || isBusy()) return
  const msgId = pendingMessageId.value
  submittingCancellation.value = true
  try {
    // 由后端单事务执行真实取消、生成权威回执并落盘 Outbox 同步 Agent 记忆
    const result = await request.post(`/api/ai/messages/${msgId}/confirm-draft`)
    pendingCancellation.value = null
    pendingMessageId.value = null
    if (result.data?.receipt) {
      chatMessages.value.push({
        id: result.data.receiptMessageId || undefined,
        role: 'assistant',
        content: result.data.receipt
      })
    }
    ElMessage.success(
      result.data?.checkpointSynced === false
        ? `${result.message}（对话记忆将自动补偿同步）`
        : result.message
    )
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    submittingCancellation.value = false
  }
}

async function confirmReservation() {
  if (!pendingReservation.value || !pendingMessageId.value || isBusy()) return
  const msgId = pendingMessageId.value
  submittingReservation.value = true
  try {
    // 由后端单事务执行校验、行锁建单、幂等绑定、生成权威回执并落盘 Outbox 同步 Agent 记忆
    const result = await request.post(`/api/ai/messages/${msgId}/confirm-draft`)
    closeRecovery(msgId)
    pendingReservation.value = null
    pendingMessageId.value = null
    if (result.data?.receipt) {
      chatMessages.value.push({
        id: result.data.receiptMessageId || undefined,
        role: 'assistant',
        content: result.data.receipt
      })
    }
    ElMessage.success(
      result.data?.checkpointSynced === false
        ? `${result.message}（对话记忆将自动补偿同步）`
        : result.message
    )
  } catch (error) {
    if (!showRecovery(error)) ElMessage.error(error.message)
  } finally {
    submittingReservation.value = false
  }
}

async function confirmCoordination() {
  if (!pendingCoordination.value || !pendingMessageId.value || isBusy()) return
  const msgId = pendingMessageId.value
  submittingCoordination.value = true
  try {
    const result = await request.post(`/api/ai/messages/${msgId}/confirm-draft`)
    pendingCoordination.value = null
    pendingMessageId.value = null
    if (result.data?.receipt) {
      chatMessages.value.push({
        id: result.data.receiptMessageId || undefined,
        role: 'assistant',
        content: result.data.receipt
      })
    }
    ElMessage.success(
      result.data?.checkpointSynced === false
        ? `${result.message}（对话记忆将自动补偿同步）`
        : result.message
    )
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    submittingCoordination.value = false
  }
}

async function selectRecommendationPlan(messageId, rec) {
  if (!messageId || !rec || isBusy()) return
  selectingRecommendation.value = true
  try {
    const res = await request.post(`/api/ai/messages/${messageId}/select-recommendation`, {
      rank: rec.rank,
      candidate_id: rec.candidate_id,
      remark: ''
    })
    activePlanId.value = null
    const draftMsg = res.data?.message
    if (draftMsg) {
      chatMessages.value.push({
        id: draftMsg.id,
        role: draftMsg.role,
        content: draftMsg.content,
        sources: draftMsg.sources || [],
        toolSteps: draftMsg.toolSteps || [],
        recommendations: [],
        progressText: '',
        failed: false
      })
    }
    pendingReservation.value = res.data?.reservationDraft || null
    pendingCancellation.value = null
    pendingCoordination.value = null
    pendingMessageId.value = res.data?.messageId || null
    ElMessage.success(res.message || '已生成待确认预约卡片')
  } catch (error) {
    if (!showRecovery(error)) ElMessage.error(error.message || '选择方案失败')
  } finally {
    selectingRecommendation.value = false
  }
}

function startNewChat() {
  if (isBusy()) return
  currentSessionId.value = null
  activePlanId.value = null
  pendingReservation.value = null
  pendingCancellation.value = null
  pendingCoordination.value = null
  pendingAttachments.value = []
  pendingMessageId.value = null
  chatMessages.value = []
  inputText.value = ''
}

function stopGenerating() {
  if (abortController) {
    abortController.abort()
  }
}

watch(
  () => chatMessages.value,
  async () => {
    await nextTick()
    const container = chatContainer.value
    if (container) {
      container.scrollTop = container.scrollHeight
    }
  },
  { deep: true }
)

async function sendMessage() {
  const content = inputText.value.trim()
  const attached = [...pendingAttachments.value]
  if ((!content && attached.length === 0) || isBusy()) return

  const displayContent =
    content ||
    `我上传了附件（${attached
      .slice(0, 3)
      .map((a) => a.filename)
      .join('、')}），请结合附件内容帮我分析并给出下一步建议。`

  chatMessages.value.push({
    role: 'user',
    content: displayContent,
    attachments: attached
  })

  inputText.value = ''
  pendingAttachments.value = []
  sending.value = true

  const assistantMessage = reactive({
    id: null,
    role: 'assistant',
    content: '',
    progressText: '正在连接...',
    sources: [],
    toolSteps: [],
    recommendations: [],
    charts: [],
    failed: false
  })
  chatMessages.value.push(assistantMessage)

  abortController = new AbortController()
  try {
    // 新版持久化协议：传 session_id、本轮 message 及可选多模态 attachment_ids
    const payload = { message: content }
    if (attached.length > 0) {
      payload.attachment_ids = attached.map((a) => a.id)
    }
    if (currentSessionId.value !== null) {
      payload.session_id = currentSessionId.value
    }

    const response = await streamRequest.post('/api/ai/chat/stream', payload, {
      signal: abortController.signal
    })

    await streamRequest.readEvents(response, (event) => {
      handleStreamEvent(event, assistantMessage)
    })

    // 刷新左侧会话列表（新会话标题或排序更新）与主动提醒未读数
    await loadSessions(false)
    refreshProactiveData(true)
  } catch (error) {
    if (error.name === 'AbortError') {
      assistantMessage.progressText = '已停止生成'
      ElMessage.info('已停止生成')
    } else {
      assistantMessage.failed = true
      assistantMessage.progressText = '回答未完成，请重新发送问题。'
      ElMessage.error(error.message || '获取回答失败')
    }
  } finally {
    sending.value = false
    abortController = null
  }
}

onMounted(() => {
  loadSessions(true)
  refreshProactiveData(true)
})
</script>

<template>
  <div>
    <div class="page-heading">
      <div>
        <span class="section-kicker">AI ASSISTANT</span>
        <h1>AI 助手</h1>
        <p>支持多会话记忆恢复、规章手册检索、资源查询与预约确认。</p>
      </div>

      <div class="heading-actions">
        <button type="button" class="secondary-button" :disabled="isBusy()" @click="openProactiveDrawer">
          监控与提醒{{ unreadNotificationCount > 0 ? ` (${unreadNotificationCount})` : '' }}
        </button>
        <button type="button" class="secondary-button" :disabled="isBusy()" @click="openMemoryDrawer">
          偏好记忆
        </button>
        <button type="button" class="primary-button" :disabled="isBusy()" @click="startNewChat">
          + 新对话
        </button>
      </div>
    </div>

    <div class="chat-layout">
      <!-- 左侧历史会话栏 -->
      <aside class="surface-card session-sidebar">
        <div class="sidebar-header">
          <strong>历史对话</strong>
          <span class="session-count">{{ sessions.length }}</span>
        </div>

        <p v-if="loadingSessions && sessions.length === 0" class="sidebar-empty">加载中...</p>
        <p v-else-if="sessions.length === 0" class="sidebar-empty">暂无历史对话</p>

        <ul v-else class="session-list">
          <li
            v-for="s in sessions"
            :key="s.id"
            class="session-item"
            :class="{ active: s.id === currentSessionId }"
            @click="selectSession(s.id)"
          >
            <span class="session-title" :title="s.title">{{ s.title }}</span>
            <span class="session-actions" @click.stop>
              <button
                type="button"
                class="icon-btn"
                title="重命名"
                :disabled="isBusy()"
                @click="renameSession(s)"
              >
                改
              </button>
              <button
                type="button"
                class="icon-btn danger"
                title="删除"
                :disabled="isBusy()"
                @click="removeSession(s)"
              >
                删
              </button>
            </span>
          </li>
        </ul>
      </aside>

      <!-- 右侧主聊天面板 -->
      <div
        class="surface-card chat-panel"
        :class="{ 'chat-panel-dragging': draggingFiles }"
        @dragover.prevent="draggingFiles = true"
        @dragleave.self="draggingFiles = false"
        @drop.prevent="handleDropFiles"
      >
        <div ref="chatContainer" class="chat-messages">
          <p v-if="chatMessages.length === 0" class="empty-message">
            有什么预约或设备使用问题，发消息问我吧。
          </p>

          <div
            v-for="(message, index) in chatMessages"
            :key="message.id || index"
            class="chat-message"
            :class="{ 'chat-message-user': message.role === 'user' }"
          >
            <div class="message-content">
              <p
                v-if="message.role === 'assistant' && message.progressText"
                class="message-progress"
              >
                {{ message.progressText }}
              </p>
              <strong class="message-role">{{ message.role === 'user' ? '我' : 'AI 助手' }}</strong>
              <div
                v-if="message.role === 'assistant'"
                class="message-bubble markdown-body"
                v-html="renderMarkdown(message.content)"
              ></div>

              <p v-else class="message-bubble">{{ message.content }}</p>

              <div v-if="message.role === 'user' && message.attachments?.length" class="message-attachments">
                <div
                  v-for="att in message.attachments"
                  :key="att.id"
                  class="message-attachment-item"
                  :title="att.previewText || att.filename"
                >
                  <a
                    v-if="att.modality === 'image'"
                    :href="resolveAssetUrl(att.url)"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="att-thumb-link"
                  >
                    <img
                      :src="resolveAssetUrl(att.url)"
                      :alt="att.filename"
                      class="att-thumb"
                    />
                  </a>
                  <div class="att-info">
                    <span class="att-name">{{ att.filename }}</span>
                    <small class="att-meta">
                      {{ att.modality === 'image' ? '图片' : att.extension.toUpperCase().replace('.', '') }}
                      ·
                      {{
                        att.parseStatus === 'parsed'
                          ? '已解析'
                          : att.parseStatus === 'partial'
                            ? '部分解析'
                            : '未解析'
                      }}
                    </small>
                  </div>
                </div>
              </div>

              <el-button
                v-if="message.requiresMemoryClearConfirmation && index === chatMessages.length - 1"
                type="danger"
                plain
                :disabled="isBusy() || savingMemory"
                @click="clearMemoryForm"
              >
                清空偏好
              </el-button>

              <div v-if="message.planning?.recovery" class="recovery-summary"
                   :data-recovery="message.id" role="status">
                <strong>{{ message.planning.recovery.date }} · 原方案未提交</strong>
                <span v-if="message.recommendations?.length">
                  选择备选只会生成待确认草稿，核对后再提交。
                </span>
                <span v-else>没有符合全部条件的备选。请告诉我可以调整哪项要求。</span>
              </div>
              <section v-if="message.planning?.availability?.length" class="plan-summary">
                <strong>{{ message.planning.query.date_mode === 'all' ? '每天都约' : '任选一天' }}</strong>
                <span v-for="d in message.planning.availability" :key="d.date"
                      :class="{ unavailable: !d.count }" :title="d.reason">
                  {{ d.date }} · {{ d.count ? '单日可选 ' + d.count : '无可用时段' }}
                </span>
                <p v-if="!message.recommendations?.length && !message.planning.recovery">{{ message.planning.message }}</p>
              </section>
              <!-- 结构化智能推荐卡片 -->
              <div
                v-if="message.role === 'assistant' && message.recommendations?.length"
                class="recommendation-grid"
              >
                <div
                  v-for="rec in message.recommendations"
                  :key="`${message.id || index}-${rec.rank}`"
                  class="recommendation-card"
                >
                  <div class="rec-header">
                    <span class="rec-rank">
                      {{ rec.reschedule_from ? `改期备选 ${rec.rank}` : `推荐方案 ${rec.rank}` }}
                    </span>
                    <span v-if="rec.sessions" class="rec-time">
                      {{ rec.sessions.length }} 天 · {{ rec.sessions.length * (rec.bundle ? 2 : 1) }} 笔申请
                    </span>
                    <span v-else class="rec-time">{{ rec.date }} {{ rec.start_time }}–{{ rec.end_time }}</span>
                  </div>
                  <div v-for="slot in (rec.sessions || [rec])" :key="slot.date" class="plan-slot">
                    <div v-if="rec.sessions" class="rec-time">
                      {{ slot.date }}　{{ slot.start_time }}–{{ slot.end_time }}
                    </div>
                    <div class="rec-title">{{ slot.lab_name }}</div>
                    <div class="rec-meta">
                      <span v-if="slot.equipment_name" class="rec-tag rec-tag-eq">
                        {{ rec.bundle ? '整间 + ' : '仅设备 · ' }}{{ slot.equipment_name }}
                      </span>
                      <span v-else class="rec-tag">仅预约实验室</span>
                      <span>{{ slot.location }}</span>
                      <span>容纳 {{ slot.capacity }} 人</span>
                    </div>
                  </div>
                  <div v-if="rec.changes?.length" class="rec-changes">
                    <div v-for="diff in rec.changes" :key="diff.date">
                      <strong>{{ diff.date }}</strong>　{{ diff.details.join('，') }}
                    </div>
                    <div v-if="rec.kept_dates?.length">保持不变 · {{ rec.kept_dates.join('、') }}</div>
                  </div>
                  <div v-if="rec.policy_notice" class="rec-reason">{{ rec.policy_notice }}</div>
                  <div v-if="rec.match_reason" class="rec-reason">✓ {{ rec.match_reason }}</div>
                  <div class="rec-footer">
                    <button
                      type="button"
                      class="rec-select-btn"
                      :disabled="isBusy() || !message.id || activePlanId !== message.id"
                      @click="selectRecommendationPlan(message.id, rec)"
                    >
                      {{ activePlanId !== message.id ? '历史方案' : selectingRecommendation ? '正在核验...' : rec.changes ? '选择此备选' : '选择此方案' }}
                    </button>
                  </div>
                </div>
              </div>

              <!-- 管理端结构化数据分析可视化图表 -->
              <div
                v-if="message.role === 'assistant' && message.charts?.length"
                class="analytics-charts"
              >
                <div
                  v-for="(chart, cIdx) in message.charts"
                  :key="`${message.id || index}-chart-${cIdx}`"
                  class="analytics-chart-card"
                >
                  <div class="analytics-chart-header">
                    <strong>{{ chart.title }}</strong>
                    <span v-if="chart.unit" class="analytics-chart-unit">单位：{{ chart.unit }}</span>
                  </div>
                  <div class="analytics-bar-list">
                    <div
                      v-for="(pt, pIdx) in chart.items"
                      :key="pIdx"
                      class="analytics-bar-row"
                    >
                      <span class="analytics-bar-label" :title="pt.label">{{ pt.label }}</span>
                      <div class="analytics-bar-track">
                        <div
                          class="analytics-bar-fill"
                          :style="{
                            width: `${Math.min(
                              100,
                              Math.max(
                                pt.value > 0 ? 4 : 0,
                                (pt.value /
                                  Math.max(
                                    1,
                                    ...chart.items.map((x) => Number(x.value) || 0)
                                  )) *
                                  100
                              )
                            )}%`
                          }"
                        ></div>
                      </div>
                      <span class="analytics-bar-val">
                        {{ pt.value }}{{ chart.unit || '' }}
                        <small v-if="pt.detail" class="analytics-bar-detail">({{ pt.detail }})</small>
                      </span>
                    </div>
                  </div>
                </div>
              </div>

              <small
                v-if="message.role === 'assistant' && message.sources?.length"
                class="message-sources"
              >
                本次检索资料：{{ message.sources.join('、') }}
              </small>
              <details v-if="message.role === 'assistant'" class="tool-trace">
                <summary>查看查询过程</summary>

                <ol v-if="message.toolSteps?.length">
                  <li v-for="(step, stepIndex) in message.toolSteps" :key="stepIndex">
                    {{ step }}
                  </li>
                </ol>

                <p v-else>本条回答暂无工具执行记录。</p>
              </details>
            </div>
          </div>
        </div>

        <div v-if="pendingReservation" class="reservation-preview">
          <p v-if="retryingOriginal" class="retry-notice">原草稿暂未提交。重试会再次核验并提交下方原方案，选择备选会替换这份草稿。</p>
          <template v-if="pendingReservation.items?.length">
            <strong>整组预约确认 · {{ pendingReservation.items.length }} 笔申请</strong>
            <p>一次提交全部明细，任一项冲突则整组不提交。提交后由管理员逐笔审核。</p>
            <ol class="draft-items">
              <li v-for="(row, idx) in pendingReservation.items" :key="idx">
                {{ row.date }}　{{ row.start_time }}–{{ row.end_time }}　{{ row.lab_name }} ·
                {{ row.equipment_name || '整间实验室' }}
              </li>
            </ol>
          </template>
          <template v-else>
            <strong>{{ pendingReservation.reschedule_from ? '安全改期确认' : '预约资料确认' }}</strong>
            <p v-if="pendingReservation.reschedule_from" class="retry-notice">
              原预约 #{{ pendingReservation.reschedule_from.reservation_id }}（{{
                pendingReservation.reschedule_from.lab_name
              }}{{
                pendingReservation.reschedule_from.equipment_name
                  ? ` · ${pendingReservation.reschedule_from.equipment_name}`
                  : ''
              }}，{{ pendingReservation.reschedule_from.date }}
              {{ pendingReservation.reschedule_from.start_time }}–{{
                pendingReservation.reschedule_from.end_time
              }}）{{
                pendingReservation.reschedule_from.cancel_original !== false
                  ? '将在新申请校验通过后同步取消，校验失败则原预约不受影响。'
                  : '将按要求保留，仅新增下方申请。'
              }}
            </p>
            <p>实验室：{{ pendingReservation.lab_name }}</p>
            <p v-if="pendingReservation.equipment_name">设备：{{ pendingReservation.equipment_name }}</p>
            <p>日期：{{ pendingReservation.date }}</p>
            <p>时段：{{ pendingReservation.start_time }} 至 {{ pendingReservation.end_time }}</p>
          </template>
          <p v-if="pendingReservation.min_capacity">至少容纳 {{ pendingReservation.min_capacity }} 人</p>
          <p v-if="pendingReservation.earliest_start || pendingReservation.latest_end">
            限定时段：{{ pendingReservation.earliest_start || '00:00' }} 至 {{ pendingReservation.latest_end || '23:59' }}
          </p>
          <p v-if="pendingReservation.duration_minutes">连续使用 {{ pendingReservation.duration_minutes }} 分钟</p>
          <p v-if="pendingReservation.policy_notice" role="alert">{{ pendingReservation.policy_notice }}</p>
          <p>备注：{{ pendingReservation.remark || '无' }}</p>

          <div class="reservation-actions">
            <button
              type="button"
              class="primary-button"
              :disabled="isBusy()"
              @click="confirmReservation"
            >
              {{
                submittingReservation
                  ? '正在提交...'
                  : retryingOriginal
                    ? '重试提交原方案'
                    : pendingReservation.reschedule_from
                      ? '确认改期并提交'
                      : pendingReservation.items
                        ? '确认提交整组'
                        : '确认提交'
              }}
            </button>

            <el-button :disabled="isBusy()" @click="dismissDraft">{{ retryingOriginal ? '放弃原草稿和备选' : '取消' }}</el-button>
          </div>
        </div>

        <div v-if="pendingCancellation" class="reservation-preview">
          <strong>确认取消预约</strong>

          <p>预约编号：{{ pendingCancellation.reservation_id }}</p>
          <p>实验室：{{ pendingCancellation.lab_name }}</p>

          <p v-if="pendingCancellation.equipment_name">
            设备：{{ pendingCancellation.equipment_name }}
          </p>

          <p>日期：{{ pendingCancellation.date }}</p>
          <p>时段：{{ pendingCancellation.start_time }} 至 {{ pendingCancellation.end_time }}</p>
          <p>当前状态：{{ pendingCancellation.status_name }}</p>

          <div class="reservation-actions">
            <button
              type="button"
              class="primary-button"
              :disabled="isBusy()"
              @click="confirmCancellation"
            >
              {{ submittingCancellation ? '正在取消...' : '确认取消预约' }}
            </button>

            <el-button :disabled="isBusy()" @click="dismissDraft"> 保留预约 </el-button>
          </div>
        </div>

        <div v-if="pendingCoordination" class="reservation-preview">
          <strong>确认提交资源协调申请</strong>
          <p>申请类型：{{ pendingCoordination.request_type_name || pendingCoordination.request_type }}</p>
          <p v-if="pendingCoordination.reservation_summary">
            关联预约：#{{ pendingCoordination.reservation_summary.id }}
            {{ pendingCoordination.reservation_summary.lab_name
            }}{{
              pendingCoordination.reservation_summary.equipment_name
                ? ` · ${pendingCoordination.reservation_summary.equipment_name}`
                : ''
            }}（{{ pendingCoordination.reservation_summary.date }}
            {{ pendingCoordination.reservation_summary.start_time }}–{{
              pendingCoordination.reservation_summary.end_time
            }}）
          </p>
          <p>申请原因：{{ pendingCoordination.reason }}</p>
          <p v-if="pendingCoordination.desired_change">期望协调：{{ pendingCoordination.desired_change }}</p>
          <p class="retry-notice">提交后将进入管理员待处理队列，不代表已完成换机或审批通过。</p>

          <div class="reservation-actions">
            <button
              type="button"
              class="primary-button"
              :disabled="isBusy()"
              @click="confirmCoordination"
            >
              {{ submittingCoordination ? '正在提交...' : '确认提交协调申请' }}
            </button>

            <el-button :disabled="isBusy()" @click="dismissDraft">取消</el-button>
          </div>
        </div>

        <div v-if="pendingAttachments.length || uploadingAttachments" class="pending-attachments-bar">
          <div
            v-for="att in pendingAttachments"
            :key="att.id"
            class="pending-att-chip"
            :title="att.previewText || att.errorMessage || att.filename"
          >
            <img
              v-if="att.modality === 'image'"
              :src="resolveAssetUrl(att.url)"
              :alt="att.filename"
              class="pending-att-thumb"
            />
            <span v-else class="pending-att-badge">
              {{ att.extension.toUpperCase().replace('.', '') }}
            </span>
            <div class="pending-att-text">
              <span class="pending-att-name">{{ att.filename }}</span>
              <small>
                {{ formatFileSize(att.sizeBytes) }} ·
                {{
                  att.parseStatus === 'parsed'
                    ? '已解析'
                    : att.parseStatus === 'partial'
                      ? '部分解析'
                      : '解析失败'
                }}
              </small>
            </div>
            <button
              type="button"
              class="pending-att-remove"
              title="移除附件"
              @click="removePendingAttachment(att)"
            >
              ×
            </button>
          </div>
          <span v-if="uploadingAttachments" class="pending-att-loading">正在上传并解析附件...</span>
        </div>

        <form class="chat-input-row" @submit.prevent="sendMessage">
          <input
            ref="fileInputRef"
            type="file"
            multiple
            :accept="ATTACHMENT_ACCEPT"
            style="display: none"
            @change="handleFileInputChange"
          />
          <button
            type="button"
            class="secondary-button attach-button"
            title="上传图片或文档（支持 PDF/DOCX/PPTX/XLSX/MD/TXT/图片，也支持拖拽与 Ctrl+V 粘贴截图）"
            :disabled="isBusy() || pendingAttachments.length >= 5"
            @click="triggerFilePicker"
          >
            {{ uploadingAttachments ? '解析中...' : '+ 附件' }}
          </button>
          <input
            v-model="inputText"
            class="chat-input"
            :placeholder="
              chatMessages.length === 0
                ? '可提问、上传 PDF/Word/PPT/Excel/图片，或直接 Ctrl+V 粘贴截图...'
                : '输入问题，或粘贴截图 / 上传附件...'
            "
            aria-label="发送给 AI 助手的消息"
            :disabled="isBusy()"
            maxlength="4000"
            @paste="handlePasteFiles"
          />
          <button v-if="sending" type="button" class="stop-button" @click="stopGenerating">
            停止生成
          </button>
          <button
            v-else
            type="submit"
            class="primary-button"
            :disabled="isBusy() || (!inputText.trim() && pendingAttachments.length === 0)"
          >
            发送
          </button>
        </form>
      </div>
    </div>

    <el-drawer
      v-model="memoryDrawerVisible"
      title="跨会话长期偏好记忆"
      size="420px"
      :destroy-on-close="false"
    >
      <p class="memory-tip">
        保存常用实验室、设备与时段后，你在新对话中说“老时间 / 老地方 / 上次那个设备”时助手会自动参考；每次预约前仍会实时复核可用性并由你确认。
      </p>
      <el-form v-loading="loadingMemory" label-position="top" class="memory-form">
        <el-form-item label="启用长期偏好记忆">
          <el-switch v-model="memoryForm.enabled" />
        </el-form-item>
        <el-form-item label="确认预约后自动沉淀偏好">
          <el-switch v-model="memoryForm.auto_learn" />
        </el-form-item>
        <el-form-item label="常用实验室">
          <el-input
            v-model="memoryForm.preferred_lab"
            placeholder="例如：人工智能计算实验室"
            maxlength="100"
            clearable
          />
        </el-form-item>
        <el-form-item label="常用设备">
          <el-input
            v-model="memoryForm.preferred_equipment"
            placeholder="例如：RTX4090"
            maxlength="100"
            clearable
          />
        </el-form-item>
        <el-form-item label="常用时段">
          <el-input
            v-model="memoryForm.preferred_period"
            placeholder="例如：下午(14:00-16:00)"
            maxlength="32"
            clearable
          />
        </el-form-item>
        <el-form-item label="常用时长（分钟，30~480）">
          <el-input-number
            v-model="memoryForm.usual_duration"
            :min="30"
            :max="480"
            :step="30"
            controls-position="right"
            placeholder="例如：120"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="常用备注">
          <el-input
            v-model="memoryForm.default_remark"
            placeholder="例如：毕业设计模型训练"
            maxlength="200"
            clearable
          />
        </el-form-item>
        <el-form-item label="其他预约习惯">
          <el-input
            v-model="memoryForm.custom_notes"
            type="textarea"
            :rows="2"
            placeholder="例如：优先选实验楼 A 区"
            maxlength="300"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <div class="memory-footer">
          <el-button type="danger" plain :disabled="savingMemory" @click="clearMemoryForm">
            清空偏好
          </el-button>
          <el-button type="primary" :loading="savingMemory" @click="saveMemoryForm">
            保存设置
          </el-button>
        </div>
      </template>
    </el-drawer>

    <el-drawer
      v-model="proactiveDrawerVisible"
      title="后台监控任务与主动提醒"
      size="460px"
      :destroy-on-close="false"
    >
      <p class="memory-tip">
        你可以在对话中委托助手盯着空闲时段、预约开始前提醒或追踪审核结果；后台任务仅主动发送提醒，不会自动替你提交预约。
      </p>
      <el-tabs v-model="proactiveTab" v-loading="loadingProactive">
        <el-tab-pane :label="`站内提醒 (${unreadNotificationCount} 未读)`" name="notifications">
          <div style="display: flex; justify-content: flex-end; margin-bottom: 10px">
            <el-button
              size="small"
              :disabled="unreadNotificationCount === 0"
              @click="markAllNotificationsAsRead"
            >
              全部标记已读
            </el-button>
          </div>
          <p v-if="!proactiveNotifications.length" class="sidebar-empty">暂无主动提醒</p>
          <div
            v-for="item in proactiveNotifications"
            :key="item.id"
            class="reservation-preview"
            style="margin-bottom: 10px"
          >
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
              <strong>{{ item.title }}</strong>
              <el-tag size="small" :type="item.isRead ? 'info' : 'warning'">
                {{ item.isRead ? '已读' : '未读' }}
              </el-tag>
            </div>
            <p style="white-space: pre-line; margin-top: 6px">{{ item.content }}</p>
            <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 8px">
              <small>{{ item.createTime }}</small>
              <el-button
                v-if="!item.isRead"
                size="small"
                type="primary"
                link
                @click="markNotificationAsRead(item.id)"
              >
                标为已读
              </el-button>
            </div>
          </div>
        </el-tab-pane>

        <el-tab-pane :label="`后台任务 (${proactiveTasks.length})`" name="tasks">
          <p v-if="!proactiveTasks.length" class="sidebar-empty">暂无委托的后台任务</p>
          <div
            v-for="task in proactiveTasks"
            :key="task.id"
            class="reservation-preview"
            style="margin-bottom: 10px"
          >
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
              <strong>#{{ task.id }} {{ task.title }}</strong>
              <el-tag
                size="small"
                :type="
                  task.status === 'active'
                    ? 'success'
                    : task.status === 'paused'
                      ? 'warning'
                      : task.status === 'failed'
                        ? 'danger'
                        : 'info'
                "
              >
                {{ task.statusName }}
              </el-tag>
            </div>
            <p>类型：{{ task.taskTypeName }} · 已触发 {{ task.triggerCount }} 次</p>
            <p v-if="task.expiresAt">有效期至：{{ task.expiresAt }}</p>
            <p v-if="task.lastError" role="alert">最近异常：{{ task.lastError }}</p>
            <div class="reservation-actions" style="margin-top: 8px">
              <el-button
                v-if="task.status === 'active'"
                size="small"
                type="primary"
                plain
                @click="operateProactiveTask(task.id, 'run-now')"
              >
                立即检查
              </el-button>
              <el-button
                v-if="task.status === 'active'"
                size="small"
                @click="operateProactiveTask(task.id, 'pause')"
              >
                暂停
              </el-button>
              <el-button
                v-if="task.status === 'paused'"
                size="small"
                type="success"
                plain
                @click="operateProactiveTask(task.id, 'resume')"
              >
                恢复
              </el-button>
              <el-button
                v-if="task.status === 'active' || task.status === 'paused' || task.status === 'failed'"
                size="small"
                type="danger"
                plain
                @click="operateProactiveTask(task.id, 'cancel')"
              >
                取消任务
              </el-button>
            </div>
          </div>
        </el-tab-pane>
      </el-tabs>
    </el-drawer>
  </div>
</template>

<style scoped>
.chat-layout {
  display: flex;
  gap: 18px;
  align-items: stretch;
}

.session-sidebar {
  width: 240px;
  flex-shrink: 0;
  padding: 18px 14px;
  display: flex;
  flex-direction: column;
  max-height: 600px;
}

.sidebar-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
  padding: 0 6px;
  color: #2f3b52;
  font-size: 14px;
}

.session-count {
  padding: 2px 8px;
  border-radius: 999px;
  background: #edf1fb;
  color: #5d73e8;
  font-size: 12px;
}

.sidebar-empty {
  margin: 12px 6px;
  color: #8995ad;
  font-size: 13px;
}

.session-list {
  list-style: none;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.session-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 10px 10px;
  border-radius: 10px;
  cursor: pointer;
  color: #3f4d67;
  font-size: 13px;
  transition: background 0.15s;
}

.session-item:hover {
  background: #f2f5fc;
}

.session-item.active {
  background: #e8eeff;
  color: #3e54c8;
  font-weight: 600;
}

.session-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.session-actions {
  display: flex;
  gap: 4px;
  flex-shrink: 0;
}

.icon-btn {
  border: none;
  background: transparent;
  color: #7d8ba4;
  font-size: 12px;
  padding: 2px 5px;
  border-radius: 6px;
  cursor: pointer;
}

.icon-btn:hover {
  background: #dce3f6;
  color: #3e54c8;
}

.icon-btn.danger:hover {
  background: #fde8e8;
  color: #d94343;
}

.chat-panel {
  flex: 1;
  min-width: 0;
  padding: 24px;
}

.chat-messages {
  display: flex;
  flex-direction: column;
  gap: 20px;
  height: 440px;
  overflow-y: auto;
  padding: 4px 12px 4px 4px;
}

.empty-message {
  color: #8995ad;
}

.chat-message {
  display: flex;
  justify-content: flex-start;
  flex-shrink: 0;
}

.chat-message-user {
  justify-content: flex-end;
}

.message-content {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  min-width: 0;
  max-width: min(88%, 960px);
}

.chat-message-user .message-content {
  align-items: flex-end;
  max-width: 80%;
}

.message-role {
  margin-bottom: 7px;
  color: #7d8ba4;
  font-size: 12px;
}

.message-bubble {
  max-width: 100%;
  margin: 0;
  padding: 12px 16px;
  border: 1px solid #e9edf5;
  border-radius: 4px 16px 16px 16px;
  background: #f5f7fb;
  line-height: 1.8;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.chat-message-user .message-bubble {
  border-color: #5d73e8;
  border-radius: 16px 4px 16px 16px;
  background: #5d73e8;
  color: #fff;
}

.chat-input-row {
  display: flex;
  gap: 12px;
  margin-top: 20px;
}

.chat-input {
  flex: 1;
  min-width: 0;
  padding: 12px 16px;
  border: 1px solid #dce3ef;
  border-radius: 12px;
  font: inherit;
}

.stop-button {
  padding: 0 20px;
  border: 1px solid #e56b6f;
  border-radius: 12px;
  background: #fff5f5;
  color: #d94343;
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}

.stop-button:hover {
  background: #fde8e8;
}

.message-sources {
  display: block;
  margin-top: 8px;
  color: #8995ad;
  font-size: 12px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}

.tool-trace {
  margin-top: 10px;
  color: #7d8ba4;
  font-size: 13px;
}

.tool-trace summary {
  cursor: pointer;
}

.tool-trace ol {
  padding-left: 20px;
  line-height: 1.8;
}

.markdown-body {
  white-space: normal;
  overflow-x: auto;
}

.markdown-body :deep(p) {
  margin: 0 0 12px;
}

.markdown-body :deep(p:last-child) {
  margin-bottom: 0;
}

.markdown-body :deep(table) {
  width: 100%;
  margin: 12px 0;
  border-collapse: collapse;
}

.markdown-body :deep(th),
.markdown-body :deep(td) {
  padding: 8px 12px;
  border: 1px solid #dce3ef;
  text-align: left;
}

.markdown-body :deep(th) {
  background: #edf1fb;
  font-weight: 600;
}

.markdown-body :deep(pre) {
  padding: 12px;
  overflow-x: auto;
  background: #edf1f7;
  border-radius: 8px;
}

.reservation-preview {
  margin-top: 16px;
  padding: 18px;
  border: 1px solid #dce3f6;
  border-radius: 14px;
  background: #f5f7ff;
}

.reservation-preview strong {
  display: block;
  margin-bottom: 12px;
  color: #5367d8;
}

.reservation-preview p {
  margin: 6px 0;
  line-height: 1.7;
}

.reservation-actions {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 16px;
}

.message-progress {
  margin: 0 0 8px;
  color: #7d8ba4;
  font-size: 13px;
  line-height: 1.6;
}

.recovery-summary, .rec-changes {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: 9px;
  background: #fff4e6;
  color: #874310;
  font-size: 13px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.recovery-summary strong { display: block; }
.rec-changes { margin-top: 0; background: #eef3ff; color: #344d94; }
.retry-notice { color: #874310; font-size: 13px; }
.plan-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  color: #374769;
  font-size: 13px;
}
.plan-summary span {
  padding: 5px 10px;
  background: #e7f6f1;
  color: #11654e;
  border-radius: 6px;
}
.plan-summary .unavailable {
  background: #fff0e3;
  color: #903e12;
}
.plan-summary p { flex-basis: 100%; margin: 0; }
.plan-slot { display: grid; gap: 5px; }
.plan-slot + .plan-slot { border-top: 1px solid #e5e9f4; padding-top: 10px; }
.draft-items {
  padding-left: 24px;
  margin: 8px 0;
  max-height: 18vh;
  overflow-y: auto;
  line-height: 1.8;
  font-variant-numeric: tabular-nums;
}
.reservation-preview:has(.draft-items) { max-height: 47vh; overflow-y: auto; }
.recommendation-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 12px;
  width: 100%;
  margin-top: 12px;
}

.recommendation-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px 16px;
  border: 1px solid #dce3f6;
  border-radius: 12px;
  background: #ffffff;
  box-shadow: 0 2px 8px rgba(62, 84, 200, 0.05);
  transition: border-color 0.15s, box-shadow 0.15s;
}

.recommendation-card:hover {
  border-color: #5d73e8;
  box-shadow: 0 4px 14px rgba(93, 115, 232, 0.12);
}

.rec-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.rec-rank {
  padding: 2px 8px;
  border-radius: 999px;
  background: #edf1fb;
  color: #465cd4;
  font-weight: 600;
}

.rec-time {
  color: #2f3b52;
  font-weight: 600;
}

.rec-title {
  color: #1f293d;
  font-size: 15px;
  font-weight: 700;
}

.rec-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  color: #64748b;
  font-size: 12px;
}

.rec-tag {
  padding: 2px 7px;
  border-radius: 6px;
  background: #f1f5f9;
  color: #475569;
}

.rec-tag-eq {
  background: #eef2ff;
  color: #4338ca;
  font-weight: 500;
}

.rec-reason {
  color: #15803d;
  font-size: 12px;
  line-height: 1.5;
}

.rec-footer {
  display: flex;
  justify-content: flex-end;
  margin-top: 4px;
}

.rec-select-btn {
  padding: 6px 14px;
  border: 1px solid #5d73e8;
  border-radius: 8px;
  background: #5d73e8;
  color: #ffffff;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.15s, opacity 0.15s;
}

.rec-select-btn:hover:not(:disabled) {
  background: #4a60d6;
}

.rec-select-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.heading-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.memory-tip {
  margin: 0 0 16px;
  color: #64748b;
  font-size: 13px;
  line-height: 1.6;
}

.memory-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  width: 100%;
}

.analytics-charts {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-top: 10px;
}

.analytics-chart-card {
  padding: 12px 14px;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  background: #f8fafc;
}

.analytics-chart-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
  font-size: 13px;
  color: #1e293b;
}

.analytics-chart-unit {
  font-size: 12px;
  color: #64748b;
}

.analytics-bar-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.analytics-bar-row {
  display: grid;
  grid-template-columns: 120px 1fr auto;
  align-items: center;
  gap: 10px;
  font-size: 12px;
}

.analytics-bar-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: #334155;
}

.analytics-bar-track {
  height: 10px;
  border-radius: 999px;
  background: #e2e8f0;
  overflow: hidden;
}

.analytics-bar-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #5d73e8, #38bdf8);
  transition: width 0.25s ease;
}

.analytics-bar-val {
  color: #0f172a;
  font-weight: 600;
  white-space: nowrap;
}

.analytics-bar-detail {
  color: #64748b;
  font-weight: 400;
  margin-left: 4px;
}

.chat-panel-dragging {
  outline: 2px dashed #5d73e8;
  outline-offset: -4px;
}

.pending-attachments-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  margin-bottom: 8px;
  border: 1px dashed #cbd5e1;
  border-radius: 10px;
  background: #f8fafc;
}

.pending-att-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 5px 8px;
  border: 1px solid #dbe4f0;
  border-radius: 8px;
  background: #ffffff;
  max-width: 260px;
}

.pending-att-thumb {
  width: 34px;
  height: 34px;
  border-radius: 6px;
  object-fit: cover;
  flex-shrink: 0;
}

.pending-att-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 34px;
  height: 34px;
  padding: 0 6px;
  border-radius: 6px;
  background: #eef2ff;
  color: #4338ca;
  font-size: 11px;
  font-weight: 700;
  flex-shrink: 0;
}

.pending-att-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.pending-att-name {
  font-size: 12px;
  font-weight: 600;
  color: #1e293b;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pending-att-text small {
  font-size: 11px;
  color: #64748b;
}

.pending-att-remove {
  border: none;
  background: transparent;
  color: #94a3b8;
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  padding: 2px 4px;
}

.pending-att-remove:hover {
  color: #dc2626;
}

.pending-att-loading {
  font-size: 12px;
  color: #4f46e5;
}

.attach-button {
  white-space: nowrap;
  flex-shrink: 0;
}

.message-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 6px;
  justify-content: flex-end;
}

.message-attachment-item {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border: 1px solid #dbe4f0;
  border-radius: 8px;
  background: #ffffff;
  color: #1e293b;
  max-width: 260px;
}

.att-thumb {
  width: 44px;
  height: 44px;
  border-radius: 6px;
  object-fit: cover;
  display: block;
}

.att-info {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.att-name {
  font-size: 12px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.att-meta {
  font-size: 11px;
  color: #64748b;
}
</style>
