<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Calendar,
  ChatDotRound,
  Checked,
  Monitor,
  OfficeBuilding,
  Search,
  User
} from '@element-plus/icons-vue'
import request from '@/utils/request'
import { useUser } from '@/utils/user'

const router = useRouter()
const { userInfo } = useUser()
const dashboard = ref(null)
const loading = ref(false)
const loadError = ref('')
const aiObsSummary = ref(null)
const aiObsTraces = ref([])
const user = computed(() => dashboard.value?.user || userInfo.value)
const isAdmin = computed(() => user.value?.role === 'admin')
const stats = computed(() => dashboard.value?.stats)
const labs = computed(() => dashboard.value?.labs || [])
const reservations = computed(() => dashboard.value?.reservations || [])
const agendaPath = computed(() =>
  isAdmin.value ? '/manager/reservation-manage' : '/manager/bookings'
)
const hour = new Date().getHours()
const greeting = hour < 11 ? '早上好' : hour < 18 ? '下午好' : '晚上好'

const shortcuts = computed(() => {
  const entries = [
    { label: 'AI 助手', hint: '问规则、查资源、准备预约', icon: ChatDotRound, path: '/manager/ai' },
    {
      label: '实验室列表',
      hint: '查看开放实验室与所属设备',
      icon: OfficeBuilding,
      path: '/manager/labs'
    },
    { label: '我的预约', hint: '查看审核状态与预约安排', icon: Calendar, path: '/manager/bookings' }
  ]
  if (isAdmin.value) {
    entries.push(
      {
        label: '预约审核',
        hint: '处理待审核申请',
        icon: Checked,
        path: '/manager/reservation-manage'
      },
      {
        label: '实验室管理',
        hint: '维护资料与开放状态',
        icon: OfficeBuilding,
        path: '/manager/lab'
      },
      {
        label: '设备管理',
        hint: '登记设备与维护状态',
        icon: Monitor,
        path: '/manager/equipment-manage'
      },
      { label: '用户管理', hint: '维护账号与使用权限', icon: User, path: '/manager/user' }
    )
  }
  return entries
})

const assistantFeatures = [
  {
    title: '查资源',
    description: '查询开放实验室、所属设备，以及指定日期已经占用的时段。',
    icon: Search
  },
  {
    title: '问规则',
    description: '了解预约流程和设备预约说明，回答附有本次检索的资料来源。',
    icon: ChatDotRound
  },
  {
    title: '准备预约',
    description: '用对话整理预约或取消资料，核对确认卡片后，再由你点击确认。',
    icon: Checked
  }
]

const cards = computed(() => {
  const values = stats.value
  if (isAdmin.value) {
    return [
      {
        label: '待审核预约',
        value: values?.pending_count,
        hint: '优先处理用户提交的申请',
        icon: 'Calendar',
        color: 'amber',
        path: '/manager/reservation-manage'
      },
      {
        label: '实验室总数',
        value: values?.lab_count,
        hint:
          values?.open_lab_count != null
            ? '其中 ' + values.open_lab_count + ' 间开放中'
            : '实验室开放情况',
        icon: 'OfficeBuilding',
        color: 'indigo',
        path: '/manager/lab'
      },
      {
        label: '设备总量',
        value: values?.equipment_quantity,
        hint: '依据各设备登记数量汇总',
        icon: 'Monitor',
        color: 'cyan',
        path: '/manager/equipment-manage'
      },
      {
        label: '用户总数',
        value: values?.user_count,
        hint: '系统中已注册的账号',
        icon: 'User',
        color: 'violet',
        path: '/manager/user'
      }
    ]
  }
  return [
    {
      label: '开放实验室',
      value: values?.open_lab_count,
      hint: '浏览实验室并提交预约',
      icon: 'OfficeBuilding',
      color: 'indigo',
      path: '/manager/labs'
    },
    {
      label: '我的待审核',
      value: values?.pending_count,
      hint: '等待管理员处理的申请',
      icon: 'Clock',
      color: 'amber',
      path: '/manager/bookings'
    },
    {
      label: '即将开始',
      value: values?.upcoming_count,
      hint: '已通过且尚未开始的预约',
      icon: 'Calendar',
      color: 'cyan',
      path: '/manager/bookings'
    },
    {
      label: '累计预约',
      value: values?.reservation_count,
      hint: '包含已拒绝、已取消的记录',
      icon: 'Checked',
      color: 'violet',
      path: '/manager/bookings'
    }
  ]
})
const updatedAt = computed(() => {
  if (!dashboard.value?.generated_at) return ''
  const time = new Date(dashboard.value.generated_at)
  if (Number.isNaN(time.getTime())) return ''
  return time.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
})

function imageUrl(path) {
  if (!path) return ''
  try {
    return new URL(path, import.meta.env.VITE_API_BASE_URL || window.location.origin).href
  } catch {
    return ''
  }
}

async function loadDashboard() {
  if (loading.value) return
  loading.value = true
  loadError.value = ''
  try {
    const result = await request.get('/api/dashboard')
    if (!result.data?.stats) throw new Error('工作台数据不完整，请稍后重试')
    dashboard.value = result.data
    if (result.data?.user?.role === 'admin') {
      try {
        const [obsRes, traceRes] = await Promise.all([
          request.get('/api/ai/observability/summary', { params: { days: 7 } }),
          request.get('/api/ai/observability/traces', { params: { limit: 6 } })
        ])
        aiObsSummary.value = obsRes.data || null
        aiObsTraces.value = traceRes.data || []
      } catch {
        aiObsSummary.value = null
        aiObsTraces.value = []
      }
    }
  } catch (error) {
    dashboard.value = null
    loadError.value = error.message || '工作台加载失败，请稍后重试'
  } finally {
    loading.value = false
  }
}

onMounted(loadDashboard)
</script>

<template>
  <div class="dashboard" :aria-busy="loading">
    <div class="welcome-banner">
      <div class="welcome-content">
        <div>
          <div class="eyebrow">{{ isAdmin ? '管理员工作台' : '我的工作台' }}</div>
          <h1>
            {{ greeting }}，{{ user?.name || user?.username || (isAdmin ? '管理员' : '同学') }}
          </h1>
          <p>
            {{
              isAdmin
                ? '集中处理预约审核，掌握实验室与设备情况。'
                : '查看自己的预约安排，找到适合实验的空间。'
            }}
          </p>
          <span class="welcome-role">当前身份：{{ isAdmin ? '管理员' : '学生' }}</span>
        </div>
        <div class="welcome-actions">
          <button type="button" class="light-button" @click="router.push('/manager/ai')">
            <el-icon><ChatDotRound /></el-icon>
            打开 AI 助手
          </button>
          <button
            type="button"
            class="light-button welcome-secondary"
            @click="router.push(isAdmin ? '/manager/reservation-manage' : '/manager/labs')"
          >
            {{ isAdmin ? '处理预约' : '预约实验室' }}
            <el-icon><Right /></el-icon>
          </button>
        </div>
      </div>
    </div>

    <div class="section-heading overview-heading">
      <div>
        <span class="section-kicker">OVERVIEW</span>
        <h2>{{ isAdmin ? '管理概览' : '我的概览' }}</h2>
      </div>
      <div class="dashboard-refresh">
        <span v-if="updatedAt" class="muted">更新于 {{ updatedAt }}</span>
        <button type="button" class="secondary-button" :disabled="loading" @click="loadDashboard">
          {{ loading ? '正在加载…' : '刷新' }}
        </button>
      </div>
    </div>

    <div v-if="loadError" class="surface-card dashboard-error" role="alert">
      <el-icon :size="24"><InfoFilled /></el-icon>
      <div>
        <strong>统计数据暂时无法加载</strong>
        <p>{{ loadError }}</p>
      </div>
      <button type="button" class="secondary-button" :disabled="loading" @click="loadDashboard">
        重新加载
      </button>
    </div>

    <div class="stat-grid">
      <router-link v-for="card in cards" :key="card.label" :to="card.path" class="stat-card">
        <span class="stat-icon" :class="card.color">
          <el-icon><component :is="card.icon" /></el-icon>
        </span>
        <span class="stat-label">{{ card.label }}</span>
        <strong>{{ card.value ?? '—' }}</strong>
        <span class="stat-foot">{{ card.hint }}</span>
      </router-link>
    </div>

    <section class="surface-card shortcut-panel" aria-labelledby="shortcut-title">
      <div class="card-heading">
        <div>
          <span class="section-kicker">QUICK ACCESS</span>
          <h2 id="shortcut-title">快捷入口</h2>
        </div>
      </div>
      <div class="shortcut-grid">
        <router-link
          v-for="item in shortcuts"
          :key="item.path"
          :to="item.path"
          class="shortcut-link"
        >
          <span class="stat-icon indigo" aria-hidden="true">
            <el-icon><component :is="item.icon" /></el-icon>
          </span>
          <span class="shortcut-copy">
            <strong>{{ item.label }}</strong>
            <small>{{ item.hint }}</small>
          </span>
          <el-icon class="shortcut-arrow" aria-hidden="true"><ArrowRight /></el-icon>
        </router-link>
      </div>
    </section>

    <div v-if="loading && !dashboard" class="surface-card dashboard-skeleton">
      <el-skeleton :rows="6" animated />
    </div>

    <div v-if="dashboard" class="dashboard-columns">
      <section class="surface-card">
        <div class="card-heading">
          <div>
            <span class="section-kicker">{{ isAdmin ? 'TO REVIEW' : 'SCHEDULE' }}</span>
            <h2>{{ isAdmin ? '待审核预约' : '即将开始的预约' }}</h2>
          </div>
          <router-link :to="agendaPath" class="text-link">
            {{ isAdmin ? '处理全部' : '我的预约' }} <el-icon><ArrowRight /></el-icon>
          </router-link>
        </div>

        <div v-if="reservations.length" class="upcoming-list">
          <div v-for="item in reservations" :key="item.id" class="upcoming-row">
            <div class="date-badge">
              <strong>{{ item.date.slice(8) }}</strong>
              <small>{{ item.date.slice(5, 7) }}月</small>
            </div>
            <div>
              <strong>{{ item.lab_name }}</strong>
              <small>{{ item.date }} {{ item.start_time }}～{{ item.end_time }}</small>
              <small
                >{{ isAdmin ? item.user_name + ' · ' : ''
                }}{{ item.equipment_name || '仅预约实验室' }}</small
              >
            </div>
            <span class="status-pill" :class="{ pending: item.status === 0 }">
              {{ item.status === 0 ? '待审核' : '已通过' }}
            </span>
          </div>
        </div>
        <div v-else class="empty-compact">
          <el-icon :size="32"><Calendar /></el-icon>
          <strong>{{ isAdmin ? '当前没有待审核预约' : '暂无即将开始的预约' }}</strong>
          <p>
            {{ isAdmin ? '用户提交的新申请会显示在这里。' : '待审核的申请可在“我的预约”中查看。' }}
          </p>
          <router-link :to="agendaPath">
            {{ isAdmin ? '查看预约记录' : '查看我的预约' }} <el-icon><ArrowRight /></el-icon>
          </router-link>
        </div>
      </section>

      <section class="surface-card">
        <div class="card-heading">
          <div>
            <span class="section-kicker">LABORATORIES</span>
            <h2>{{ isAdmin ? '实验室概况' : '开放实验室' }}</h2>
          </div>
          <router-link :to="isAdmin ? '/manager/lab' : '/manager/labs'" class="text-link">
            {{ isAdmin ? '管理实验室' : '查看全部' }} <el-icon><ArrowRight /></el-icon>
          </router-link>
        </div>
        <div v-if="labs.length" class="featured-labs">
          <div v-for="lab in labs" :key="lab.id" class="featured-row">
            <el-image
              v-if="lab.img"
              :src="imageUrl(lab.img)"
              :alt="lab.name"
              fit="cover"
              class="lab-thumbnail"
            >
              <template #error
                ><el-icon :size="24"><OfficeBuilding /></el-icon
              ></template>
            </el-image>
            <div v-else class="lab-mini-icon indigo">
              <el-icon><OfficeBuilding /></el-icon>
            </div>
            <div>
              <strong>{{ lab.name }}</strong>
              <small>{{ lab.location || '位置未填写' }} · 可容纳 {{ lab.capacity }} 人</small>
            </div>
            <span v-if="isAdmin" class="status-pill" :class="{ cancelled: lab.status !== 1 }">
              {{ lab.status === 1 ? '开放' : '关闭' }}
            </span>
            <router-link
              v-else
              :to="{ path: '/manager/lab-equipment', query: { lab_id: lab.id } }"
              class="row-link"
            >
              查看 <el-icon><ArrowRight /></el-icon>
            </router-link>
          </div>
        </div>
        <div v-else class="empty-compact">
          <el-icon :size="32"><OfficeBuilding /></el-icon>
          <strong>{{ isAdmin ? '还没有实验室' : '暂无开放实验室' }}</strong>
          <p>
            {{
              isAdmin ? '新增实验室后，可继续登记设备并开放预约。' : '实验室开放后会显示在这里。'
            }}
          </p>
          <router-link v-if="isAdmin" to="/manager/lab"
            >管理实验室 <el-icon><ArrowRight /></el-icon
          ></router-link>
        </div>
      </section>
    </div>

    <section
      v-if="isAdmin && aiObsSummary"
      class="surface-card obs-panel"
      aria-labelledby="obs-title"
    >
      <div class="card-heading">
        <div>
          <span class="section-kicker">AGENT OBSERVABILITY</span>
          <h2 id="obs-title">AI Agent 运行可观测性（近 {{ aiObsSummary.windowDays }} 天）</h2>
        </div>
        <span class="muted">
          Outbox 积压：{{ aiObsSummary.outbox?.pendingBacklog ?? 0 }} 条
        </span>
      </div>

      <div class="obs-kpi-grid">
        <div class="obs-kpi">
          <span class="obs-label">对话请求 / 成功率</span>
          <strong>
            {{ aiObsSummary.requests?.total ?? 0 }}
            <small v-if="aiObsSummary.requests?.successRate != null">
              ({{ aiObsSummary.requests.successRate }}%)
            </small>
          </strong>
          <small>错误 {{ aiObsSummary.requests?.error ?? 0 }} · 中断 {{ aiObsSummary.requests?.aborted ?? 0 }}</small>
        </div>
        <div class="obs-kpi">
          <span class="obs-label">端到端延迟 (P50 / P95)</span>
          <strong>
            {{ aiObsSummary.latency?.p50TotalMs ?? '—' }} / {{ aiObsSummary.latency?.p95TotalMs ?? '—' }} ms
          </strong>
          <small>平均 TTFT {{ aiObsSummary.latency?.avgTtftMs ?? '—' }} ms</small>
        </div>
        <div class="obs-kpi">
          <span class="obs-label">平均 Token / 调用次数</span>
          <strong>{{ aiObsSummary.tokens?.avgTokens ?? 0 }}</strong>
          <small>均 {{ aiObsSummary.tokens?.avgLlmCalls ?? 0 }} 次 LLM · 护栏拦截 {{ aiObsSummary.tools?.guardrailHits ?? 0 }}</small>
        </div>
        <div class="obs-kpi">
          <span class="obs-label">草稿确认率 / 放弃率</span>
          <strong>
            {{ aiObsSummary.funnel?.confirmRate != null ? aiObsSummary.funnel.confirmRate + '%' : '—' }}
          </strong>
          <small>
            确认 {{ aiObsSummary.funnel?.draftsConfirmed ?? 0 }} · 放弃 {{ aiObsSummary.funnel?.draftsCancelled ?? 0 }} · 迭代 {{ aiObsSummary.funnel?.draftsSuperseded ?? 0 }}
          </small>
        </div>
      </div>

      <div v-if="aiObsTraces.length" class="obs-trace-wrap">
        <div class="obs-subhead">近期链路追踪（Trace）</div>
        <table class="obs-table">
          <thead>
            <tr>
              <th>Trace ID</th>
              <th>用户提问摘要</th>
              <th>状态</th>
              <th>耗时 / TTFT</th>
              <th>Tokens</th>
              <th>工具数</th>
              <th>草稿</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="tr in aiObsTraces" :key="tr.traceId">
              <td><code>{{ tr.traceId }}</code></td>
              <td class="obs-query-cell" :title="tr.queryPreview">{{ tr.queryPreview || '—' }}</td>
              <td>
                <span class="obs-badge" :class="tr.status">{{ tr.status }}</span>
              </td>
              <td>{{ tr.totalMs }}ms / {{ tr.ttftMs ?? '—' }}ms</td>
              <td>{{ tr.totalTokens }}</td>
              <td>
                {{ tr.toolCallsCount }}
                <small v-if="tr.guardrailHits > 0">(护栏{{ tr.guardrailHits }})</small>
              </td>
              <td>{{ tr.draftType }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="surface-card assistant-panel" aria-labelledby="assistant-title">
      <div class="card-heading">
        <div>
          <span class="section-kicker">AI ASSISTANT</span>
          <h2 id="assistant-title">实验室助手，可以帮你做什么？</h2>
        </div>
        <router-link to="/manager/ai" class="text-link">
          开始对话 <el-icon><ArrowRight /></el-icon>
        </router-link>
      </div>
      <div class="assistant-feature-grid">
        <article
          v-for="feature in assistantFeatures"
          :key="feature.title"
          class="assistant-feature"
        >
          <el-icon :size="22" aria-hidden="true"><component :is="feature.icon" /></el-icon>
          <h3>{{ feature.title }}</h3>
          <p>{{ feature.description }}</p>
        </article>
      </div>
      <p class="assistant-note">
        开放状态不代表指定时段一定空闲。预约提交后为待审核，管理员通过后才可使用。
      </p>
    </section>
  </div>
</template>

<style scoped>
.welcome-banner {
  min-height: 160px;
  padding: 28px 32px;
  margin: 0;
}
.welcome-banner > .welcome-content {
  max-width: none;
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 24px;
}
.welcome-banner h1 {
  margin-top: 10px;
}
.welcome-banner p {
  margin-bottom: 12px;
}
.welcome-role {
  display: inline-block;
  padding: 3px 10px;
  border: 1px solid #e9e4db;
  background: #faf9f6;
  border-radius: 999px;
  font-size: 11.5px;
  color: #57534e;
}
.welcome-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 10px;
}
.welcome-banner .light-button {
  flex-shrink: 0;
  white-space: nowrap;
}
.welcome-banner .welcome-secondary {
  background: #ffffff;
  border: 1px solid #dfd9ce;
  color: #292524;
}
.welcome-banner .welcome-secondary:hover {
  background: #f3f1ec;
  border-color: #cbc3b6;
}
.overview-heading {
  margin: 28px 0 18px;
}
.dashboard-refresh {
  display: flex;
  align-items: center;
  gap: 12px;
}
.dashboard-refresh button {
  min-height: 36px;
  padding: 7px 14px;
}
.stat-grid {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.stat-card {
  min-width: 0;
}
.stat-card:hover {
  border-color: #d6d0c4;
}
.stat-card:focus-visible {
  outline: 2px solid #c15f3c;
  outline-offset: 2px;
}
.dashboard-columns {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}
.dashboard-columns > section {
  min-width: 0;
}
.upcoming-row,
.featured-row {
  gap: 12px;
}
.upcoming-row strong,
.featured-row strong {
  overflow-wrap: anywhere;
}
.upcoming-row small {
  line-height: 1.6;
}
.status-pill.pending {
  background: #fffbeb;
  border-color: #fef3c7;
  color: #b45309;
}
.lab-thumbnail {
  width: 44px;
  height: 44px;
  flex: none;
  border-radius: 9px;
  background: #f4f4f5;
  color: #52525b;
}
.lab-thumbnail :deep(.el-image__error) {
  color: #71717a;
}
.dashboard-error {
  display: flex;
  align-items: center;
  gap: 16px;
  padding: 24px;
  color: #ba5b56;
}
.dashboard-error strong {
  color: #34445f;
}
.dashboard-error p {
  margin-top: 8px;
  font-size: 13px;
}
.dashboard-error button {
  margin-left: auto;
  flex-shrink: 0;
}
.dashboard-skeleton {
  padding: 28px;
  margin-top: 22px;
}
.shortcut-panel,
.assistant-panel {
  margin-top: 22px;
  padding: 24px;
}
.shortcut-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}
.shortcut-link {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  padding: 13px 14px;
  border: 1px solid #e7e2d8;
  border-radius: 10px;
  transition:
    background 0.14s ease,
    border-color 0.14s ease;
}
.shortcut-link:hover {
  background: #faf9f6;
  border-color: #d6d0c4;
}
.shortcut-link:focus-visible {
  outline: 2px solid #c15f3c;
  outline-offset: 2px;
}
.shortcut-link .stat-icon {
  flex-shrink: 0;
}
.shortcut-copy {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.shortcut-copy strong {
  color: #111113;
  font-size: 13.5px;
  font-weight: 600;
}
.shortcut-copy small {
  color: #71717a;
  font-size: 12px;
  line-height: 1.5;
}
.shortcut-arrow {
  margin-left: auto;
  flex-shrink: 0;
  color: #a1a1aa;
}
.assistant-feature-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
  margin-top: 14px;
}
.assistant-feature {
  min-width: 0;
  padding: 16px;
  background: #faf9f6;
  border: 1px solid #eae5dc;
  border-radius: 10px;
}
.assistant-feature > .el-icon {
  color: #c15f3c;
}
.assistant-feature h3 {
  margin: 10px 0 6px;
  font-size: 14px;
  font-weight: 600;
  color: #111113;
}
.assistant-feature p,
.assistant-note {
  color: #71717a;
  font-size: 12.5px;
  line-height: 1.65;
}
.assistant-note {
  margin-top: 18px;
}
@media (max-width: 1200px) {
  .stat-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .dashboard-columns {
    grid-template-columns: 1fr;
  }
  .welcome-banner > .welcome-content {
    flex-wrap: wrap;
  }
  .welcome-actions {
    justify-content: flex-start;
  }
  .shortcut-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 600px) {
  .welcome-banner {
    padding: 24px;
  }
  .welcome-banner > .welcome-content {
    align-items: flex-start;
    flex-direction: column;
    gap: 18px;
  }
  .dashboard-refresh {
    gap: 6px;
  }
  .dashboard-refresh .muted {
    display: none;
  }
  .dashboard-error {
    align-items: flex-start;
    flex-wrap: wrap;
  }
  .dashboard-error button {
    margin-left: 0;
  }
  .upcoming-row {
    flex-wrap: wrap;
  }
  .upcoming-row > div:nth-child(2) {
    flex-basis: calc(100% - 74px);
  }
  .shortcut-panel,
  .assistant-panel {
    padding: 20px;
  }
  .shortcut-grid,
  .assistant-feature-grid {
    grid-template-columns: 1fr;
  }
  .assistant-panel .card-heading {
    align-items: flex-start;
    flex-wrap: wrap;
    gap: 12px;
  }
}

.obs-panel {
  padding: 22px;
  margin-top: 18px;
}

.obs-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-top: 14px;
}

.obs-kpi {
  padding: 14px 16px;
  border: 1px solid #eae5dc;
  border-radius: 10px;
  background: #faf9f6;
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-variant-numeric: tabular-nums;
}

.obs-label {
  font-size: 12px;
  color: #71717a;
}

.obs-kpi strong {
  font-size: 19px;
  font-weight: 600;
  color: #111113;
}

.obs-kpi small {
  font-size: 11.5px;
  color: #8a8a93;
}

.obs-trace-wrap {
  margin-top: 16px;
  overflow-x: auto;
}

.obs-subhead {
  font-size: 12.5px;
  font-weight: 600;
  color: #52525b;
  margin-bottom: 8px;
}

.obs-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}

.obs-table th,
.obs-table td {
  padding: 8px 10px;
  border-bottom: 1px solid #efefef;
  text-align: left;
  white-space: nowrap;
}

.obs-table th {
  color: #71717a;
  font-weight: 600;
  background: #fafafa;
}

.obs-query-cell {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.obs-badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
}

.obs-badge.ok {
  background: #e8f7ee;
  color: #15803d;
}

.obs-badge.error {
  background: #fde8e8;
  color: #d94343;
}

.obs-badge.aborted {
  background: #fef3c7;
  color: #b45309;
}

@media (max-width: 1024px) {
  .obs-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
