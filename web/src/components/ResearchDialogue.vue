<script setup lang="ts">
import {computed, onUnmounted, ref, watch} from 'vue'
import {useRoute, useRouter} from 'vue-router'
import {api, mode} from '../api'
import type {DialogueEvidence, DialogueReply, DialogueRun} from '../types/dialogue'
import EvidenceCitation from './EvidenceCitation.vue'

const route = useRoute()
const router = useRouter()
const isDemo = mode() === 'demo'
const input = ref('')
const run = ref<DialogueRun>()
const error = ref('')
const sending = ref(false)
const loading = ref(false)
const runId = computed(() => typeof route.query.runId === 'string' ? route.query.runId : '')
const waiting = computed(() => run.value?.pending)
const result = computed(() => run.value?.result)
const active = computed(() => run.value?.status === 'queued' || run.value?.status === 'running')
const minimum = computed(() => waiting.value?.kind === 'clarify' ? 1 : 2)
const editable = computed(() => !runId.value || waiting.value?.kind === 'clarify')
let timer: ReturnType<typeof setTimeout> | undefined
let generation = 0
let requestId: string | undefined

function showError(cause: unknown) {
  error.value = cause instanceof Error ? cause.message : '无法读取科研任务。'
}

async function load(id: string, revision: number) {
  try {
    const value = await api.dialogueRun(id)
    if (revision !== generation) return
    run.value = value
    error.value = ''
    if (active.value) timer = setTimeout(() => void load(id, revision), 1800)
  } catch (cause) {
    if (revision !== generation) return
    showError(cause)
    if (active.value) timer = setTimeout(() => void load(id, revision), 3500)
  } finally {
    if (revision === generation) loading.value = false
  }
}

watch(runId, (id) => {
  generation++
  clearTimeout(timer)
  run.value = undefined
  error.value = ''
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

async function reply(action: DialogueReply['action'], message?: string) {
  if (sending.value || !run.value) return
  const id = run.value.id
  const revision = generation
  sending.value = true
  error.value = ''
  try {
    await api.replyDialogue(id, {action, prompt_id: waiting.value?.id, message})
    if (revision !== generation) return
    input.value = ''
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
    requestId ??= crypto.randomUUID()
    const response = await api.startDialogue(message, requestId)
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
  requestId = undefined
  void router.replace({query: {}})
}
</script>

<template>
  <section class="dialogue" aria-label="科研对话">
    <div v-if="!runId && !isDemo" class="dialogue-welcome">
      <h2>今天想研究什么？</h2>
      <p>描述你的问题，或指定文献库里的论文。研究完成后可以沿引用查看原文。</p>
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

    <article v-if="result && run && ['partial', 'succeeded', 'failed'].includes(run.status)" class="dialogue-result">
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
        <RouterLink v-if="result.draft_id" :to="{path:'/reviews',query:{draftId:result.draft_id}}">查看待核验的综述草稿</RouterLink>
      </div>
    </article>

    <form v-if="editable && !isDemo" class="composer panel" @submit.prevent="submit">
      <label class="sr-label" for="research-message">{{ waiting ? '补充说明' : '研究需求' }}</label>
      <textarea id="research-message" v-model="input" :maxlength="waiting ? 1000 : 4500" rows="3"
                :placeholder="waiting ? '补充关键信息…' : '例如：比较文献库中关于单目深度估计的论文，说明各方法的适用条件。'"
                @input="requestId = undefined" @keydown.meta.enter.prevent="submit" @keydown.ctrl.enter.prevent="submit" />
      <div class="composer-actions">
        <el-button type="primary" native-type="submit" :loading="sending" :disabled="input.trim().length < minimum">
          {{ waiting ? '发送回复' : '开始研究' }}
        </el-button>
      </div>
    </form>

    <div v-if="run" class="dialogue-footer">
      <details>
        <summary>执行详情</summary>
        <p>模型调用 {{ run.calls_used }} / {{ run.budget.max_calls }} · {{ run.stage }}</p>
        <div class="dialogue-actions">
          <RouterLink v-if="run.plan_id" :to="{path:'/agent',query:{planId:run.plan_id,runId:run.id}}">查看研究计划</RouterLink>
          <RouterLink to="/tasks">查看任务记录</RouterLink>
        </div>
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
.composer-actions { display: flex; justify-content: flex-end; margin-top: 8px; }
.sr-label { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.dialogue-actions { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
.dialogue-result { padding: 18px 0 4px; border-top: 1px solid var(--rp-border); overflow-wrap: anywhere; }
.dialogue-result h3 { margin-bottom: 6px; }
.dialogue-result li { margin-bottom: 7px; }
.dialogue-footer { display: flex; align-items: start; justify-content: space-between; gap: 12px; font-size: 13px; color: var(--rp-muted); }
.dialogue-footer summary { cursor: pointer; }
.dialogue-footer p { margin: 8px 0; }
</style>
