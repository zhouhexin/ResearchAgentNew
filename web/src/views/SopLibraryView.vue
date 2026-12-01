<script setup lang="ts">
import {onMounted, ref} from 'vue'
import {ElMessageBox} from 'element-plus'
import {api} from '../api'
import {session} from '../api/session'
import type {SopDefinition, SopDraft, SopPair, SopTemplate, SopVersion} from '../types/sop'

const templates = ref<SopTemplate[]>([])
const versions = ref<SopVersion[]>([])
const editing = ref<SopVersion>()
const draft = ref<SopDraft>()
const experienceIds = ref('')
const reviewing = ref<SopVersion>()
const pairs = ref<SopPair[]>([])
const busy = ref(false)
const error = ref('')
const notice = ref('')
const stepLabels: Record<string,string> = {
  plan:'规划', read:'阅读', answer:'作答', compare:'比较', verify:'独立核验', coverage:'覆盖检查', synthesize:'生成与审查综述',
}

async function load() {
  const value = await api.researchSops()
  templates.value = value.templates
  versions.value = value.items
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
  if (session.enabled) void perform(load)
})

function yaml(definition: SopDefinition) {
  return Object.entries(definition).map(([key, value]) => `${key}: ${JSON.stringify(value)}`).join('\n')
}

function edit(value: SopTemplate, version?: SopVersion) {
  editing.value = version
  experienceIds.value = version?.experience.map(item => item.id).join('，') || ''
  draft.value = {yaml:yaml(value.definition), scope:version?.scope || 'personal', share:false,
    experiences:[], based_on_decision:version?.evolution?.decision_id || null}
}

function save() {
  if (!draft.value) return
  const data = {...draft.value, experiences:experienceIds.value.split(/[，,\s]+/).filter(Boolean),
    based_on_decision:draft.value.based_on_decision?.trim() || null}
  const original = editing.value
  void perform(async () => {
    if (original) await api.reviseSop(original,data)
    else await api.createSop(data)
    draft.value = undefined
    await load()
    notice.value = '已保存候选版本。'
  })
}

function useLink(item: SopTemplate, preview = false) {
  return {path:'/agent',query:{sop:item.id,revision:String(item.revision),sopTitle:item.definition.title,
    ...(preview ? {preview:'1'} : {})}}
}

function openReview(item: SopVersion) {
  reviewing.value = item
  pairs.value = Array.from({length:2}, () => (
    {baseline_task:'',candidate_task:'',baseline_quality:1,candidate_quality:2,reason:''}
  ))
}

function activate(item: SopVersion, review: SopPair[] = []) {
  void perform(async () => {
    await api.activateSop(item,review)
    reviewing.value = undefined
    await load()
    notice.value = `已启用第 ${item.revision} 版。`
  })
}

function disable(item: SopVersion) {
  void perform(async () => {
    await api.disableSop(item)
    await load()
    notice.value = '已停止接受此 SOP 的新任务。'
  })
}

async function revoke(item: SopVersion) {
  try {
    await ElMessageBox.confirm('撤回会停止此版本的使用，依赖该版本的未完成任务将在下次检查时停止。', '撤回 SOP 版本', {
      confirmButtonText:'撤回', cancelButtonText:'取消',
    })
  } catch {
    return
  }
  void perform(async () => {
    await api.revokeSop(item)
    await load()
    notice.value = '版本已撤回。'
  })
}
</script>

<template>
  <div class="page-heading">
    <div><h1>科研 SOP</h1><p>为常见研究任务选用固定流程，保留论文版本、技能、调用预算和核验记录。</p></div>
    <RouterLink to="/agent">返回科研对话</RouterLink>
  </div>
  <p v-if="!session.enabled">请登录实验室工作台后使用。</p>
  <div v-else class="sop-library">
    <p v-if="error" class="error-text" role="alert">{{ error }} <button class="text-link" @click="perform(load)">刷新</button></p>
    <p v-if="notice" class="muted" role="status">{{ notice }}</p>
    <div class="sop-templates">
      <section v-for="item in templates" :key="item.id" class="panel sop-section">
        <h2>{{ item.definition.title }}</h2>
        <p class="muted">{{ item.definition.steps.map(step => stepLabels[step]).join(' → ') }}</p>
        <div class="button-row">
          <RouterLink :to="useLink(item)">使用模板</RouterLink>
          <button type="button" class="text-link" @click="edit(item)">创建候选</button>
        </div>
      </section>
    </div>
    <form v-if="draft" class="panel sop-section sop-form" @submit.prevent="save">
      <h2>{{ editing ? '保存新版本' : '创建 SOP 候选' }}</h2>
      <label>可见范围
        <select v-model="draft.scope" :disabled="!!editing">
          <option value="personal">个人</option><option value="lab">实验室</option>
        </select>
      </label>
      <label>流程 YAML<textarea v-model="draft.yaml" rows="9" required maxlength="10000" spellcheck="false" />
        <small class="muted">可调整标题、预算和补读次数。技能编号可用 evidence_grounding、experimental_conditions、numerical_comparison、conflicting_evidence。</small>
      </label>
      <label>公共经验编号（可选）<input v-model="experienceIds" placeholder="多个编号用逗号隔开" /></label>
      <label v-if="session.user?.role === 'admin'">Evolution 决策编号（可选）<input v-model="draft.based_on_decision" /></label>
      <label v-if="draft.scope === 'lab'" class="inline-label">
        <input type="checkbox" v-model="draft.share" required /> 同意通过独立审核后向实验室成员共享
      </label>
      <div class="button-row">
        <el-button type="primary" native-type="submit" :loading="busy">保存候选</el-button>
        <el-button :disabled="busy" @click="draft = undefined">取消</el-button>
      </div>
    </form>
    <section v-for="item in versions" :key="`${item.id}:${item.revision}`" class="panel sop-section">
      <h2>{{ item.definition.title }}</h2>
      <p class="muted">{{ item.scope === 'lab' ? '实验室' : '个人' }} · 第 {{ item.revision }} 版 ·
        {{ item.state === 'revoked' ? '已撤回' : item.state === 'candidate' ? '候选' :
           item.active_revision === item.revision ? '当前启用' : '历史版本' }}
      </p>
      <p class="muted">最多 {{ item.definition.max_calls }} 次模型调用 · {{ item.definition.max_seconds }} 秒 · 补读 {{ item.definition.rereads }} 次</p>
      <p v-if="item.definition.skills.length" class="muted">{{ item.definition.skills.join(' · ') }}</p>
      <div class="button-row">
        <RouterLink v-if="item.active_revision === item.revision" :to="useLink(item)">使用此版本</RouterLink>
        <RouterLink v-if="item.manage && item.state === 'candidate'" :to="useLink(item,true)">试跑</RouterLink>
        <el-button v-if="item.owner && item.latest_revision === item.revision" :disabled="busy" @click="edit(item,item)">另存版本</el-button>
        <el-button v-if="item.scope === 'lab' && session.user?.role === 'admin' && !item.owner && item.state === 'candidate'"
                   :disabled="busy" @click="openReview(item)">独立审核</el-button>
        <el-button v-if="item.manage && item.active_revision !== item.revision && (
                     item.scope === 'personal' && item.state !== 'revoked' ||
                     item.scope === 'lab' && session.user?.role === 'admin' && item.state === 'approved')"
                   :disabled="busy" @click="activate(item)">{{ item.state === 'approved' ? '启用此历史版本' : '启用' }}</el-button>
        <el-button v-if="item.manage && item.active_revision === item.revision" :disabled="busy" @click="disable(item)">停用</el-button>
        <el-button v-if="item.manage && item.state !== 'revoked'" :disabled="busy" type="danger" plain @click="revoke(item)">撤回</el-button>
      </div>
      <form v-if="reviewing?.id === item.id && reviewing?.revision === item.revision" class="sop-form sop-review"
            @submit.prevent="activate(item,pairs)">
        <p>每组使用同一个问题、论文和预算，分别试跑默认模板与候选。评分从 0 到 3，综合回答程度和证据质量。</p>
        <fieldset v-for="(pair, index) in pairs" :key="index">
          <legend>对照 {{ index + 1 }}</legend>
          <div class="pair-grid">
            <label>默认模板任务编号<input v-model.trim="pair.baseline_task" required /></label>
            <label>候选试跑任务编号<input v-model.trim="pair.candidate_task" required /></label>
            <label>默认模板评分<input type="number" v-model.number="pair.baseline_quality" min="0" max="3" required /></label>
            <label>候选评分<input type="number" v-model.number="pair.candidate_quality" min="0" max="3" required /></label>
          </div>
          <label>评分依据<textarea v-model.trim="pair.reason" rows="2" minlength="8" maxlength="500" required /></label>
        </fieldset>
        <div class="button-row">
          <el-button native-type="submit" type="primary" :loading="busy">审核并启用</el-button>
          <el-button :disabled="busy" @click="reviewing = undefined">取消</el-button>
        </div>
      </form>
    </section>
  </div>
</template>

<style scoped>
.sop-library { max-width:900px; display:grid; gap:16px; }
.sop-templates, .pair-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; }
.sop-section { padding:clamp(16px,3vw,24px); }
.sop-section h2 { margin-bottom:5px; }
.sop-form, .sop-form label { display:grid; gap:8px; }
.sop-form { gap:14px; }
.sop-form .inline-label { display:flex; align-items:center; }
.sop-form input:not([type=checkbox]), .sop-form textarea, .sop-form select { width:100%; border:1px solid var(--rp-border); border-radius:6px; padding:8px; color:inherit; background:var(--rp-panel); }
textarea { resize:vertical; }
.sop-review { margin-top:16px; }
fieldset { border:1px solid var(--rp-border); border-radius:6px; margin:0; }
@media (max-width:580px) { .sop-templates,.pair-grid { grid-template-columns:1fr; } }
</style>
