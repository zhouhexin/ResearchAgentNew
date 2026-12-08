<script setup lang="ts">
import {computed, onUnmounted, ref, watch} from 'vue'
import {useRoute, useRouter} from 'vue-router'
import {ElMessageBox} from 'element-plus'
import {api, mode} from '../api'
import {session} from '../api/session'
import type {DialogueEvidence, DialogueMemoryText, DialogueReply, DialogueRun} from '../types/dialogue'
import type {MemorySnapshot} from '../types/memory'
import EvidenceCitation from './EvidenceCitation.vue'

const route = useRoute()
const router = useRouter()
const isDemo = mode() === 'demo'
const input = ref('')
const useMemory = ref(false)
const useLabMemory = ref(false)
const paperIds = ref('')
const run = ref<DialogueRun>()
const error = ref('')
const sending = ref(false)
const contributing = ref(false)
const contributionNotice = ref('')
const loading = ref(false)
const expandedMemory = ref<DialogueMemoryText[] | null>(null)
const loadingMemory = ref(false)
const memoryError = ref('')
const runId = computed(() => typeof route.query.runId === 'string' ? route.query.runId : '')
const workflow = computed(() => session.enabled && typeof route.query.sop === 'string' ? {
  id:route.query.sop, revision:Number(route.query.revision), preview:route.query.preview === '1',
  title: typeof route.query.sopTitle === 'string' ? route.query.sopTitle : '科研 SOP',
} : undefined)
const waiting = computed(() => run.value?.pending)
const result = computed(() => run.value?.result)
const lookupNotes = computed(() => expandedMemory.value ?? run.value?.memory_summaries ?? run.value?.memory_originals)
const active = computed(() => run.value?.status === 'queued' || run.value?.status === 'running')
const minimum = computed(() => waiting.value?.kind === 'clarify' ? 1 : 2)
const editable = computed(() => !runId.value || waiting.value?.kind === 'clarify')
let timer: ReturnType<typeof setTimeout> | undefined
let generation = 0
let requestId: string | undefined

function showError(cause: unknown) {
  error.value = cause instanceof Error ? cause.message : '无法读取科研任务。'
}

function memoryUsage(snapshot: MemorySnapshot, operations?: string[]) {
  const count = snapshot.entries.length
  if (snapshot.mode === 'none') return '本轮无需读取'
  if (snapshot.mode === 'original' && count) return `已定位 ${count} 条原话`
  return count ? `${operations?.length ? '已用于本轮' : '本轮已固定'} ${count} 条` : '本轮没有匹配的记录'
}

function recordedDate(seconds: number, timeZone?: string) {
  return new Intl.DateTimeFormat('zh-CN', {dateStyle:'medium', timeZone}).format(seconds * 1000)
}

async function toggleMemoryOriginals() {
  if (expandedMemory.value) {
    expandedMemory.value = null
    return
  }
  const id = runId.value
  const revision = generation
  loadingMemory.value = true
  memoryError.value = ''
  try {
    const response = await api.dialogueMemoryOriginals(id)
    if (revision === generation) expandedMemory.value = response.items
  } catch (cause) {
    if (revision === generation) memoryError.value = cause instanceof Error ? cause.message : '暂时无法展开原话。'
  } finally {
    if (revision === generation) loadingMemory.value = false
  }
}

async function load(id: string, revision: number) {
  try {
    const value = await api.dialogueRun(id)
    if (revision !== generation) return
    run.value = value
    if (value.memory_lookup_error) expandedMemory.value = null
    error.value = ''
    clearTimeout(timer)
    if (active.value || value.memory_check_pending) timer = setTimeout(() => void load(id, revision), 1800)
  } catch (cause) {
    if (revision !== generation) return
    showError(cause)
    clearTimeout(timer)
    if (active.value || run.value?.memory_check_pending) timer = setTimeout(() => void load(id, revision), 3500)
  } finally {
    if (revision === generation) loading.value = false
  }
}

watch(runId, (id) => {
  generation++
  clearTimeout(timer)
  run.value = undefined
  expandedMemory.value = null
  loadingMemory.value = false
  memoryError.value = ''
  error.value = ''
  contributionNotice.value = ''
  loading.value = Boolean(id && !isDemo)
  if (loading.value) void load(id, generation)
}, {immediate: true})

onUnmounted(() => {
  generation++
  clearTimeout(timer)
})

function citation(source?: DialogueEvidence) {
  if (!source) return undefined
  return {
    ref_id: source.evidence_id, paper_id: source.paper_id,
    paper_number: (result.value?.paper_ids?.indexOf(source.paper_id) ?? -1) + 1 || source.paper_id,
    paper_title: source.paper_title, page_number: source.page_number, source_url: '',
    document_id: source.document_id, start_char: source.start_char, end_char: source.end_char,
    footnote_id: source.evidence_id, quotes: [source.text], quote_kind: 'source_chunk' as const,
  }
}

async function reply(action: DialogueReply['action'], message?: string, memoryId?: string) {
  if (sending.value || !run.value) return
  const id = run.value.id
  const revision = generation
  sending.value = true
  error.value = ''
  try {
    await api.replyDialogue(id, {action, prompt_id: memoryId ?? waiting.value?.id, message})
    if (revision !== generation) return
    if (!memoryId) input.value = ''
    await load(id, revision)
  } catch (cause) {
    if (revision === generation) showError(cause)
  } finally {
    sending.value = false
  }
}

async function submit() {
  const message = input.value.trim()
  if (isDemo || sending.value || message.length < minimum.value || !editable.value) return
  if (runId.value) {
    await reply('clarify', message)
    return
  }
  sending.value = true
  error.value = ''
  try {
    const selected = workflow.value
    const ids = paperIds.value.split(/[，,\s]+/).filter(Boolean).map(value => Number(value.replace(/^P/i,'')))
    if (selected && (!Number.isInteger(selected.revision) || selected.revision < 1 || !ids.length
      || ids.length > 5 || new Set(ids).size !== ids.length || ids.some(id => !Number.isInteger(id) || id < 1))) {
      throw new Error('请填写 1–5 个不重复的文献库论文编号。')
    }
    // getRandomValues is also available on HTTP origins outside localhost.
    requestId ??= typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
    const response = await api.startDialogue(message, requestId, !selected && session.enabled && useMemory.value,
      !selected && session.enabled && useLabMemory.value,
      selected ? {id:selected.id,revision:selected.revision,preview:selected.preview,paper_ids:ids} : undefined)
    input.value = ''
    requestId = undefined
    await router.replace({query: {...route.query, runId: response.task_id}})
  } catch (cause) {
    showError(cause)
  } finally {
    sending.value = false
  }
}

function newResearch() {
  input.value = ''
  useMemory.value = false
  useLabMemory.value = false
  paperIds.value = ''
  requestId = undefined
  void router.replace({query: {}})
}

async function authorizeEvaluation() {
  const id = run.value?.id
  if (!id || contributing.value) return
  try {
    await ElMessageBox.confirm('同意将本轮研究问题和固定原文用于实验室离线评测与演化。参与灰度的任务也会保留已核验回答用于人工复核。授权后可在设置中撤回。', '授权用于评测', {
      confirmButtonText:'同意授权', cancelButtonText:'取消',
    })
  } catch {
    return
  }
  contributing.value = true
  contributionNotice.value = ''
  try {
    await api.grantEvaluation(id)
    if (runId.value === id) contributionNotice.value = '已授权，可在设置中管理。'
  } catch (cause) {
    if (runId.value === id) showError(cause)
  } finally {
    contributing.value = false
  }
}
</script>

<template>
  <section class="dialogue" aria-label="科研对话">
    <div v-if="!runId && !isDemo" class="dialogue-welcome">
      <h2>{{ workflow?.title || '今天想研究什么？' }}</h2>
      <p v-if="workflow">{{ workflow.preview ? '候选试跑' : '使用 SOP' }} · 第 {{ workflow.revision }} 版 · 使用所选库内论文</p>
      <p v-else>描述你的问题，或指定文献库里的论文。研究完成后可以沿引用查看原文。</p>
    </div>
    <p v-if="isDemo" class="dialogue-note">连接真实后端后即可开始科研对话。<RouterLink to="/settings">前往设置</RouterLink></p>
    <p v-if="loading" role="status" class="dialogue-note">正在读取任务…</p>

    <div v-for="(message, index) in run?.messages" :key="index" class="turn" :class="message.role">
      <p>{{ message.text }}</p>
    </div>

    <p v-if="run && active && !waiting" role="status" class="dialogue-note">{{ run.stage }}…</p>
    <div v-if="waiting?.kind === 'external'" class="dialogue-actions">
      <el-button type="primary" :loading="sending" @click="reply('allow_external')">同意补搜</el-button>
      <el-button :disabled="sending" @click="reply('local_only')">用已有材料交付</el-button>
    </div>
    <p v-if="error || run?.error" role="alert" class="dialogue-note error">{{ error || run?.error?.message }}</p>
    <el-button v-if="error && runId && !run" @click="load(runId, generation)">重新读取</el-button>
    <el-button v-if="run?.can_resume" :loading="sending" @click="reply('resume')">继续已保存的任务</el-button>

    <article v-if="result?.memory_lookup && run" class="dialogue-result">
      <h2>个人记忆</h2>
      <p v-if="run.personal_memory?.time?.kind === 'as_of'">截至 {{ run.personal_memory.time.date }} 的记录</p>
      <p v-else-if="run.personal_memory?.time?.kind === 'previous'">上一版本</p>
      <p role="status">{{ run.memory_lookup_error || run.memory_originals_error || result.message }}</p>
      <div v-for="(note, index) in lookupNotes" :key="index">
        <h3>{{ note.title }}</h3>
        <p v-if="run.personal_memory?.entries[index]?.recorded_at !== undefined" class="muted">
          第 {{ run.personal_memory.entries[index].revision }} 版 ·
          记录于 {{ recordedDate(run.personal_memory.entries[index].recorded_at!, run.personal_memory.time?.timezone) }}
        </p>
        <p class="memory-note-content">{{ note.content || '原话可展开查看。' }}</p>
      </div>
      <el-button v-if="run.memory_summaries?.length" :loading="loadingMemory" @click="toggleMemoryOriginals">
        {{ expandedMemory ? '收起原话' : '展开原话' }}
      </el-button>
      <p v-if="memoryError" role="alert">{{ memoryError }}</p>
    </article>
    <article v-else-if="result && run && ['partial', 'succeeded', 'failed'].includes(run.status)" class="dialogue-result">
      <h2>{{ run.status === 'succeeded' ? '研究结果' : '已核验的阶段结果' }}</h2>
      <p v-for="(claim, index) in result.claims" :key="index">
        {{ claim.statement }}
        <EvidenceCitation v-for="refId in claim.evidence_ids" :key="refId" :ref-id="refId"
                          :citation="citation(result.evidence?.[refId])" />
      </p>
      <template v-if="result.gaps?.length">
        <h3>仍需补充</h3>
        <ul><li v-for="gap in result.gaps" :key="gap">{{ gap }}</li></ul>
      </template>
      <p v-if="result.message">{{ result.message }}</p>
      <div class="dialogue-actions">
        <RouterLink v-if="result.report_id" class="primary-link" :to="{path:'/reviews',query:{reviewId:result.report_id}}">打开综述与导出</RouterLink>
        <RouterLink v-if="result.coverage_id && run.plan_id" :to="{path:'/agent',query:{planId:run.plan_id,runId:run.id}}">打开研究计划和覆盖检查</RouterLink>
        <RouterLink v-if="result.draft_id" :to="{path:'/reviews',query:{draftId:result.draft_id}}">查看待核验的综述草稿</RouterLink>
      </div>
    </article>

    <template v-for="conflict in run?.memory_conflicts" :key="conflict.id">
      <div class="turn assistant">
        <p>{{ conflict.question }}</p>
        <p>本次输入 · {{ conflict.incoming }}</p>
        <p v-for="(previous, index) in conflict.previous" :key="index">长期记忆 · {{ previous }}</p>
        <div v-if="!conflict.decision" class="dialogue-actions">
          <el-button type="primary" :disabled="sending" @click="reply('memory_this_dialogue', undefined, conflict.id)">仅本次生效</el-button>
          <el-button :disabled="sending" @click="reply('memory_update', undefined, conflict.id)">更新长期记忆</el-button>
        </div>
      </div>
      <div v-if="conflict.decision" class="turn user">
        <p>{{ conflict.decision === 'update' ? '更新长期记忆。' : '仅在本次对话生效。' }}</p>
      </div>
    </template>

    <form v-if="editable && !isDemo" class="composer panel" @submit.prevent="submit">
      <label v-if="workflow && !runId" class="sop-papers">文献库论文编号
        <input v-model="paperIds" placeholder="例如 P23，P24" required @input="requestId = undefined" />
      </label>
      <label class="sr-label" for="research-message">{{ waiting ? '补充说明' : '研究需求' }}</label>
      <textarea id="research-message" v-model="input" :maxlength="waiting ? 1000 : 4500" rows="3"
                :placeholder="waiting ? '补充关键信息…' : '例如：比较文献库中关于单目深度估计的论文，说明各方法的适用条件。'"
                @input="requestId = undefined" @keydown.meta.enter.prevent="submit" @keydown.ctrl.enter.prevent="submit" />
      <small v-if="session.enabled" class="muted">可用「请记住：」标出必须保存到个人记忆的信息。</small>
      <div class="composer-actions">
        <div v-if="session.enabled && !runId && !workflow" class="memory-control">
          <label><input id="use-personal-memory" v-model="useMemory" type="checkbox" :disabled="sending" @change="requestId = undefined" /> 使用个人记忆</label>
          <label><input id="use-lab-memory" v-model="useLabMemory" type="checkbox" :disabled="sending" @change="requestId = undefined" /> 使用实验室公共记忆</label>
          <RouterLink to="/memory">管理记忆</RouterLink>
          <RouterLink to="/sops">科研 SOP</RouterLink>
        </div>
        <RouterLink v-if="workflow && !runId" class="sop-back" to="/sops">返回 SOP 库</RouterLink>
        <el-button type="primary" native-type="submit" :loading="sending" :disabled="input.trim().length < minimum">
          {{ waiting ? '发送回复' : '开始研究' }}
        </el-button>
      </div>
    </form>

    <div v-if="run" class="dialogue-footer">
      <details>
        <summary>执行详情</summary>
        <p>模型调用 {{ run.calls_used }} / {{ run.budget.max_calls }} · {{ run.stage }}</p>
        <p v-if="run.sop">{{ run.sop.definition.title }} · 第 {{ run.sop.revision }} 版{{ run.sop.preview ? ' · 候选试跑' : '' }}</p>
        <p v-if="run.sop">任务编号 <code>{{ run.id }}</code></p>
        <p v-if="run.personal_memory">个人记忆 · {{ memoryUsage(run.personal_memory, run.memory_operations) }}
          <span v-if="run.memory_input_tokens_estimate"> · 约 {{ run.memory_input_tokens_estimate }} 输入 Token</span>
        </p>
        <p v-if="run.explicit_memory_write?.ids.length">已保留 {{ run.explicit_memory_write.ids.length }} 条重点记忆 · <RouterLink to="/memory">查看个人记忆</RouterLink></p>
        <p v-if="run.explicit_memory_write?.pending_ids?.length">其中 {{ run.explicit_memory_write.pending_ids.length }} 条正在核对或待确认。</p>
        <p v-if="run.explicit_memory_write?.pending_ids?.length && run.explicit_memory_write.comparison_authorized === false">
          本轮未授权模型比对重点记忆。<RouterLink to="/memory">查看记忆授权</RouterLink>
        </p>
        <p v-if="run.explicit_memory_write?.failed" role="status">重点记忆暂未保存，请留意个人记忆列表。</p>
        <p v-if="run.explicit_memory_write?.withheld" role="status">含凭据信息的重点内容已跳过。</p>
        <p v-if="run.lab_memory">实验室公共记忆 · {{ memoryUsage(run.lab_memory, run.lab_memory_operations) }}</p>
        <div class="dialogue-actions">
          <RouterLink v-if="run.plan_id" :to="{path:'/agent',query:{planId:run.plan_id,runId:run.id}}">查看研究计划</RouterLink>
          <RouterLink to="/tasks">查看任务记录</RouterLink>
          <button v-if="session.enabled && !run.sop && ['succeeded','partial','failed'].includes(run.status)
                  && !result?.memory_lookup && !run.personal_memory?.entries.length && !run.lab_memory?.entries.length"
                  class="text-link" type="button" :disabled="contributing" @click="authorizeEvaluation">授权用于评测</button>
        </div>
        <p v-if="contributionNotice" role="status">{{ contributionNotice }}</p>
      </details>
      <button v-if="!active && !waiting" class="text-link" type="button" @click="newResearch">新建研究</button>
    </div>
  </section>
</template>

<style scoped>
.dialogue { max-width: 760px; margin: 0 auto; display: grid; gap: 18px; }
.dialogue-welcome { padding: clamp(22px, 7vh, 66px) 0 2px; text-align: center; }
.dialogue-welcome h2 { font-size: clamp(23px, 3vw, 32px); margin-bottom: 8px; }
.dialogue-welcome p, .dialogue-note { margin: 0; color: var(--rp-muted); font-size: 14px; }
.error { color: #a22c2c; }
.turn { max-width: min(92%, 620px); padding: 12px 16px; background: var(--rp-panel); border-radius: 12px; width: fit-content; }
.turn.user { justify-self: end; background: #edf3ff; }
.turn p { white-space: pre-wrap; overflow-wrap: anywhere; margin: 0; }
.composer { padding: 14px; }
.composer:focus-within { border-color: var(--rp-primary); }
.composer textarea { display: block; width: 100%; resize: vertical; border: 0; outline: none; background: transparent; color: var(--rp-text); line-height: 1.6; }
.composer-actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: 12px; margin-top: 8px; }
.memory-control { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-right: auto; color: var(--rp-muted); font-size: 13px; }
.memory-control label { display: flex; align-items: center; gap: 5px; cursor: pointer; }
.sop-papers { display: grid; gap: 6px; margin-bottom: 12px; font-size: 13px; }
.sop-papers input { border: 1px solid var(--rp-border); border-radius: 6px; padding: 8px; }
.sop-back { margin-right: auto; font-size: 13px; }
.sr-label { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.dialogue-actions { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
.dialogue-result { padding: 18px 0 4px; border-top: 1px solid var(--rp-border); overflow-wrap: anywhere; }
.dialogue-result h3 { margin-bottom: 6px; }
.dialogue-result li { margin-bottom: 7px; }
.memory-note-content { white-space: pre-wrap; }
.dialogue-footer { display: flex; align-items: start; justify-content: space-between; gap: 12px; font-size: 13px; color: var(--rp-muted); }
.dialogue-footer summary { cursor: pointer; }
.dialogue-footer p { margin: 8px 0; }
</style>
