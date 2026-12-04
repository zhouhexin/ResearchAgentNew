<script setup lang="ts">
import {onMounted, ref} from 'vue'
import {ElMessageBox} from 'element-plus'
import {api} from '../api'
import {session} from '../api/session'
import type {MemoryConsent, MemoryItem, MemoryNote} from '../types/memory'

const kinds = {preference: '研究偏好', progress: '研究进度', hypothesis: '待验证假设'}
const items = ref<MemoryItem[]>([])
const draft = ref<MemoryNote>()
const editing = ref<MemoryItem>()
const topics = ref('')
const expires = ref('')
const busy = ref(false)
const error = ref('')
const feedback = ref('')
const consent = ref<MemoryConsent>()

async function refresh() {
  const [notes, settings] = await Promise.all([api.personalMemory(), api.memoryConsent()])
  items.value = notes.items
  consent.value = settings
}

function saveConsent() {
  const settings = consent.value
  if (!settings) return
  void perform(async () => {
    consent.value = await api.updateMemoryConsent(settings)
    feedback.value = '已保存记忆授权。'
  })
}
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

onMounted(() => {
  if (session.enabled) void perform(refresh)
})

function status(item: MemoryItem) {
  if (item.status === 'revoked') return '已撤回'
  if (item.status === 'disabled') return '已停用'
  if (item.status === 'pending') return '待核对或确认'
  if (item.note.expires_at && Date.parse(item.note.expires_at) <= Date.now()) return '已过期'
  return '可供选用'
}

function edit(item?: MemoryItem) {
  editing.value = item
  draft.value = item ? {...item.note} : {kind:'preference', title:'', content:'', topics:[], expires_at:null}
  topics.value = draft.value.topics.join('，')
  const date = draft.value.expires_at ? new Date(draft.value.expires_at) : null
  expires.value = date ? new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16) : ''
  error.value = ''
  feedback.value = ''
}

function remember(item: MemoryItem) {
  items.value = [item, ...items.value.filter(current => current.id !== item.id)]
}

function save() {
  if (!draft.value) return
  const note = {...draft.value, title:draft.value.title.trim(), content:draft.value.content.trim(),
    topics:topics.value.split(/[,，]/).map(topic => topic.trim()).filter(Boolean),
    expires_at:expires.value ? new Date(expires.value).toISOString() : null}
  const item = editing.value
  void perform(async () => {
    if (note.kind !== 'preference' && !note.topics.length) throw new Error('请填写至少一个能在新问题中匹配的主题词。')
    if (note.topics.length > 5 || note.topics.some(topic => topic.length > 40)) throw new Error('最多填写 5 个主题词，每个最多 40 个字符。')
    remember(item ? await api.updateMemory(item, note, item.status === 'disabled' ? 'disabled' : 'active') : await api.createMemory(note))
    draft.value = undefined
    feedback.value = '已保存记忆。'
  })
}

function toggle(item: MemoryItem) {
  const next = item.status === 'disabled' ? 'active' : 'disabled'
  void perform(async () => {
    remember(await api.updateMemory(item, item.note, next))
    feedback.value = next === 'active' ? '已启用记忆。' : '已停用记忆。'
  })
}

async function revoke(item: MemoryItem) {
  try {
    await ElMessageBox.confirm('撤回后，这条记忆不能重新启用，绑定它的未完成任务也无法继续使用。', '撤回个人记忆', {
      confirmButtonText:'撤回', cancelButtonText:'取消',
    })
  } catch {
    return
  }
  void perform(async () => {
    remember(await api.revokeMemory(item))
    feedback.value = '已撤回记忆。'
  })
}
</script>

<template>
  <div class="page-heading">
    <div>
      <h1>个人记忆</h1>
      <p>记忆仅本人可见。新对话勾选「使用个人记忆」后，匹配的记录供模型参考。</p>
    </div>
    <nav class="button-row" aria-label="记忆导航">
      <RouterLink to="/memory/lab">实验室公共记忆</RouterLink>
      <RouterLink to="/agent">返回科研对话</RouterLink>
    </nav>
  </div>
  <p v-if="!session.enabled">请登录实验室工作台后管理个人记忆。</p>
  <div v-else class="memory-page">
    <p v-if="error" role="alert" class="error-text">
      {{ error }} <button type="button" class="text-link" :disabled="busy" @click="perform(refresh)">刷新列表</button>
    </p>
    <p v-if="feedback" role="status" class="muted">{{ feedback }}</p>

    <form v-if="consent" class="panel memory-editor" @submit.prevent="saveConsent">
      <h2>记忆授权</h2>
      <label class="consent-option">
        <input v-model="consent.automatic_capture" type="checkbox" :disabled="busy" />
        自动保存新记忆
      </label>
      <small class="muted">允许将对话输入和相关旧记忆发送给配置的模型，用于自动提取、去重和比对。</small>
      <label class="consent-option">
        <input v-model="consent.compare_explicit" type="checkbox" :disabled="busy" />
        比对「请记住」的内容
      </label>
      <small class="muted">允许模型将你指定保存的内容与相关旧记忆比对。关闭时，遇到已有记忆会先保存为待核对。</small>
      <div><el-button native-type="submit" :loading="busy">保存授权</el-button></div>
    </form>

    <form v-if="draft" class="panel memory-editor" @submit.prevent="save">
      <h2>{{ editing ? '编辑记忆' : '添加记忆' }}</h2>
      <div class="memory-fields">
        <label>类型
          <select v-model="draft.kind">
            <option v-for="(label, value) in kinds" :key="value" :value="value">{{ label }}</option>
          </select>
        </label>
        <label>标题<input v-model="draft.title" required maxlength="80" /></label>
      </div>
      <label>内容<textarea v-model="draft.content" required rows="4" maxlength="600" /></label>
      <label>主题词<input v-model="topics" placeholder="例如：深度估计，Jetson" />
        <small class="muted">逗号分隔。当问题包含任一主题词时可匹配。留空仅适用于通用偏好。</small>
      </label>
      <label>有效期（可选）<input v-model="expires" type="datetime-local" /></label>
      <div class="button-row">
        <el-button type="primary" native-type="submit" :loading="busy">保存</el-button>
        <el-button :disabled="busy" @click="draft = undefined">取消</el-button>
      </div>
    </form>
    <el-button v-else type="primary" :disabled="busy" @click="edit()">添加记忆</el-button>

    <p v-if="!items.length && !busy && !error" class="muted">还没有个人记忆。</p>
    <article v-for="item in items" :key="item.id" class="panel memory-item">
      <h2>{{ item.note.title }}</h2>
      <p class="muted">{{ kinds[item.note.kind] }} · {{ status(item) }} · 第 {{ item.revision }} 版</p>
      <p class="memory-content">{{ item.note.content }}</p>
      <p v-if="item.note.topics.length" class="muted">{{ item.note.topics.join(' · ') }}</p>
      <p v-if="item.note.expires_at" class="muted">有效至 {{ new Date(item.note.expires_at).toLocaleString() }}</p>
      <div v-if="item.status !== 'revoked'" class="button-row">
        <el-button v-if="item.status !== 'pending'" :disabled="busy || !!draft" @click="edit(item)">编辑</el-button>
        <el-button v-if="item.status !== 'pending'" :disabled="busy || !!draft" @click="toggle(item)">{{ item.status === 'disabled' ? '启用' : '停用' }}</el-button>
        <el-button type="danger" plain :disabled="busy || !!draft" @click="revoke(item)">撤回</el-button>
      </div>
    </article>
  </div>
</template>

<style scoped>
.memory-page { max-width: 760px; display: grid; gap: 16px; justify-items: start; }
.memory-editor, .memory-item { width: 100%; padding: clamp(16px, 3vw, 24px); }
.memory-editor, .memory-editor label { display: grid; gap: 8px; }
.memory-editor { gap: 16px; }
.memory-editor .consent-option { display: flex; align-items: center; }
.consent-option input { width: auto; }
.memory-editor h2, .memory-item h2 { margin-bottom: 4px; }
.memory-fields { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 2fr); gap: 14px; }
.memory-editor input, .memory-editor select, .memory-editor textarea { width: 100%; color: inherit; background: var(--rp-panel); border: 1px solid var(--rp-border); border-radius: 6px; padding: 8px; }
.memory-editor textarea { resize: vertical; }
.memory-item p { margin-bottom: 8px; }
.memory-content { white-space: pre-wrap; overflow-wrap: anywhere; }
@media (max-width: 520px) {
  .memory-fields { grid-template-columns: 1fr; }
  .page-heading { align-items: start; flex-direction: column; gap: 8px; }
}
</style>
