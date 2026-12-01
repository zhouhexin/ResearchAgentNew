<script setup lang="ts">
import {computed, onMounted, ref} from 'vue'
import {ElMessageBox} from 'element-plus'
import {api} from '../api'
import {session} from '../api/session'
import type {Contribution, ReleaseDecision, ReleaseState} from '../types/lab-evaluation'

const isAdmin = computed(() => session.user?.role === 'admin')
const contributions = ref<Contribution[]>([])
const release = ref<ReleaseState>()
const decisionId = ref('')
const checkedDecision = ref<ReleaseDecision>()
const checkedId = ref('')
const percent = ref(10)
const reason = ref('')
const monitoringId = ref('')
const error = ref('')
const notice = ref('')
const busy = ref(false)

async function refresh() {
  contributions.value = (await api.evaluationContributions()).items
  if (isAdmin.value) release.value = await api.answerRelease()
}

async function perform(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    await action()
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '操作未完成，请刷新后重试。'
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  if (session.enabled) void perform(refresh)
})

async function withdraw(item: Contribution) {
  try {
    await ElMessageBox.confirm('撤回将阻止后续回放，并暂停使用该贡献的发布版本。已生成的审计记录会保留。', '撤回评测授权', {
      confirmButtonText:'撤回', cancelButtonText:'取消',
    })
  } catch {
    return
  }
  await perform(async () => {
    await api.withdrawEvaluation(item.id)
    await refresh()
    notice.value = '已撤回评测授权。'
  })
}

function checkDecision() {
  const id = decisionId.value.trim()
  if (!id) return
  void perform(async () => {
    checkedDecision.value = await api.answerDecision(id)
    checkedId.value = id
  })
}

function publish() {
  const current = release.value
  const id = decisionId.value.trim()
  if (!current || !checkedDecision.value?.eligible || checkedId.value !== id) return
  void perform(async () => {
    await api.publishAnswer(id, current.revision, percent.value, reason.value.trim(), monitoringId.value.trim() || undefined)
    await refresh()
    reason.value = ''
    notice.value = '发布配置已更新，作用于新任务。'
  })
}

async function rollback() {
  if (!release.value) return
  const expected = release.value.revision
  try {
    await ElMessageBox.confirm('回滚将更新新任务使用的回答策略。', '回滚回答策略', {
      confirmButtonText:'回滚', cancelButtonText:'取消',
    })
  } catch {
    return
  }
  await perform(async () => {
    await api.rollbackAnswer(expected)
    await refresh()
    notice.value = '已回滚。'
  })
}
</script>

<template>
  <div class="page-heading">
    <div><h1>评测授权与发布</h1><p>在已结束的科研对话中授权，由运营人员整理供实验室离线评测使用。</p></div>
    <RouterLink to="/agent">返回科研对话</RouterLink>
  </div>
  <p v-if="!session.enabled">请登录实验室工作台。</p>
  <div v-else class="lab-evaluation">
    <p v-if="error" class="error-text" role="alert">
      {{ error }} <button type="button" class="text-link" :disabled="busy" @click="perform(refresh)">刷新</button>
    </p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <section class="panel evaluation-panel">
      <h2>我的授权</h2>
      <p v-if="!contributions.length && !busy" class="muted">暂无授权记录。</p>
      <div v-for="item in contributions" :key="item.id" class="contribution-row">
        <RouterLink :to="{path:'/agent',query:{runId:item.task_id}}">科研对话 {{ item.task_id.slice(0,8) }}</RouterLink>
        <span class="muted">{{ new Date(item.created_at * 1000).toLocaleString() }}</span>
        <span v-if="item.revoked_at" class="muted">已撤回</span>
        <el-button v-else text type="danger" :disabled="busy" @click="withdraw(item)">撤回</el-button>
      </div>
    </section>
    <section v-if="isAdmin && release" class="panel evaluation-panel">
      <h2>对话回答策略发布</h2>
      <p class="muted">渠道版本 {{ release.revision }} · {{ release.canary ? `灰度 ${release.canary.percent}%` : release.active ? '已发布候选' : '默认策略' }}</p>
      <ul v-if="release.observations">
        <li v-for="(metrics, variant) in release.observations" :key="variant">
          {{ variant === 'candidate' ? '候选' : '当前基线' }} · 完成 {{ metrics.succeeded }}/{{ metrics.tasks }} ·
          硬错误 {{ metrics.hard_errors }} · 调用 {{ metrics.calls }} 次 ·
          {{ metrics.timed_tasks ? `平均 ${(metrics.seconds / metrics.timed_tasks).toFixed(1)} 秒` : '耗时待记录' }}
        </li>
      </ul>
      <form @submit.prevent="publish">
        <label>晋级决策编号<input v-model="decisionId" required placeholder="experiment_…" /></label>
        <div><el-button :disabled="busy || !decisionId.trim()" @click="checkDecision">核对冻结决策</el-button></div>
        <div v-if="checkedDecision && checkedId === decisionId.trim()" class="decision-summary">
          <p>{{ checkedDecision.eligible ? '已通过冻结晋级规则' : '保留当前版本' }}</p>
          <code>{{ checkedDecision.candidate_binding_id }}</code>
          <ul>
            <li v-for="(metrics, split) in checkedDecision.metrics" :key="split">
              {{ split === 'holdout' ? '留出' : '回归' }}人工达标率 ·
              基线 {{ (metrics.overall.baseline.quality * 100).toFixed(1) }}% ·
              锚点 {{ (metrics.overall.anchor.quality * 100).toFixed(1) }}% ·
              候选 {{ (metrics.overall.candidate.quality * 100).toFixed(1) }}%
            </li>
          </ul>
          <ul v-if="checkedDecision.reasons.length"><li v-for="item in checkedDecision.reasons" :key="item">{{ item }}</li></ul>
        </div>
        <label>灰度比例<input v-model.number="percent" type="number" min="1" max="100" step="1" required />
          <small class="muted">首次最多 25%。扩大灰度还需线上指标和人工质量复核。</small>
        </label>
        <label v-if="percent > 25">线上人工复核编号<input v-model="monitoringId" required placeholder="experiment_…" /></label>
        <label>审批理由<textarea v-model="reason" rows="2" minlength="10" maxlength="500" required /></label>
        <div class="button-row">
          <el-button type="primary" native-type="submit"
                     :disabled="busy || !checkedDecision?.eligible || checkedId !== decisionId.trim()">确认发布</el-button>
          <el-button v-if="release.canary || release.active" type="danger" plain :disabled="busy" @click="rollback">回滚</el-button>
        </div>
      </form>
    </section>
  </div>
</template>

<style scoped>
.lab-evaluation { max-width: 780px; display: grid; gap: 16px; }
.evaluation-panel { padding: clamp(16px, 3vw, 24px); }
.contribution-row { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; padding: 10px 0; border-top: 1px solid var(--rp-border); }
.evaluation-panel form, .evaluation-panel label { display: grid; gap: 8px; }
.evaluation-panel form { gap: 16px; }
.evaluation-panel input, .evaluation-panel textarea { padding: 8px; border: 1px solid var(--rp-border); border-radius: 6px; color: inherit; background: var(--rp-panel); }
.evaluation-panel input[type=number] { max-width: 140px; }
.decision-summary { padding: 12px; background: var(--rp-bg); border-radius: 6px; }
.decision-summary p { margin-bottom: 4px; }
</style>
