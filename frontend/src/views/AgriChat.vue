<script setup lang="ts">
import AuthenticatedImage from '@/components/AuthenticatedImage.vue'
import { ref, computed, onMounted, onBeforeUnmount, nextTick, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useFarmSelectionStore } from '@/stores/farmSelection'
import FieldWeatherPanel from '@/components/FieldWeatherPanel.vue'
import AgriHistoryPanel from '@/components/AgriHistoryPanel.vue'
import { getAgriConversation, transferAgriTurn, getAgriConsultation, getAgentRequest, cancelAgentRequest } from '@/api/agriHistory'
import type { AgriConsultation } from '@/types/agriHistory'
import { errorText } from '@/utils/errorText'
import { newRequestId } from '@/utils/requestId'
import { useAuthStore } from '@/stores/auth'
import { draftOwnerKey, saveScopedDraft, readScopedDraft } from '@/utils/scopedDraft'
import { renderSafeMarkdown } from '@/utils/safeMarkdown'
import { ElMessage, ElMessageBox } from 'element-plus'
import SourceBadge from '@/components/common/SourceBadge.vue'
import { isSprayRecord, toolLabel, type SourceKind } from '@/constants/agri'
import {
  Position,
  Timer,
  InfoFilled,
  Picture,
  RefreshRight,
  RefreshLeft,
  Operation,
  Sunny,
  Close,
  MapLocation,
  Cpu,
  User,
  FirstAidKit,
  ChatDotRound,
  MagicStick
} from '@element-plus/icons-vue'
import {
  getFieldsByFarm,
  getCropPlantings,
  getFarmingRecords,
  uploadDiagnosisImage,
  queryAgriAgentDecision
} from '@/api/agriculture'
import type {
  FieldItem,
  CropPlanting,
  FarmingRecord,
  AgentDecisionResponse,
  AgentDecisionRequest
} from '@/types/agriculture'

interface ChatMessage {
  id: string
  role: 'user' | 'agent'
  time: string
  content?: string
  decision?: AgentDecisionResponse
  loading?: boolean
  imageUrl?: string
  consultation?: AgriConsultation
  busy?: boolean
}

// ==================== 状态定义 ====================
const farmSelection = useFarmSelectionStore()
const { farms, selectedFarmId: currentFarmId } = storeToRefs(farmSelection)
let farmContextReady = false
watch(currentFarmId, id => { if (farmContextReady) void loadFields(id) }, { flush: 'sync' })
const fields = ref<FieldItem[]>([])
const selectedFieldId = ref<number | null>(null)
const activeCrop = ref<CropPlanting | null>(null)
const activeCrops = ref<CropPlanting[]>([])
function selectPlanting(id: number) { activeCrop.value = activeCrops.value.find(crop => crop.id === id) || null; retryRequest.value = null }
const recentRecords = ref<FarmingRecord[]>([])

const selectedField = computed(() => fields.value.find(field => field.id === selectedFieldId.value))
const sprayRecords = computed(() => recentRecords.value.filter(record => isSprayRecord(record.record_type)))
let fieldRevision = 0
let farmRevision = 0

// 对话状态
const messages = ref<ChatMessage[]>([])
const inputQuery = ref('')
const inputImageUrl = ref('')
const sending = ref(false)
const historyLoading = ref(false)
const conversationId = ref<string>()
const conversationFieldId = ref<number | null>(null)
const turnPage = ref(1)
const turnTotal = ref(0)
const historyPanel = ref<InstanceType<typeof AgriHistoryPanel> | null>(null)
const retryRequest = ref<AgentDecisionRequest | null>(null)
const checkingRequest = ref(false)
let chatRevision = 0
const historyReadonly = computed(() => !!conversationId.value && conversationFieldId.value !== selectedFieldId.value)
const chatBodyRef = ref<HTMLElement | null>(null)
const draftAuth = useAuthStore()
const chatDraftNotice = ref('')
const chatDraftScope = () => `chat:${selectedFieldId.value || 'none'}:${activeCrop.value?.id || 'none'}`
let restoringChatDraft = false
watch([inputQuery, inputImageUrl, retryRequest], () => {
  if (restoringChatDraft) return
  const value = { query: inputQuery.value || retryRequest.value?.query || '', image: inputImageUrl.value,
    pending: retryRequest.value, conversation: conversationId.value }
  const hasDraft = value.query || value.image || value.pending
  const owner = draftOwnerKey(draftAuth.user)
  const saved = saveScopedDraft(owner, chatDraftScope(), hasDraft ? value : null)
  chatDraftNotice.value = owner && hasDraft ? (saved ? '本机草稿已保存，7天内可恢复' : '本机无法保存草稿，请保留页面并复制内容') : ''
}, { deep: true, flush: 'sync' })
async function restoreChatDraft() {
  if (sending.value || historyLoading.value) return
  const owner = draftOwnerKey(draftAuth.user)
  const scope = chatDraftScope()
  const saved = readScopedDraft<{ query: string; image: string; pending: AgentDecisionRequest | null; conversation?: string }>(owner, scope)
  if (!saved || typeof saved.query !== 'string' || typeof saved.image !== 'string') { ElMessage.info('当前账号和批次没有可恢复草稿'); return }
  if (saved.pending && (typeof saved.pending.request_id !== 'string' || saved.pending.field_id !== (selectedFieldId.value || undefined) || saved.pending.crop_planting_id !== activeCrop.value?.id)) { ElMessage.error('原提交标识与当前批次不一致，请先核对历史'); return }
  if (saved.conversation) await openConversation(saved.conversation)
  else if (conversationId.value) newConversation()
  if (owner !== draftOwnerKey(draftAuth.user) || scope !== chatDraftScope() || (saved.conversation && conversationId.value !== saved.conversation)) return
  restoringChatDraft = true
  inputQuery.value = saved.query; inputImageUrl.value = saved.image; retryRequest.value = saved.pending
  restoringChatDraft = false
  ElMessage.info('草稿已恢复；已提交的问题可先查对话档案，重试会复用原编号')
}
watch(() => draftOwnerKey(draftAuth.user), () => {
  restoringChatDraft = true; ++chatRevision
  sending.value = false
  inputQuery.value = ''; inputImageUrl.value = ''; retryRequest.value = null; messages.value = []
  conversationId.value = undefined; conversationFieldId.value = null
  restoringChatDraft = false
}, { flush: 'sync' })

// ==================== 输入区：回车发送 ====================

// 中文输入法组词时按回车只是确认候选词，不能发送半句话；Shift+Enter 换行。
function onComposerEnter(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229 || event.shiftKey) return
  event.preventDefault()
  handleSendMessage()
}

// ==================== 输入区：表情选择 ====================
const inputRef = ref()
const emojiList = [
  '😊', '😂', '🤔', '👍', '🙏', '💪', '🌱', '🌾',
  '🍅', '🥒', '🍆', '🌶️', '🌽', '🥕', '🍇', '🍎',
  '🌳', '💧', '☀️', '🌧️', '⛅', '❄️', '🐛', '🦋',
  '🐝', '🌸', '🍀', '⚠️', '✅', '❌', '📌', '💡',
  '🔍', '🧪', '🚜', '📷', '❓', '🧑‍🌾', '🗓️', '📋'
]

// 把光标放到指定位置并聚焦输入框
function focusComposer(pos?: number) {
  nextTick(() => {
    const el = inputRef.value?.textarea as HTMLTextAreaElement | undefined
    if (!el) return
    el.focus()
    const at = pos ?? el.value.length
    el.setSelectionRange(at, at)
  })
}

// 在光标处插入表情（取不到 textarea 时追加到末尾）
function insertEmoji(emoji: string) {
  const el = inputRef.value?.textarea as HTMLTextAreaElement | undefined
  if (!el) {
    inputQuery.value += emoji
    return
  }
  const start = el.selectionStart ?? inputQuery.value.length
  const end = el.selectionEnd ?? start
  inputQuery.value = inputQuery.value.slice(0, start) + emoji + inputQuery.value.slice(end)
  focusComposer(start + emoji.length)
}

// ==================== 建议提问：拖动 / 滚轮横向滚动 ====================
const promptChipsRef = ref<HTMLElement | null>(null)
const chipsDrag = { down: false, startX: 0, startScroll: 0, moved: false }

function onChipsPointerDown(e: PointerEvent) {
  const el = promptChipsRef.value
  if (!el || e.pointerType === 'touch' || e.button !== 0) return // 触屏走原生滚动
  chipsDrag.down = true
  chipsDrag.startX = e.clientX
  chipsDrag.startScroll = el.scrollLeft
  chipsDrag.moved = false
  // 不在按下时捕获指针：捕获后浏览器会把 click 派发给容器而不是按钮，单击建议就失效了
}

function onChipsPointerMove(e: PointerEvent) {
  const el = promptChipsRef.value
  if (!chipsDrag.down || !el) return
  const dx = e.clientX - chipsDrag.startX
  if (!chipsDrag.moved && Math.abs(dx) > 4) {
    chipsDrag.moved = true
    // 确认是拖动后再捕获，拖出容器也能继续滚动
    el.setPointerCapture?.(e.pointerId)
  }
  if (chipsDrag.moved) el.scrollLeft = chipsDrag.startScroll - dx
}

function onChipsPointerUp() {
  chipsDrag.down = false
}

// 拖动后抑制误触点击
function onChipsClickCapture(e: MouseEvent) {
  if (chipsDrag.moved) {
    e.stopPropagation()
    e.preventDefault()
    chipsDrag.moved = false
  }
}

// 纵向滚轮转横向滚动
function onChipsWheel(e: WheelEvent) {
  const el = promptChipsRef.value
  if (!el) return
  if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
    el.scrollLeft += e.deltaY
    e.preventDefault()
  }
}

function newConversation() {
  if (sending.value || historyLoading.value) return
  ++chatRevision
  conversationId.value = undefined
  conversationFieldId.value = null
  retryRequest.value = null
  turnPage.value = 1; turnTotal.value = 0
  messages.value = []
  inputImageUrl.value = ''
}
const showEmptyState = computed(() => !messages.value.length && !historyLoading.value)
async function openConversation(id: string, page = 1) {
  if (sending.value) return
  const revision = ++chatRevision
  historyLoading.value = true
  try {
    const response = await getAgriConversation(id, { offset: (page - 1) * 50, limit: 50 })
    if (revision !== chatRevision) return
    conversationId.value = response.data.conversation.id
    conversationFieldId.value = response.data.conversation.field_ref
    turnPage.value = page; turnTotal.value = response.data.total
    retryRequest.value = null
    messages.value = response.data.items.flatMap(turn => {
      const time = new Date(turn.created_at).toLocaleString()
      return [{ id: `user_${turn.id}`, role: 'user' as const, time, content: turn.query, imageUrl: turn.image_url || undefined },
        { id: turn.id, role: 'agent' as const, time, decision: turn.decision || undefined,
          consultation: turn.consultation || undefined,
          content: turn.status === 'pending' ? '这个问题还在处理，请稍后点“刷新”查看。' : turn.error || undefined }]
    })
    scrollToLatestQuestion()
  } catch (error: any) {
    if (revision === chatRevision) ElMessage.error(errorText(error, '读取对话失败'))
  } finally { if (revision === chatRevision) historyLoading.value = false }
}
async function consult(msg: ChatMessage) {
  if (!msg.decision?.turn_id || msg.busy) return
  try {
    await ElMessageBox.confirm('专家会看到这次的问题和回答、所附照片，以及这块田的档案和近期农事记录。答复会显示在这条回答下面。', '转交农技专家',
      { confirmButtonText: '确认转交', cancelButtonText: '先不转' })
  } catch { return }
  msg.busy = true
  try {
    msg.consultation = (await transferAgriTurn(msg.decision.turn_id)).data
    msg.decision.consultation_id = msg.consultation.id
  } catch (error: any) { ElMessage.error(errorText(error, '转交专家失败')) }
  finally { msg.busy = false }
}
async function refreshConsultation(msg: ChatMessage) {
  const id = msg.consultation?.id || msg.decision?.consultation_id
  if (!id || msg.busy) return
  msg.busy = true
  try { msg.consultation = (await getAgriConsultation(id)).data }
  catch (error: any) { ElMessage.error(errorText(error, '读取专家反馈失败')) }
  finally { msg.busy = false }
}
const localTime = (value?: string | null) => value ? new Date(value).toLocaleString() : '时间未记录'
const consultationStatus = (status?: string) => status
  ? ({ pending: '待专家接单', in_review: '专家处理中', resolved: '专家已答复' } as Record<string, string>)[status] || status
  : '已转交，状态待刷新'

// 快捷推荐问题列表
const quickPrompts = computed(() => {
  const crop = activeCrop.value?.crop || ''
  const stage = activeCrop.value?.growth_stage
  return [
    '今天适合打药吗？',
    crop ? `最近给${crop}用过什么药？` : '最近用过什么药？',
    `${crop}什么时候可以采收？`,
    '未来几天天气怎么样？',
    `${crop}叶片发黄怎么办？`,
    `${crop}${stage && stage !== '待核实' ? `${stage}` : ''}怎么浇水施肥？`
  ]
})

// ==================== 初始化与联动 ====================

async function initData() {
  try {
    if (!await farmSelection.loadFarms()) return
    farmContextReady = true
    await loadFields(currentFarmId.value)
  } catch (err: any) {
    console.warn('获取农场信息失败:', err)
  }
}

async function loadFields(farmId: number | null) {
  newConversation()
  const revision = ++farmRevision
  ++fieldRevision
  fields.value = []; selectedFieldId.value = null; activeCrop.value = null; activeCrops.value = []; recentRecords.value = []
  if (farmId === null) return
  try {
    const res = await getFieldsByFarm(farmId)
    if (revision !== farmRevision) return
    fields.value = res.data.items || []
    const field = farmSelection.pickField(fields.value)
    if (field) {
      selectedFieldId.value = field.id
      await loadFieldDetail(field.id)
    }
  } catch (error) { ElMessage.error(errorText(error, '加载田块失败')) }
}
async function handleFieldSelect(fieldId: number) {
  newConversation()
  selectedFieldId.value = fieldId
  farmSelection.rememberField(fieldId)
  await loadFieldDetail(fieldId)
}
async function loadFieldDetail(fieldId: number) {
  const revision = ++fieldRevision
  activeCrop.value = null; activeCrops.value = []; recentRecords.value = []
  const [crop, records] = await Promise.allSettled([getCropPlantings(fieldId, 'active'), getFarmingRecords(fieldId)])
  if (revision !== fieldRevision || fieldId !== selectedFieldId.value) return
  if (crop.status === 'fulfilled') {
    activeCrops.value = [...(crop.value.data.items || [])].sort((a, b) => b.planting_date.localeCompare(a.planting_date) || b.id - a.id)
    activeCrop.value = activeCrops.value.length === 1 ? activeCrops.value[0] : null
  }
  if (records.status === 'fulfilled') recentRecords.value = records.value.data || []
}
async function uploadChatImage(options: any) {
  try {
    const response = await uploadDiagnosisImage(options.file)
    inputImageUrl.value = response.data.url
    options.onSuccess?.(response.data)
  } catch (error: any) {
    ElMessage.error(errorText(error, '图片上传失败'))
    options.onError?.(error)
  }
}

// ==================== 发送与决策交互 ====================

// 点击建议提问：填入输入框并聚焦，方便补充细节后发送
function applyPrompt(prompt: string) {
  inputQuery.value = prompt
  focusComposer()
}

async function handleSendMessage() {
  const query = inputQuery.value.trim()
  if (activeCrops.value.length > 1 && !activeCrop.value) { ElMessage.error('请先选择本次咨询的作物批次'); return }
  if (!query || sending.value || historyLoading.value || historyReadonly.value || (conversationId.value && turnPage.value !== 1)) return
  const revision = chatRevision
  const draft: AgentDecisionRequest = { query, field_id: selectedFieldId.value || undefined,
    crop_planting_id: activeCrop.value?.id,
    image_url: inputImageUrl.value || undefined, enable_multimodal: true, conversation_id: conversationId.value }
  const old = retryRequest.value
  const payload: AgentDecisionRequest = { ...draft, request_id: old && old.query === draft.query && old.field_id === draft.field_id && old.crop_planting_id === draft.crop_planting_id && old.image_url === draft.image_url && old.conversation_id === draft.conversation_id ? old.request_id : newRequestId() }
  retryRequest.value = payload

  const userTime = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  const userMsgId = 'user_' + Date.now()
  messages.value.push({
    id: userMsgId,
    role: 'user',
    time: userTime,
    content: query,
    imageUrl: payload.image_url
  })

  inputQuery.value = ''
  sending.value = true
  scrollToBottom()

  // 占位等待消息
  const agentMsgId = 'agent_' + Date.now()
  messages.value.push({
    id: agentMsgId,
    role: 'agent',
    time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
    loading: true
  })
  scrollToBottom()

  try {
    const res = await queryAgriAgentDecision(payload)
    if (revision !== chatRevision) return
    retryRequest.value = null
    conversationId.value = res.data.conversation_id || conversationId.value
    conversationFieldId.value = payload.field_id ?? null
    historyPanel.value?.reload()

    // 更新回复
    const targetMsg = messages.value.find(m => m.id === agentMsgId)
    if (targetMsg) {
      targetMsg.loading = false
      targetMsg.decision = res.data
      if (res.data.turn_id) targetMsg.id = res.data.turn_id
      if (res.data.consultation_id) await refreshConsultation(targetMsg)
    }
  } catch (err: any) {
    if (revision !== chatRevision) return
    if ([400, 401, 403, 404, 422].includes(err.response?.status)) retryRequest.value = null
    const targetMsg = messages.value.find(m => m.id === agentMsgId)
    if (targetMsg) {
      targetMsg.loading = false
      targetMsg.content = `这次提问没有得到回答：${errorText(err, '系统繁忙，请稍后重试')}`
    }
    ElMessage.error('未收到结果，分析可能仍在继续；请查询原结果，重试会复用请求编号')
    if (!inputQuery.value) inputQuery.value = query
  } finally {
    if (revision === chatRevision) sending.value = false
    scrollToBottom()
  }
  // Reload the persisted page after success, eliminating duplicate placeholders on replay.
  if (revision === chatRevision && !retryRequest.value && conversationId.value) {
    await openConversation(conversationId.value)
  }
}

async function queryOriginalAnalysis(cancel = false) {
  const pending = retryRequest.value
  if (!pending?.request_id || checkingRequest.value) return
  const owner = draftOwnerKey(draftAuth.user), revision = chatRevision
  checkingRequest.value = true
  try {
    const response = await (cancel ? cancelAgentRequest(pending.request_id) : getAgentRequest(pending.request_id))
    if (revision !== chatRevision || owner !== draftOwnerKey(draftAuth.user) || retryRequest.value?.request_id !== pending.request_id) return
    ElMessage.info(response.data.message)
    if (response.data.status !== 'pending') {
      ++chatRevision
      sending.value = false
      retryRequest.value = null
      await openConversation(response.data.conversation_id)
      historyPanel.value?.reload()
    }
  } catch (error: any) {
    if (revision === chatRevision && owner === draftOwnerKey(draftAuth.user)) ElMessage.error(errorText(error, '查询原回执失败，请保留原编号稍后查询'))
  } finally { checkingRequest.value = false }
}

function scrollToBottom() {
  nextTick(() => {
    if (chatBodyRef.value) {
      chatBodyRef.value.scrollTop = chatBodyRef.value.scrollHeight
    }
  })
}

// 回答出来后停在最新提问处，从问题和结论开始看，而不是直接落到回答末尾
function scrollToLatestQuestion() {
  nextTick(() => {
    const body = chatBodyRef.value
    const latest = body ? [...body.querySelectorAll<HTMLElement>('.message-row.user')].pop() : undefined
    if (body && latest) body.scrollTop += latest.getBoundingClientRect().top - body.getBoundingClientRect().top - 12
  })
}

// 每条依据标出性质：档案/天气/观测是记录，知识库是待核验候选，视觉初诊是模型生成
function evidenceKind(evidence: Record<string, any>): SourceKind {
  const source = String(evidence?.source || '')
  if (source.includes('知识库')) return 'knowledge'
  if (source.includes('视觉') || source.includes('模型')) return 'ai'
  if (source.includes('气象') || source.includes('天气')) return 'forecast'
  if (source.includes('观测') || source.includes('环境')) return 'observation'
  if (source.includes('专家')) return 'expert'
  return 'record'
}

// 只有真的要停、要补信息或没答上来时才加标题；一般说明不加，避免每条回答都像在报警
function verdict(decision: AgentDecisionResponse): { tone: 'stop' | 'caution'; title: string } | null {
  if (decision.answer_source === 'rules' || decision.conclusion.startsWith('【智能分析不可用】')) return { tone: 'caution', title: '暂时没能回答' }
  if (decision.answer_level === 'stop') return { tone: 'stop', title: '先停一下' }
  if (decision.answer_level === 'caution') return { tone: 'caution', title: '还要再确认' }
  // 旧会话没有 answer_level，只提醒重新核对
  return decision.answer_level || decision.can_proceed ? null : { tone: 'caution', title: '较早的回答，作业前请重新核对' }
}
// 标题已经说明了情况，不再重复显示内部标记
const conclusionText = (decision: AgentDecisionResponse) => String(decision.conclusion || '').replace(/^【(?:智能分析不可用|法规硬阻断)】/, '')
const reminders = (decision: AgentDecisionResponse) => (decision.answer_level ? decision.reminders : decision.risks)?.slice(0, 3) || []
const otherRisks = (decision: AgentDecisionResponse) => (decision.risks || []).filter(risk => !reminders(decision).includes(risk))
const traceSummary = (summary: unknown) => typeof summary === 'string' ? summary : ''
// 系统按记录就能回答的问题不必提示找专家，按钮仍在
const suggestsExpert = (decision: AgentDecisionResponse) => decision.need_expert && decision.answer_source !== 'records'

// 署名说清回答是谁给的；旧会话没有来源字段，不替它断言
function senderName(message: ChatMessage) {
  if (message.role === 'user') return '我'
  const source = message.decision?.answer_source
  const from = source ? { records: '按你的记录和天气回答', model: '模型生成，未经核验', mixed: '系统结论 + 模型补充', rules: '' }[source] : ''
  return from ? `AgriMind · ${from}` : 'AgriMind'
}

// ==================== 响应式侧栏与自适应布局 ====================
const leftSidebarOpen = ref(true)
const rightSidebarOpen = ref(true)
const isCompact = ref(false)
const isMobile = ref(false)

function toggleLeftSidebar() {
  if (isCompact.value && !leftSidebarOpen.value) {
    rightSidebarOpen.value = false
  }
  leftSidebarOpen.value = !leftSidebarOpen.value
}

function toggleRightSidebar() {
  if (isCompact.value && !rightSidebarOpen.value) {
    leftSidebarOpen.value = false
  }
  rightSidebarOpen.value = !rightSidebarOpen.value
}

// 断点与全站一致：<768 手机，<1280 侧栏为抽屉（默认收起，避免首屏被遮罩挡住），≥1440 两侧常驻。
// 只在跨过断点时重置；手机地址栏伸缩、软键盘弹起引起的 resize 不会关掉用户刚打开的抽屉。
let responsiveBand = ''
function checkResponsive() {
  if (typeof window === 'undefined') return
  const w = window.innerWidth
  const band = w < 768 ? 'mobile' : w < 1280 ? 'compact' : w < 1440 ? 'wide' : 'full'
  if (band === responsiveBand) return
  responsiveBand = band
  isMobile.value = band === 'mobile'
  isCompact.value = band === 'mobile' || band === 'compact'
  leftSidebarOpen.value = band === 'wide' || band === 'full'
  rightSidebarOpen.value = band === 'full'
}

onMounted(() => {
  initData()
  checkResponsive()
  window.addEventListener('resize', checkResponsive)
})
onBeforeUnmount(() => {
  ++chatRevision; ++farmRevision; ++fieldRevision
  window.removeEventListener('resize', checkResponsive)
})
</script>

<template>
  <div class="agri-chat-container">
    <!-- 移动端/窄屏遮罩层 -->
    <div
      v-if="isCompact && (leftSidebarOpen || rightSidebarOpen)"
      class="sidebar-backdrop"
      @click="leftSidebarOpen = false; rightSidebarOpen = false"
    />

    <!-- 左栏：时空田块上下文与快捷问题 -->
    <aside
      class="left-sidebar"
      :class="{
        'sidebar-collapsed': !leftSidebarOpen,
        'drawer-mode': isCompact,
        'drawer-open': isCompact && leftSidebarOpen
      }"
    >
      <div class="sidebar-header">
        <span class="sidebar-title"><el-icon><MapLocation /></el-icon>当前田块</span>
        <div class="header-tags">
          <el-tag size="small" type="info" effect="plain">随提问附带</el-tag>
          <el-button
            v-if="isCompact"
            circle
            size="small"
            :icon="Close"
            class="close-drawer-btn"
            title="关闭侧栏"
            @click="leftSidebarOpen = false"
          />
        </div>
      </div>

      <!-- 农场与田块选择 -->
      <div class="selector-box">
        <label class="field-label">所属农场</label>
        <el-select
          v-model="currentFarmId"
          :disabled="sending || historyLoading"
          size="default"
          style="width: 100%"
        >
          <el-option
            v-for="farm in farms"
            :key="farm.id"
            :label="farm.name"
            :value="farm.id"
          />
        </el-select>

        <label class="field-label" style="margin-top: 12px">目标田块 / 温室大棚</label>
        <el-select
          v-model="selectedFieldId"
          :disabled="sending || historyLoading"
          size="default"
          style="width: 100%"
          @change="handleFieldSelect"
        >
          <el-option
            v-for="field in fields"
            :key="field.id"
            :label="`${field.name} (${field.area}亩)`"
            :value="field.id"
          />
        </el-select>
      </div>

      <!-- 当前选中田块画像摘要 -->
      <div class="field-card-preview" v-if="selectedFieldId">
        <div class="preview-row">
          <span class="pk">当前作物:</span>
          <span class="pv highlight">{{ activeCrop ? `${activeCrop.crop} - ${activeCrop.variety || '品种未录入'}` : '没有在种的作物' }}</span>
        </div>
        <div class="preview-row">
          <span class="pk">生长阶段:</span>
          <el-tag size="small" type="warning" effect="dark">{{ activeCrop?.growth_stage || '阶段未录入' }}</el-tag>
        </div>
        <div class="preview-row">
          <span class="pk">土壤类型:</span>
          <span class="pv">{{ selectedField?.soil_type || '未录入' }}</span>
        </div>
        <div class="preview-row">
          <span class="pk">定植日期:</span>
          <span class="pv">{{ activeCrop?.planting_date || '未录入' }}</span>
        </div>
      </div>

      <!-- 快捷提问推荐 -->
      <AgriHistoryPanel ref="historyPanel" :disabled="sending || historyLoading" @select="openConversation" @create="newConversation" />
    </aside>

    <!-- 中栏：智能 Agent 决策交互流 (Flex-1) -->
    <main class="chat-main-column">
      <!-- 顶部指示条与自适应侧栏切换开关 -->
      <div class="chat-header">
        <div class="header-toggle-left">
          <el-tooltip :content="leftSidebarOpen ? '收起田块档案栏' : '展开田块档案栏'" placement="bottom">
            <el-button
              size="small"
              class="sidebar-pill-btn"
              :class="{ active: leftSidebarOpen }"
              @click="toggleLeftSidebar"
            >
              <el-icon><Operation /></el-icon>
              <span class="btn-text">田块档案</span>
            </el-button>
          </el-tooltip>
        </div>

        <div class="agent-identity">
          <div class="agent-avatar"><el-icon><Cpu /></el-icon></div>
          <div class="agent-info-text">
            <div class="agent-name-row">
              <span class="agent-name">AgriMind 农事问答</span>
            </div>
            <div class="agent-desc">打药、采收和用药记录按你的登记和天气回答；种植建议由模型生成，仅供参考</div>
          </div>
        </div>

        <div class="header-toggle-right">
          <el-tooltip :content="rightSidebarOpen ? '收起气象与履历栏' : '展开气象与履历栏'" placement="bottom">
            <el-button
              size="small"
              class="sidebar-pill-btn"
              :class="{ active: rightSidebarOpen }"
              @click="toggleRightSidebar"
            >
              <el-icon><Sunny /></el-icon>
              <span class="btn-text">气象与履历</span>
            </el-button>
          </el-tooltip>
        </div>
      </div>

      <div v-if="conversationId" class="archive-toolbar">
        <el-tag size="small" type="info" effect="plain" class="archive-tag">对话已保存</el-tag>
        <span v-if="turnTotal > 50" class="archive-page-info">第 {{ turnPage }} 页<small>（最新在第 1 页）</small></span>
        <el-tooltip content="回答只反映提问当时的记录和天气，隔天再用请重新问一次" placement="bottom">
          <el-icon class="archive-info-icon"><InfoFilled /></el-icon>
        </el-tooltip>
        <div class="archive-toolbar-right">
          <el-button size="small" text :icon="RefreshRight" :disabled="sending || historyLoading" @click="openConversation(conversationId, turnPage)">刷新</el-button>
          <el-pagination v-if="turnTotal > 50" v-model:current-page="turnPage" small layout="prev, pager, next" :page-size="50" :total="turnTotal" :disabled="sending || historyLoading" @current-change="openConversation(conversationId!, $event)" />
        </div>
      </div>
      <p v-if="conversationId && historyReadonly" class="archive-warn">此档案绑定田块 #{{ conversationFieldId ?? '无' }}，与当前选择不同。请先选择原田块再打开档案，或新建对话。</p>
      <p v-if="conversationId && turnPage !== 1" class="archive-warn">请回到第 1 页后继续提问。</p>
      <!-- 对话主体流 -->
      <div class="chat-messages-body" ref="chatBodyRef">
        <div v-if="showEmptyState" class="chat-empty">
          <el-icon class="chat-empty__icon"><ChatDotRound /></el-icon>
          <p class="chat-empty__title">这块田有什么想问的？</p>
          <p class="chat-empty__text">能不能打药、什么时候能采收、用过什么药，会直接按你的记录和天气回答。也可以问种植问题或上传病叶照片，拿不准时再转给农技专家。</p>
        </div>
        <div
          v-for="msg in messages"
          :key="msg.id"
          class="message-row"
          :class="msg.role"
        >
          <!-- 头像 -->
          <div class="msg-avatar">
            <el-icon v-if="msg.role === 'user'"><User /></el-icon>
            <el-icon v-else><Cpu /></el-icon>
          </div>

          <!-- 消息体 -->
          <div class="msg-content-wrapper">
            <div class="msg-meta">
              <span class="sender-name">{{ senderName(msg) }}</span>
              <span class="msg-time">{{ msg.time }}</span>
            </div>

            <!-- 普通文字回复或加载中 -->
            <div v-if="msg.loading" class="loading-bubble">
              <el-icon class="is-loading" style="font-size: 18px"><RefreshRight /></el-icon>
              <span>正在查看这块田的记录和天气…</span>
            </div>

            <div v-else-if="msg.content" class="text-bubble">
              <div class="markdown-body" v-html="renderSafeMarkdown(msg.content)" />
            </div>

            <!-- 结构化决策卡片 -->
            <div v-else-if="msg.decision" class="decision-card">
              <div class="answer-main" :class="verdict(msg.decision)?.tone">
                <div v-if="verdict(msg.decision)" class="answer-title">{{ verdict(msg.decision)?.title }}</div>
                <div class="answer-text markdown-body" v-html="renderSafeMarkdown(conclusionText(msg.decision))" />
              </div>

              <div v-if="msg.decision.explanation" class="card-section">
                <div class="section-title">模型补充<small>未经核验，仅供参考</small></div>
                <div class="section-text markdown-body" v-html="renderSafeMarkdown(msg.decision.explanation)" />
              </div>

              <div v-if="reminders(msg.decision).length" class="card-section">
                <div class="section-title">提醒</div>
                <ul class="reminder-list">
                  <li v-for="(item, index) in reminders(msg.decision)" :key="index"><div class="markdown-body" v-html="renderSafeMarkdown(item)" /></li>
                </ul>
              </div>

              <div v-if="msg.decision.recommendations?.length" class="card-section">
                <div class="section-title">可以这样做</div>
                <div class="rec-steps">
                  <div v-for="(rec, idx) in msg.decision.recommendations" :key="idx" class="rec-step-item">
                    <span class="step-num">{{ idx + 1 }}</span>
                    <div class="step-text markdown-body" v-html="renderSafeMarkdown(rec)" />
                  </div>
                </div>
              </div>

              <el-collapse class="details-collapse">
                <el-collapse-item name="details" title="查看依据和处理过程">
                  <template v-if="otherRisks(msg.decision).length">
                    <div class="detail-title">其他说明</div>
                    <ul class="reminder-list">
                      <li v-for="(risk, index) in otherRisks(msg.decision)" :key="index"><div class="markdown-body" v-html="renderSafeMarkdown(risk)" /></li>
                    </ul>
                  </template>
                  <div class="detail-title">依据</div>
                  <div v-if="msg.decision.evidences?.length" class="evidences-list">
                    <div v-for="(evi, eIdx) in msg.decision.evidences" :key="eIdx" class="evidence-item">
                      <span class="evi-title">
                        <SourceBadge :kind="evidenceKind(evi)" />
                        <span>{{ evi.source || evi.standard_no || evi.title || '依据' }}</span>
                      </span>
                      <div class="evi-desc markdown-body" v-html="renderSafeMarkdown(evi.summary || evi.content || evi.desc || '')" />
                    </div>
                  </div>
                  <div v-else class="evi-desc">这次没有用到田块记录或资料。</div>
                  <template v-if="msg.decision.tool_traces?.length">
                    <div class="detail-title">处理过程</div>
                    <ul class="trace-list">
                      <li v-for="(trace, tIdx) in msg.decision.tool_traces" :key="tIdx">
                        {{ toolLabel(trace.tool_name) }}：{{ trace.status === 'success' ? '成功' : '失败' }}<template v-if="traceSummary(trace.result_summary)">，{{ traceSummary(trace.result_summary) }}</template>
                      </li>
                    </ul>
                  </template>
                </el-collapse-item>
              </el-collapse>
            </div>
            <AuthenticatedImage v-if="msg.imageUrl" :src="msg.imageUrl" alt="本次提交的现场图片" style="max-width:240px;max-height:180px" />
            <div v-if="msg.decision?.consultation_id || msg.consultation" class="consultation-feedback">
              <p>{{ consultationStatus(msg.consultation?.status) }}<small> · 咨询编号 {{ String(msg.consultation?.id || msg.decision?.consultation_id).slice(0, 8) }}</small></p>
              <template v-if="msg.consultation?.answer">
                <strong>专家答复：</strong><div class="markdown-body" v-html="renderSafeMarkdown(msg.consultation.answer)" />
                <p class="share-note">{{ msg.consultation.workflow_verified ? `签署人：${msg.consultation.reviewer_name} · ${localTime(msg.consultation.reviewed_at)}` : '这条较早的答复没有签署记录' }}。答复针对当时的情况，不等于现在的作业许可。</p>
              </template>
              <el-button v-if="msg.consultation?.status !== 'resolved'" size="small" :loading="msg.busy" @click="refreshConsultation(msg)">刷新专家反馈</el-button>
            </div>
            <div v-else-if="msg.decision?.turn_id" class="expert-row">
              <span v-if="suggestsExpert(msg.decision)">这个问题最好请农技专家再看一下。</span>
              <el-button size="small" :loading="msg.busy" @click="consult(msg)">转交农技专家</el-button>
            </div>
          </div>
        </div>
      </div>

      <!-- 底部输入框 -->
      <div class="chat-input-bar">
        <el-select v-if="activeCrops.length > 1" :model-value="activeCrop?.id" :disabled="sending || historyLoading || historyReadonly" @change="selectPlanting" style="width:100%;margin-bottom:8px" aria-label="选择作物批次">
          <el-option v-for="crop in activeCrops" :key="crop.id" :value="crop.id" :label="`${crop.crop} · ${crop.variety || '品种未录入'} · 批次#${crop.id}`" />
        </el-select>
        <div class="prompt-chips-container" v-if="quickPrompts.length > 0">
          <div class="prompt-lead">
            <span class="prompt-lead-text"><el-icon><MagicStick /></el-icon>建议提问</span>
          </div>
          <div
            ref="promptChipsRef"
            class="prompt-chips input-prompts"
            aria-label="场景提问模板"
            @pointerdown="onChipsPointerDown"
            @pointermove="onChipsPointerMove"
            @pointerup="onChipsPointerUp"
            @pointercancel="onChipsPointerUp"
            @wheel="onChipsWheel"
            @click.capture="onChipsClickCapture"
          >
            <el-button
              v-for="prompt in quickPrompts"
              :key="prompt"
              round
              size="small"
              class="quick-prompt-btn"
              :disabled="sending || historyLoading || historyReadonly"
              @click="applyPrompt(prompt)"
            >
              {{ prompt }}
            </el-button>
          </div>
        </div>
        <!-- 草稿状态提示（有内容时才显示） -->
        <p v-if="chatDraftNotice" class="draft-notice">{{ chatDraftNotice }}</p>
        <!-- 输入框：上传图片 / 表情 / 发送集成在框内右侧 -->
        <div class="input-box">
          <div v-if="inputImageUrl" class="input-image-preview">
            <AuthenticatedImage :src="inputImageUrl" alt="已上传现场图片" class="preview-thumb" />
            <el-button text size="small" :icon="Close" class="preview-remove" title="移除图片" @click="inputImageUrl = ''" />
          </div>
          <el-input
            ref="inputRef"
            v-model="inputQuery"
            placeholder="直接问，例如：明天能打药吗？"
            :autosize="{ minRows: 1, maxRows: 4 }"
            type="textarea"
            resize="none"
            class="main-textarea"
            aria-label="农事咨询内容"
            @keydown.enter="onComposerEnter"
          />
          <div class="input-toolbar">
            <span class="composer-hint">Enter 发送，Shift + Enter 换行</span>
            <el-button text class="icon-btn restore-draft-btn" :icon="RefreshLeft" :disabled="sending || historyLoading" title="恢复本机草稿 / 原提问编号" aria-label="恢复本机草稿" @click="restoreChatDraft" />
            <template v-if="retryRequest">
              <el-button text :loading="checkingRequest" @click="queryOriginalAnalysis()">查询原结果</el-button>
              <el-button text :disabled="checkingRequest" @click="queryOriginalAnalysis(true)">取消本次分析</el-button>
            </template>
            <el-popover placement="top-end" :width="308" trigger="click" popper-class="emoji-popper">
              <template #reference>
                <el-button text class="icon-btn emoji-trigger" :disabled="sending || historyLoading || historyReadonly" title="插入表情" aria-label="插入表情">😊</el-button>
              </template>
              <div class="emoji-grid" role="listbox" aria-label="表情">
                <button v-for="emoji in emojiList" :key="emoji" type="button" class="emoji-item" :aria-label="`插入 ${emoji}`" @click="insertEmoji(emoji)">{{ emoji }}</button>
              </div>
            </el-popover>
            <el-upload :http-request="uploadChatImage" :show-file-list="false" accept="image/jpeg,image/png,image/webp" :disabled="sending || historyLoading || historyReadonly">
              <el-button text class="icon-btn" :icon="Picture" :disabled="sending || historyLoading || historyReadonly" title="上传现场图片" aria-label="上传现场图片" />
            </el-upload>
            <el-button
              type="primary"
              class="send-btn"
              :loading="sending"
              :disabled="historyLoading || historyReadonly || (conversationId && turnPage !== 1)"
              :icon="Position"
              @click="handleSendMessage"
            >
              发送
            </el-button>
          </div>
        </div>
      </div>
    </main>

    <!-- 右栏：实时微气象传感器与近期农事履历 -->
    <aside
      class="right-sidebar"
      :class="{
        'sidebar-collapsed': !rightSidebarOpen,
        'drawer-mode': isCompact,
        'drawer-open': isCompact && rightSidebarOpen
      }"
    >
      <div class="sidebar-header right-sidebar-header" v-if="isCompact">
        <span class="sidebar-title"><el-icon><Sunny /></el-icon>天气参考与用药履历</span>
        <el-button
          circle
          size="small"
          :icon="Close"
          class="close-drawer-btn"
          title="关闭侧栏"
          @click="rightSidebarOpen = false"
        />
      </div>

      <div class="side-card"><FieldWeatherPanel :field-id="selectedFieldId" /></div>

      <!-- 近期农事施药与安全间隔期 -->
      <div class="side-card">
        <div class="side-card-title">
          <el-icon><Timer /></el-icon>
          <span>近期植保用药履历</span>
          <SourceBadge kind="record" />
        </div>

        <div v-if="sprayRecords.length === 0" class="empty-rec">
          当前地块近期无植保用药记录
        </div>
        <div v-else class="rec-list">
          <div
            v-for="rec in sprayRecords.slice(0, 3)"
            :key="rec.id"
            class="mini-rec-item"
          >
            <div class="mini-rec-head">
              <span class="rec-name"><el-icon><FirstAidKit /></el-icon>{{ rec.chemical_name || '投入品未录入' }}</span>
              <span class="rec-date">{{ rec.operation_date }}</span>
            </div>
            <div class="mini-rec-detail">
              <span>剂量: {{ rec.dosage || '未录入' }}</span>
              <el-tag size="small" type="warning" effect="light" v-if="rec.safety_interval_days">
                安全间隔期 {{ rec.safety_interval_days }} 天（录入值）
              </el-tag>
            </div>
          </div>
        </div>
      </div>

    </aside>
  </div>
</template>

<style scoped>
/* 建议提问横向滑轨容器 (Art Design Pro 规范) */
.prompt-chips-container {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  overflow: hidden;
  padding: 2px 0;
}

.prompt-lead {
  display: flex;
  align-items: center;
  flex-shrink: 0;
}

.prompt-lead-text {
  display: inline-flex;
  align-items: center;
  gap: var(--app-space-1);
  font-size: var(--app-text-xs);
  font-weight: 600;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  border: 1px solid var(--el-color-primary-light-7);
  padding: 3px var(--app-space-2);
  border-radius: var(--app-radius-sm);
  white-space: nowrap;
}

.prompt-chips.input-prompts {
  display: flex !important;
  flex-direction: row !important;
  flex-wrap: nowrap !important;
  overflow-x: auto !important;
  gap: 8px;
  margin-bottom: 0 !important;
  padding: 2px 0;
  cursor: grab;
  /* 隐藏滚动条但保留滑动（拖拽/滚轮/触屏均可用） */
  scrollbar-width: none;
  -ms-overflow-style: none;
}

.prompt-chips.input-prompts:active {
  cursor: grabbing;
}

.prompt-chips.input-prompts::-webkit-scrollbar {
  display: none;
}

.prompt-chips.input-prompts :deep(.el-button),
.prompt-chips.input-prompts .quick-prompt-btn {
  flex-shrink: 0;
  white-space: nowrap !important;
  height: 28px;
  padding: 0 14px;
  font-size: var(--app-text-xs);
  color: var(--app-text-secondary);
  background: var(--app-surface-2);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-round);
  transition: var(--app-transition);
  margin-left: 0 !important;
}

.prompt-chips.input-prompts :deep(.el-button:hover),
.prompt-chips.input-prompts .quick-prompt-btn:hover {
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary-light-7);
  color: var(--el-color-primary);
  transform: translateY(-1px);
  box-shadow: var(--app-shadow-sm);
}

/* 归档视图顶部条：单行紧凑，释放对话区空间 */
.archive-toolbar {
  display: flex;
  align-items: center;
  gap: var(--app-space-2);
  padding: 6px var(--app-space-4);
  background: var(--app-surface);
  border-bottom: 1px solid var(--app-border-light);
  color: var(--app-text-secondary);
  font-size: var(--app-text-xs);
}

.archive-tag {
  flex-shrink: 0;
}

.archive-page-info {
  white-space: nowrap;
}

.archive-info-icon {
  color: var(--app-text-placeholder);
  cursor: help;
  flex-shrink: 0;
}

.archive-toolbar-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: var(--app-space-2);
}

.archive-warn {
  margin: 0;
  padding: 6px var(--app-space-4);
  background: var(--el-color-warning-light-9);
  border-bottom: 1px solid var(--app-border-light);
  color: var(--el-color-warning-dark-2);
  font-size: var(--app-text-xs);
}

.consultation-feedback {
  padding: var(--app-space-3);
  background: var(--app-surface-2);
  border: 1px solid var(--app-border-light);
  border-radius: var(--app-radius-md);
  margin-top: var(--app-space-2);
}

.agri-chat-container {
  position: relative;
  display: flex;
  width: 100%;
  max-width: 100%;
  height: calc(100vh - 60px);
  height: calc(100dvh - 60px);
  background-color: var(--app-bg);
  overflow: hidden;
  box-sizing: border-box;
}

/* 抽屉半透明遮罩 */
.sidebar-backdrop {
  position: fixed;
  inset: 0;
  background: var(--el-overlay-color-lighter);
  backdrop-filter: blur(2px);
  z-index: 150;
  transition: opacity 0.25s ease;
}

/* ================= 左栏 ================= */
.left-sidebar {
  width: 250px;
  min-width: 250px;
  flex-shrink: 0;
  background: var(--app-surface);
  border-right: 1px solid var(--app-border-light);
  display: flex;
  flex-direction: column;
  padding: var(--app-space-4);
  overflow-y: auto;
  transition: width 0.25s cubic-bezier(0.4, 0, 0.2, 1), min-width 0.25s, padding 0.25s, opacity 0.2s;
  box-sizing: border-box;
}

.left-sidebar.sidebar-collapsed {
  width: 0 !important;
  min-width: 0 !important;
  padding: 0 !important;
  opacity: 0 !important;
  overflow: hidden !important;
  border-right: none !important;
  pointer-events: none;
}

/* 窄屏与移动端抽屉模式 */
.left-sidebar.drawer-mode {
  position: fixed;
  top: 0;
  bottom: 0;
  left: 0;
  z-index: 200;
  width: 290px !important;
  min-width: 290px !important;
  box-shadow: var(--app-shadow-lg);
  transform: translateX(-100%);
  transition: transform 0.28s cubic-bezier(0.4, 0, 0.2, 1);
}

.left-sidebar.drawer-mode.drawer-open {
  transform: translateX(0);
  opacity: 1 !important;
  pointer-events: auto;
}

.sidebar-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 14px;
}

.sidebar-title {
  display: inline-flex;
  align-items: center;
  gap: var(--app-space-1);
  font-size: var(--app-text-base);
  font-weight: 600;
  color: var(--app-text);
}

.header-tags {
  display: flex;
  align-items: center;
  gap: 6px;
}

.close-drawer-btn {
  width: 24px;
  height: 24px;
  padding: 0;
}

.selector-box {
  margin-bottom: 14px;
}

.field-label {
  display: block;
  font-size: var(--app-text-xs);
  color: var(--app-text-secondary);
  margin-bottom: var(--app-space-1);
  font-weight: 500;
}

.field-card-preview {
  background: var(--app-surface-2);
  border: 1px solid var(--app-border-light);
  border-radius: var(--app-radius-md);
  padding: 10px var(--app-space-3);
  margin-bottom: 14px;
}

.preview-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: var(--app-text-xs);
  margin-bottom: 6px;
}

.preview-row:last-child {
  margin-bottom: 0;
}

.preview-row .pk {
  color: var(--app-text-placeholder);
}

.preview-row .pv {
  color: var(--app-text);
  font-weight: 500;
}

.preview-row .pv.highlight {
  color: var(--el-color-primary);
  font-weight: 600;
}

/* ================= 中栏 ================= */
.chat-main-column {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  background: var(--app-bg);
  position: relative;
  overflow: hidden;
}

.chat-header {
  background: var(--app-surface);
  padding: 10px var(--app-space-4);
  border-bottom: 1px solid var(--app-border-light);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--app-space-3);
  box-shadow: var(--app-shadow-sm);
  flex-shrink: 0;
}

.header-toggle-left, .header-toggle-right {
  flex-shrink: 0;
}

.sidebar-pill-btn {
  height: 32px;
  padding: 0 10px;
  border-radius: var(--app-radius-md);
  border: 1px solid var(--app-border);
  color: var(--app-text-secondary);
  background: var(--app-surface);
  font-size: var(--app-text-xs);
  transition: var(--app-transition);
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.sidebar-pill-btn:hover {
  color: var(--el-color-primary);
  border-color: var(--el-color-primary-light-7);
  background: var(--el-color-primary-light-9);
}

.sidebar-pill-btn.active {
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
  border-color: var(--el-color-primary-light-7);
}

.agent-identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.agent-avatar {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  background: var(--el-color-primary-light-9);
  border: 1px solid var(--el-color-primary-light-7);
  color: var(--el-color-primary);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: var(--app-text-xl);
  flex-shrink: 0;
}

.agent-info-text {
  min-width: 0;
}

.agent-name-row {
  display: flex;
  align-items: center;
  gap: var(--app-space-2);
}

.agent-name {
  font-size: var(--app-text-base);
  font-weight: 700;
  color: var(--app-text);
  white-space: nowrap;
}

.agent-desc {
  font-size: var(--app-text-xs);
  color: var(--app-text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.chat-messages-body {
  flex: 1;
  padding: var(--app-space-5);
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: var(--app-space-5);
}

.message-row {
  display: flex;
  gap: var(--app-space-3);
  max-width: 88%;
}

.message-row.user {
  align-self: flex-end;
  flex-direction: row-reverse;
}

.message-row.agent {
  align-self: flex-start;
}

.msg-avatar {
  width: 38px;
  height: 38px;
  border-radius: 50%;
  background: var(--app-surface-2);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: var(--app-text-2xl);
  flex-shrink: 0;
  border: 1px solid var(--app-border);
  color: var(--app-text-secondary);
}

.message-row.user .msg-avatar {
  background: var(--el-color-primary-light-8);
  border-color: var(--el-color-primary-light-7);
  color: var(--el-color-primary-dark-2);
}

.msg-content-wrapper {
  display: flex;
  flex-direction: column;
}

.message-row.user .msg-content-wrapper {
  align-items: flex-end;
}

.msg-meta {
  font-size: var(--app-text-xs);
  color: var(--app-text-placeholder);
  margin-bottom: var(--app-space-1);
  display: flex;
  gap: var(--app-space-2);
}

.text-bubble {
  background: var(--app-surface);
  border: 1px solid var(--app-border-light);
  border-radius: var(--app-radius-xl) var(--app-radius-xl) var(--app-radius-xl) var(--app-radius-sm);
  padding: var(--app-space-3) var(--app-space-4);
  font-size: var(--app-text-base);
  color: var(--app-text);
  line-height: 1.6;
  box-shadow: var(--app-shadow-sm);
}

.message-row.user .text-bubble {
  background: var(--el-color-primary);
  color: var(--el-color-white);
  border-color: var(--el-color-primary);
  border-radius: var(--app-radius-xl) var(--app-radius-xl) var(--app-radius-sm) var(--app-radius-xl);
  box-shadow: var(--app-shadow-sm);
}

.loading-bubble {
  background: var(--app-surface);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-xl);
  padding: var(--app-space-3) var(--app-space-4);
  font-size: var(--app-text-sm);
  color: var(--app-text-secondary);
  display: flex;
  align-items: center;
  gap: var(--app-space-2);
}

/* 决策卡片 */
.decision-card {
  background: var(--app-surface);
  border-radius: var(--app-radius-xl);
  border: 1px solid var(--app-border-light);
  box-shadow: var(--app-shadow-md);
  overflow: hidden;
  width: 100%;
  max-width: 640px;
  box-sizing: border-box;
}

.answer-main {
  padding: var(--app-space-4) var(--app-space-5);
  border-left: 4px solid transparent;
}

.answer-main.stop {
  border-left-color: var(--el-color-danger);
}

.answer-main.caution {
  border-left-color: var(--el-color-warning);
}

.answer-title {
  margin-bottom: var(--app-space-1);
  font-size: var(--app-text-sm);
  font-weight: 700;
}

.answer-main.stop .answer-title {
  color: var(--el-color-danger-dark-2);
}

.answer-main.caution .answer-title {
  color: var(--el-color-warning-dark-2);
}

.answer-text {
  font-size: var(--app-text-base);
  line-height: 1.7;
  color: var(--app-text);
}

.card-section {
  padding: var(--app-space-3) var(--app-space-5);
  border-top: 1px solid var(--app-border-light);
}

.section-title,
.detail-title {
  margin-bottom: 6px;
  font-size: var(--app-text-sm);
  font-weight: 600;
  color: var(--app-text);
}

.section-title small {
  margin-left: var(--app-space-2);
  font-weight: 400;
  color: var(--app-text-secondary);
}

.detail-title:not(:first-child) {
  margin-top: var(--app-space-3);
}

.section-text {
  font-size: var(--app-text-sm);
  line-height: 1.7;
  color: var(--app-text);
}

.reminder-list,
.trace-list {
  margin: 0;
  padding-left: var(--app-space-5);
  font-size: var(--app-text-sm);
  line-height: 1.6;
  color: var(--app-text-secondary);
}

.trace-list {
  font-size: var(--app-text-xs);
}

.rec-steps {
  display: flex;
  flex-direction: column;
  gap: var(--app-space-2);
}

.rec-step-item {
  display: flex;
  align-items: flex-start;
  gap: var(--app-space-2);
  font-size: var(--app-text-sm);
  color: var(--app-text);
}

.step-num {
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
  font-size: var(--app-text-xs);
  font-weight: 700;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 2px;
}

.details-collapse {
  border: none;
  border-top: 1px solid var(--app-border-light);
  padding: 0 var(--app-space-5);
}

.details-collapse :deep(.el-collapse-item__header) {
  color: var(--app-text-secondary);
}

.details-collapse :deep(.el-collapse-item__wrap),
.details-collapse :deep(.el-collapse-item__header) {
  border-bottom: none;
}

.expert-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--app-space-2);
  margin-top: var(--app-space-2);
  font-size: var(--app-text-sm);
  color: var(--app-text-secondary);
}

.consultation-feedback {
  font-size: var(--app-text-sm);
}

.consultation-feedback p {
  margin: 0 0 var(--app-space-2);
}

.evidences-list {
  display: flex;
  flex-direction: column;
  gap: var(--app-space-2);
}

.evidence-item {
  background: var(--app-surface-2);
  padding: var(--app-space-2) 10px;
  border-radius: var(--app-radius-sm);
}

.evi-title {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--app-space-2);
  font-size: var(--app-text-xs);
  font-weight: 500;
  color: var(--app-text);
}

/* 新对话空状态 */
.chat-empty {
  max-width: 460px;
  margin: 12vh auto 0;
  padding: 0 var(--app-space-4);
  text-align: center;
  color: var(--app-text-secondary);
}

.chat-empty__icon {
  font-size: 32px;
  color: var(--app-text-placeholder);
}

.chat-empty__title {
  margin: var(--app-space-2) 0 var(--app-space-1);
  font-size: var(--app-text-lg);
  font-weight: 600;
  color: var(--app-text);
}

.chat-empty__text {
  margin: 0;
  font-size: var(--app-text-sm);
  line-height: 1.7;
}

.share-note {
  margin: 0 0 var(--app-space-2);
  font-size: var(--app-text-xs);
  color: var(--app-text-secondary);
}

.composer-hint {
  margin-right: auto;
  font-size: var(--app-text-xs);
  color: var(--app-text-placeholder);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}

.emoji-trigger {
  font-size: 17px;
  line-height: 1;
}

@media (max-width: 767px) {
  .composer-hint { display: none; }
}

.evi-desc {
  margin: var(--app-space-1) 0 0;
  font-size: var(--app-text-xs);
  color: var(--app-text-secondary);
}

/* 底部输入框 */
.chat-input-bar {
  background: var(--app-surface);
  border-top: 1px solid var(--app-border-light);
  padding: 14px var(--app-space-5);
}

/* 一体化输入框：textarea + 框内右侧工具行 */
.input-box {
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-lg);
  background: var(--app-surface);
  padding: 6px 12px 6px;
  transition: var(--app-transition);
}

.input-box:focus-within {
  border-color: var(--el-color-primary);
  box-shadow: 0 0 0 2px var(--el-color-primary-light-8);
}

.input-image-preview {
  display: inline-flex;
  align-items: center;
  gap: var(--app-space-2);
  margin: 4px 0;
  padding: 4px;
  background: var(--app-surface-2);
  border-radius: var(--app-radius-md);
}

.preview-thumb {
  width: 48px;
  height: 48px;
  object-fit: cover;
  border-radius: var(--app-radius-sm);
  border: 1px solid var(--app-border-light);
}

.preview-remove {
  color: var(--app-text-secondary);
}

.preview-remove:hover {
  color: var(--el-color-danger);
}

.main-textarea :deep(.el-textarea__inner) {
  border: none;
  box-shadow: none;
  background: transparent;
  /* 行高 1.5 + 上下 2px，输入区高度微降 */
  padding: 2px;
  line-height: 1.5;
  transition: none;
}

/* 草稿提示：小字次要色，弱化存在 */
.draft-notice {
  margin: 0 0 6px 2px;
  font-size: var(--app-text-xs);
  color: var(--app-text-placeholder);
  line-height: 1.4;
}

.input-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 2px;
}

/* 左侧是快捷键提示，按钮整体靠右 */
.restore-draft-btn {
  margin-left: var(--app-space-2);
}

.input-toolbar .icon-btn {
  font-size: 18px;
  color: var(--app-text-secondary);
  padding: 6px;
  border-radius: var(--app-radius-sm);
  transition: var(--app-transition);
}

.input-toolbar .icon-btn:hover {
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}

.send-btn {
  height: 34px;
  padding: 0 18px;
  margin-left: var(--app-space-2);
  border-radius: var(--app-radius-round);
  background: var(--el-color-primary);
  border: none;
  font-weight: 600;
  box-shadow: var(--app-shadow-sm);
  transition: var(--app-transition);
}

.send-btn:hover {
  background: var(--el-color-primary-light-3);
  transform: translateY(-1px);
  box-shadow: var(--app-shadow-md);
}

/* ================= 右栏 ================= */
.right-sidebar {
  width: 360px;
  min-width: 360px;
  flex-shrink: 0;
  background: var(--app-surface);
  border-left: 1px solid var(--app-border-light);
  padding: var(--app-space-4);
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
  transition: width 0.25s cubic-bezier(0.4, 0, 0.2, 1), min-width 0.25s, padding 0.25s, opacity 0.2s;
  box-sizing: border-box;
}

.right-sidebar.sidebar-collapsed {
  width: 0 !important;
  min-width: 0 !important;
  padding: 0 !important;
  opacity: 0 !important;
  overflow: hidden !important;
  border-left: none !important;
  pointer-events: none;
}

/* 窄屏与移动端抽屉模式 */
.right-sidebar.drawer-mode {
  position: fixed;
  top: 0;
  bottom: 0;
  right: 0;
  z-index: 200;
  width: 360px !important;
  min-width: 360px !important;
  box-shadow: var(--app-shadow-lg);
  transform: translateX(100%);
  transition: transform 0.28s cubic-bezier(0.4, 0, 0.2, 1);
}

.right-sidebar.drawer-mode.drawer-open {
  transform: translateX(0);
  opacity: 1 !important;
  pointer-events: auto;
}

.right-sidebar-header {
  margin-bottom: var(--app-space-2);
}

.side-card {
  background: var(--app-surface-2);
  border: 1px solid var(--app-border-light);
  border-radius: var(--app-radius-xl);
  padding: 14px;
  box-shadow: var(--app-shadow-sm);
}

.side-card-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: var(--app-text-sm);
  font-weight: 600;
  color: var(--app-text);
  margin-bottom: var(--app-space-3);
}

.rec-list {
  display: flex;
  flex-direction: column;
  gap: var(--app-space-2);
}

.mini-rec-item {
  background: var(--app-surface);
  border: 1px solid var(--app-border-light);
  border-radius: var(--app-radius-md);
  padding: var(--app-space-2) 10px;
}

.mini-rec-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: var(--app-text-xs);
  font-weight: 600;
}

.rec-name {
  display: inline-flex;
  align-items: center;
  gap: var(--app-space-1);
  color: var(--app-text);
}

.rec-date {
  font-size: var(--app-text-xs);
  color: var(--app-text-placeholder);
  font-weight: normal;
}

.mini-rec-detail {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: var(--app-text-xs);
  color: var(--app-text-secondary);
  margin-top: var(--app-space-1);
}

.empty-rec {
  font-size: var(--app-text-xs);
  color: var(--app-text-placeholder);
  text-align: center;
  padding: 10px 0;
}

.side-card > p {
  margin: 0;
  font-size: var(--app-text-xs);
  color: var(--app-text-secondary);
  line-height: 1.6;
}

/* ================= 响应式媒体查询 (移动端与窄屏适配) ================= */
@media (max-width: 1280px) {
  .agent-desc {
    display: none;
  }
}

@media (max-width: 768px) {
  .chat-header {
    padding: var(--app-space-2) 10px;
    gap: 6px;
  }

  .agent-desc {
    display: none;
  }

  .btn-text {
    display: none;
  }

  .sidebar-pill-btn {
    padding: 0 var(--app-space-2);
    height: 34px;
  }

  .agent-avatar {
    width: 28px;
    height: 28px;
    font-size: var(--app-text-lg);
  }

  .agent-name {
    font-size: var(--app-text-sm);
    max-width: 130px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .message-row {
    max-width: 96%;
    gap: var(--app-space-2);
  }

  .msg-avatar {
    width: 30px;
    height: 30px;
    font-size: var(--app-text-lg);
  }

  .text-bubble {
    padding: var(--app-space-2) var(--app-space-3);
    font-size: var(--app-text-sm);
    border-radius: var(--app-radius-xl) var(--app-radius-xl) var(--app-radius-xl) var(--app-radius-sm);
  }

  .message-row.user .text-bubble {
    border-radius: var(--app-radius-xl) var(--app-radius-xl) var(--app-radius-sm) var(--app-radius-xl);
  }

  .decision-card {
    max-width: 100%;
  }

  .answer-main {
    padding: var(--app-space-3) var(--app-space-4);
  }

  .card-section,
  .details-collapse {
    padding-left: var(--app-space-4);
    padding-right: var(--app-space-4);
  }

  .chat-messages-body {
    padding: 10px;
    gap: var(--app-space-3);
  }

  .chat-input-bar {
    padding: var(--app-space-2) 10px;
  }

  .prompt-chips-container {
    gap: 6px;
    margin-bottom: 6px;
  }

  .prompt-lead-text {
    font-size: var(--app-text-xs);
    padding: 2px 6px;
  }

  .archive-toolbar {
    padding: 4px 10px;
  }

  .archive-page-info small {
    display: none;
  }

  .left-sidebar.drawer-mode,
  .right-sidebar.drawer-mode {
    width: min(88vw, 340px) !important;
    min-width: unset !important;
  }

  .send-btn {
    height: 32px;
    padding: 0 var(--app-space-3);
    font-size: var(--app-text-sm);
  }
}
</style>

<!-- 表情弹层样式（el-popover 传送至 body，需非 scoped） -->
<style>
.emoji-popper {
  padding: var(--app-space-2) !important;
}

.emoji-popper .emoji-grid {
  display: grid;
  grid-template-columns: repeat(8, 1fr);
  gap: 2px;
}

.emoji-popper .emoji-item {
  font-size: 20px;
  line-height: 1.4;
  text-align: center;
  padding: 5px 0;
  border: 0;
  background: transparent;
  border-radius: var(--app-radius-sm);
  cursor: pointer;
  user-select: none;
}

.emoji-popper .emoji-item:hover,
.emoji-popper .emoji-item:focus-visible {
  background: var(--app-hover);
}
</style>
