<script setup>
import { onMounted, reactive, ref, watch, nextTick } from 'vue'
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
const selectingRecommendation = ref(false)
let abortController = null

// 待确认草稿及其关联的 MySQL 消息 ID（用于跨刷新恢复和状态回写）
const pendingReservation = ref(null)
const pendingCancellation = ref(null)
const pendingMessageId = ref(null)

// 跨会话长期记忆抽屉状态
const memoryDrawerVisible = ref(false)
const loadingMemory = ref(false)
const savingMemory = ref(false)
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
  } catch {
    // 取消或报错
  } finally {
    savingMemory.value = false
  }
}

function isBusy() {
  return (
    sending.value ||
    submittingReservation.value ||
    submittingCancellation.value ||
    selectingRecommendation.value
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
      progressText: '',
      failed: false
    }))

    // 如果最后一条助手消息有待确认（pending）的草稿卡片，自动恢复显示
    pendingReservation.value = null
    pendingCancellation.value = null
    pendingMessageId.value = null
    const lastMsg = list[list.length - 1]
    if (lastMsg && lastMsg.role === 'assistant' && lastMsg.draftStatus === 'pending') {
      pendingReservation.value = lastMsg.reservationDraft || null
      pendingCancellation.value = lastMsg.cancellationDraft || null
      pendingMessageId.value = lastMsg.id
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
    }
    pendingReservation.value = null
    pendingCancellation.value = null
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
    assistantMessage.id = event.messageId || null

    if (event.sessionId) {
      currentSessionId.value = event.sessionId
    }

    pendingReservation.value = event.reservationDraft || null
    pendingCancellation.value = event.cancellationDraft || null
    pendingMessageId.value =
      event.reservationDraft || event.cancellationDraft ? event.messageId || null : null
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
    ElMessage.error(error.message)
  } finally {
    submittingReservation.value = false
  }
}

async function selectRecommendationPlan(messageId, rec) {
  if (!messageId || !rec || isBusy()) return
  selectingRecommendation.value = true
  try {
    const res = await request.post(`/api/ai/messages/${messageId}/select-recommendation`, {
      rank: rec.rank,
      remark: ''
    })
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
    pendingMessageId.value = res.data?.messageId || null
    ElMessage.success(res.message || '已生成待确认预约卡片')
  } catch (error) {
    ElMessage.error(error.message || '选择方案失败')
  } finally {
    selectingRecommendation.value = false
  }
}

function startNewChat() {
  if (isBusy()) return
  currentSessionId.value = null
  pendingReservation.value = null
  pendingCancellation.value = null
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
  if (!content || isBusy()) return

  pendingReservation.value = null
  pendingCancellation.value = null
  pendingMessageId.value = null

  chatMessages.value.push({
    role: 'user',
    content: content
  })

  inputText.value = ''
  sending.value = true

  const assistantMessage = reactive({
    id: null,
    role: 'assistant',
    content: '',
    progressText: '正在连接...',
    sources: [],
    toolSteps: [],
    recommendations: [],
    failed: false
  })
  chatMessages.value.push(assistantMessage)

  abortController = new AbortController()
  try {
    // 新版持久化协议：只发 session_id 和本轮单条 message
    const payload = { message: content }
    if (currentSessionId.value !== null) {
      payload.session_id = currentSessionId.value
    }

    const response = await streamRequest.post('/api/ai/chat/stream', payload, {
      signal: abortController.signal
    })

    await streamRequest.readEvents(response, (event) => {
      handleStreamEvent(event, assistantMessage)
    })

    // 刷新左侧会话列表（新会话标题或排序更新）
    await loadSessions(false)
  } catch (error) {
    if (error.name === 'AbortError') {
      assistantMessage.progressText = '已停止生成'
      ElMessage.info('已停止生成')
    } else {
      assistantMessage.failed = true
      assistantMessage.progressText = '回答未完成，请重新发送问题。'
      pendingReservation.value = null
      pendingCancellation.value = null
      pendingMessageId.value = null
      ElMessage.error(error.message || '获取回答失败')
    }
  } finally {
    sending.value = false
    abortController = null
  }
}

onMounted(() => {
  loadSessions(true)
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
      <div class="surface-card chat-panel">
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
                    <span class="rec-rank">推荐方案 {{ rec.rank }}</span>
                    <span class="rec-time">{{ rec.date }} {{ rec.start_time }}–{{ rec.end_time }}</span>
                  </div>
                  <div class="rec-title">{{ rec.lab_name }}</div>
                  <div class="rec-meta">
                    <span v-if="rec.equipment_name" class="rec-tag rec-tag-eq">
                      设备：{{ rec.equipment_name }}
                    </span>
                    <span v-else class="rec-tag">仅预约实验室</span>
                    <span>{{ rec.location }}</span>
                    <span>容纳 {{ rec.capacity }} 人</span>
                  </div>
                  <div v-if="rec.match_reason" class="rec-reason">✓ {{ rec.match_reason }}</div>
                  <div class="rec-footer">
                    <button
                      type="button"
                      class="rec-select-btn"
                      :disabled="isBusy() || !message.id"
                      @click="selectRecommendationPlan(message.id, rec)"
                    >
                      {{ selectingRecommendation ? '正在核验...' : '选择此方案' }}
                    </button>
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
          <strong>预约资料确认</strong>

          <p>实验室：{{ pendingReservation.lab_name }}</p>
          <p v-if="pendingReservation.equipment_name">
            设备：{{ pendingReservation.equipment_name }}
          </p>
          <p>日期：{{ pendingReservation.date }}</p>
          <p>时段：{{ pendingReservation.start_time }} 至 {{ pendingReservation.end_time }}</p>
          <p>备注：{{ pendingReservation.remark || '无' }}</p>

          <div class="reservation-actions">
            <button
              type="button"
              class="primary-button"
              :disabled="isBusy()"
              @click="confirmReservation"
            >
              {{ submittingReservation ? '正在提交...' : '确认提交' }}
            </button>

            <el-button :disabled="isBusy()" @click="dismissDraft"> 取消 </el-button>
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

        <form class="chat-input-row" @submit.prevent="sendMessage">
          <input
            v-model="inputText"
            class="chat-input"
            :placeholder="chatMessages.length === 0 ? '例如：RTX4090 单次最多约几小时？' : ''"
            aria-label="发送给 AI 助手的消息"
            :disabled="isBusy()"
            maxlength="4000"
          />
          <button v-if="sending" type="button" class="stop-button" @click="stopGenerating">
            停止生成
          </button>
          <button v-else type="submit" class="primary-button" :disabled="isBusy()">发送</button>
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
</style>
