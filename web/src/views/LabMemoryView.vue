<script setup lang="ts">
import {computed, onMounted, ref} from 'vue'
import {ElMessageBox} from 'element-plus'
import {api} from '../api'
import {session} from '../api/session'
import {useEvidenceStore} from '../stores/evidence'
import type {LabMemoryItem, LabMemoryList, LabMemoryNote} from '../types/memory'

const kinds = {experience:'研究经验', evidence_link:'证据索引', hypothesis:'待验证假设'}
const statuses = {active:'已发布', candidate:'待审核', disabled:'未通过', revoked:'已撤回'}
const tabs = computed(() => {
  const choices: {value:LabMemoryList; label:string}[] = [
    {value:'published', label:'已发布'}, {value:'mine', label:'我的提交'},
  ]
  if (session.user?.role === 'admin') choices.push({value:'review', label:'待审核'})
  return choices
})
const evidence = useEvidenceStore()
const view = ref<LabMemoryList>('published')
const items = ref<LabMemoryItem[]>([])
const offset = ref(0)
const hasMore = ref(false)
const pageSize = ref(30)
const draft = ref<LabMemoryNote>()
const topics = ref('')
const expiry = ref('')
const consent = ref(false)
const reviewing = ref<LabMemoryItem>()
const reason = ref('')
const busy = ref(false)
const error = ref('')
const feedback = ref('')

async function perform(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  feedback.value = ''
  try {
    await action()
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '操作未完成，请重试。'
  } finally {
    busy.value = false
  }
}

async function load(nextView = view.value, nextOffset = offset.value) {
  const page = await api.labMemory(nextView, nextOffset)
  view.value = nextView
  offset.value = nextOffset
  pageSize.value = page.page_size
  hasMore.value = page.has_more
  items.value = page.items
  reviewing.value = undefined
}

onMounted(() => {
  if (session.enabled) void perform(() => load())
})

function startDraft() {
  draft.value = {kind:'experience', title:'', content:'', topics:[], expires_at:null, source_ref:null}
  topics.value = ''
  expiry.value = ''
  consent.value = false
}

function submit() {
  const note = draft.value
  if (!note || !consent.value) return
  void perform(async () => {
    const tags = topics.value.split(/[,，]/).map(tag => tag.trim()).filter(Boolean)
    if (!tags.length || tags.length > 5 || tags.some(tag => tag.length > 40)) {
      throw new Error('请填写 1–5 个主题词，每个最多 40 字。')
    }
    const source = note.source_ref?.trim().toUpperCase() || null
    if ((!source && note.kind === 'evidence_link') || (source && !/^P[1-9]\d{0,9}:E[1-9]\d{0,9}$/.test(source))) {
      throw new Error('请填写形如 P23:E174 的文献库证据编号。')
    }
    await api.submitLabMemory({...note, title:note.title.trim(), content:note.content.trim(), topics:tags,
      source_ref:source, expires_at:expiry.value ? new Date(expiry.value).toISOString() : null}, consent.value)
    draft.value = undefined
    await load('mine', 0)
    feedback.value = '已提交，等待管理员审核。'
  })
}

function canRevoke(item: LabMemoryItem) {
  return item.status !== 'revoked' && (item.owner_id === session.user?.id || session.user?.role === 'admin')
}

function decide(item: LabMemoryItem, decision: 'approve' | 'reject') {
  if (!reason.value.trim()) return
  void perform(async () => {
    await api.reviewLabMemory(item, decision, reason.value.trim())
    reviewing.value = undefined
    await load('review', 0)
    feedback.value = decision === 'approve' ? '该版本已向实验室成员发布。' : '已记录审核结果。'
  })
}

async function revoke(item: LabMemoryItem) {
  try {
    await ElMessageBox.confirm('撤回后，成员的新任务和未完成任务均无法继续使用此版本。', '撤回公共记忆', {
      confirmButtonText:'撤回', cancelButtonText:'取消',
    })
  } catch {
    return
  }
  void perform(async () => {
    await api.revokeLabMemory(item)
    await load(view.value, 0)
    feedback.value = '已撤回记忆。'
  })
}

function openSource(item: LabMemoryItem) {
  if (!item.note.source_ref) return
  void evidence.open(item.note.source_ref, null, () => api.labMemorySource(item))
}
</script>

<template>
  <div class="page-heading">
    <div>
      <h1>实验室公共记忆</h1>
      <p>审核通过的记录供实验室成员选用。新对话勾选后，匹配记录可发送给当前模型。</p>
    </div>
    <nav class="button-row" aria-label="记忆导航">
      <RouterLink to="/memory">个人记忆</RouterLink>
      <RouterLink to="/agent">返回科研对话</RouterLink>
    </nav>
  </div>
  <p v-if="!session.enabled">请登录实验室工作台后查看公共记忆。</p>
  <div v-else class="lab-memory">
    <div class="button-row">
      <el-button v-for="tab in tabs" :key="tab.value" :type="view === tab.value ? 'primary' : 'default'"
                 :aria-pressed="view === tab.value" :disabled="busy"
                 @click="perform(() => load(tab.value, 0))">{{ tab.label }}</el-button>
      <el-button v-if="!draft" :disabled="busy" @click="startDraft">提交记忆</el-button>
    </div>
    <p v-if="error" class="error-text" role="alert">
      {{ error }} <button class="text-link" type="button" :disabled="busy" @click="perform(() => load())">刷新列表</button>
    </p>
    <p v-if="feedback" class="muted" role="status">{{ feedback }}</p>

    <form v-if="draft" class="panel lab-memory-form" @submit.prevent="submit">
      <h2>提交公共记忆</h2>
      <div class="memory-fields">
        <label>类型
          <select v-model="draft.kind">
            <option v-for="(label, value) in kinds" :key="value" :value="value">{{ label }}</option>
          </select>
        </label>
        <label>标题<input v-model="draft.title" required maxlength="80" /></label>
      </div>
      <label>内容<textarea v-model="draft.content" required rows="4" maxlength="600" /></label>
      <label>主题词<input v-model="topics" required placeholder="例如：深度估计，Jetson" />
        <small class="muted">用逗号分隔。问题包含任一主题词时才会匹配。</small>
      </label>
      <div class="memory-fields">
        <label>{{ draft.kind === 'evidence_link' ? '证据编号' : '证据编号（可选）' }}
          <input v-model="draft.source_ref" :required="draft.kind === 'evidence_link'" maxlength="23" placeholder="P23:E174" />
        </label>
        <label>有效期（可选）<input v-model="expiry" type="datetime-local" /></label>
      </div>
      <label class="consent"><input v-model="consent" type="checkbox" required /> 同意审核通过后向实验室成员共享这条记录</label>
      <div class="button-row">
        <el-button type="primary" native-type="submit" :loading="busy" :disabled="!consent">提交审核</el-button>
        <el-button :disabled="busy" @click="draft = undefined">取消</el-button>
      </div>
    </form>

    <p v-if="!items.length && !busy && !error" class="muted">
      {{ view === 'review' ? '暂无待审核记录。' : view === 'mine' ? '你还没有提交记录。' : '暂无已发布的记录。' }}
    </p>
    <article v-for="item in items" :key="item.id" class="panel lab-memory-card">
      <h2>{{ item.note.title }}</h2>
      <p class="muted">{{ kinds[item.note.kind] }} · {{ statuses[item.status] }} · 第 {{ item.revision }} 版 · {{ item.author }}</p>
      <p class="lab-memory-content">{{ item.note.content }}</p>
      <p v-if="item.status === 'active' && item.note.kind === 'experience'" class="muted">经验编号 <code>{{ item.id }}</code></p>
      <p class="muted">{{ item.note.topics.join(' · ') }}</p>
      <p v-if="item.note.expires_at" class="muted">有效至 {{ new Date(item.note.expires_at).toLocaleString() }}</p>
      <p v-if="item.unavailable_reason" class="error-text">{{ item.unavailable_reason }}</p>
      <p v-if="item.reviewer && item.reviewed_at" class="muted">
        审核人 {{ item.reviewer }} · {{ new Date(item.reviewed_at * 1000).toLocaleString() }}
      </p>
      <p v-if="item.review_reason">{{ item.review_reason }}</p>
      <div class="button-row">
        <button v-if="item.note.source_ref && !item.unavailable_reason && ['active','candidate'].includes(item.status)"
                class="text-link" type="button" @click="openSource(item)">核对原文 {{ item.note.source_ref }}</button>
        <el-button v-if="view === 'review' && item.owner_id !== session.user?.id" :disabled="busy"
                   @click="reviewing = item; reason = ''">开始审核</el-button>
        <el-button v-if="canRevoke(item)" type="danger" plain :disabled="busy" @click="revoke(item)">撤回</el-button>
      </div>
      <form v-if="reviewing?.id === item.id" class="review-form" @submit.prevent>
        <label>审核理由<textarea v-model="reason" maxlength="300" rows="3" required
                   placeholder="说明来源、适用范围及是否存在重复或冲突。" /></label>
        <div class="button-row">
          <el-button type="primary" :disabled="busy || !reason.trim() || !!item.unavailable_reason"
                     @click="decide(item, 'approve')">通过并发布</el-button>
          <el-button :disabled="busy || !reason.trim()" @click="decide(item, 'reject')">不通过</el-button>
          <el-button text :disabled="busy" @click="reviewing = undefined">取消</el-button>
        </div>
      </form>
    </article>
    <div v-if="offset || hasMore" class="button-row">
      <el-button :disabled="!offset || busy" @click="perform(() => load(view, offset - pageSize))">上一页</el-button>
      <el-button :disabled="!hasMore || busy" @click="perform(() => load(view, offset + pageSize))">下一页</el-button>
    </div>
  </div>
</template>

<style scoped>
.lab-memory { max-width: 780px; display: grid; gap: 16px; }
.lab-memory-card, .lab-memory-form { padding: clamp(16px, 3vw, 24px); }
.lab-memory-form, .lab-memory-form label, .review-form, .review-form label { display: grid; gap: 8px; }
.lab-memory-form, .review-form { gap: 16px; }
.lab-memory h2 { margin-bottom: 4px; }
.memory-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.lab-memory input:not([type=checkbox]), .lab-memory select, .lab-memory textarea { width:100%; color:inherit; background:var(--rp-panel); border:1px solid var(--rp-border); border-radius:6px; padding:8px; }
.lab-memory textarea { resize: vertical; }
.lab-memory-form .consent { display: flex; align-items: center; }
.lab-memory p { margin-bottom: 8px; }
.lab-memory-content { white-space: pre-wrap; overflow-wrap: anywhere; }
.review-form { padding-top: 16px; }
@media (max-width: 560px) {
  .memory-fields { grid-template-columns: 1fr; }
  .page-heading { align-items: flex-start; flex-direction: column; gap: 8px; }
}
</style>
