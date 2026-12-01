<script setup lang="ts">
import {ref} from 'vue'
import {ElMessage, ElMessageBox} from 'element-plus'
import {api} from '../api'
import {session} from '../api/session'
import {categories, type AnalysisResult, type AnalysisSharing} from '../types/research'
import {ApiFailure} from '../api/http'

const props = defineProps<{analysis: AnalysisResult}>()
const visible = ref(false)
const loading = ref(false)
const state = ref<AnalysisSharing>()
const error = ref('')

async function open() {
  error.value = ''
  loading.value = true
  try {
    state.value = await api.analysisSharing(props.analysis.id)
    visible.value = true
  } catch (reason) {
    error.value = (reason as Error).message
  } finally {
    loading.value = false
  }
}

async function publish() {
  if (!state.value?.preview_sha256) return
  loading.value = true
  try {
    state.value = await api.shareAnalysis(props.analysis.id, state.value.preview_sha256)
  } catch (reason) {
    ElMessage.error((reason as Error).message)
    if (reason instanceof ApiFailure && reason.status === 409) await open()
  } finally {
    loading.value = false
  }
}

async function revoke() {
  if (!state.value?.active_share_id) return
  try {
    await ElMessageBox.confirm('撤回后，成员的旧链接和依赖这份分析的综述将无法打开。', '撤回共享',
      {confirmButtonText:'撤回', cancelButtonText:'取消'})
  } catch {
    return
  }
  loading.value = true
  try {
    await api.revokeAnalysis(props.analysis.id, state.value.active_share_id)
    visible.value = false
    ElMessage.success('已撤回实验室共享')
  } catch (reason) {
    ElMessage.error((reason as Error).message)
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <span v-if="analysis.lab_share" class="note">实验室共享 · {{analysis.lab_share.author}} · {{analysis.id}}</span>
  <div v-else-if="session.enabled && !analysis.legacy_archive && analysis.can_manage_share !== false">
    <el-button type="primary" plain :loading="loading" @click="open">共享此版本</el-button>
    <p v-if="error" class="inline-error" role="alert">{{error}}</p>
    <el-dialog v-model="visible" title="共享分析版本" width="min(720px, 94vw)">
      <template v-if="state?.active_share_id">
        <p>实验室成员可以打开并复用此版本。</p>
        <RouterLink :to="{path:'/analysis',query:{analysisId:state.active_share_id}}">{{state.active_share_id}}</RouterLink>
      </template>
      <template v-else-if="state?.preview">
        <p>共享后，实验室成员可以看到下面的分析正文、引用和对应的论文信息。</p>
        <div class="share-preview">
          <strong>{{state.preview.paper.title}}</strong>
          <section v-for="(label,key) in categories" :key="key">
            <h3 v-if="state.preview.analysis[key].length">{{label}}</h3>
            <article v-for="(finding,index) in state.preview.analysis[key]" :key="index">
              <p>{{finding.statement}}</p>
              <blockquote v-for="(ref,refIndex) in finding.evidence" :key="refIndex">
                [{{ref.evidence_id}}] {{ref.quote}}
              </blockquote>
            </article>
          </section>
          <details><summary>展开完整共享快照</summary><pre>{{JSON.stringify(state.preview,null,2)}}</pre></details>
        </div>
      </template>
      <template #footer>
        <el-button @click="visible=false">关闭</el-button>
        <el-button v-if="state?.active_share_id" type="danger" plain :loading="loading" @click="revoke">撤回共享</el-button>
        <el-button v-else-if="state?.preview" type="primary" :loading="loading" @click="publish">共享给实验室</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.share-preview {max-height:55vh;overflow:auto}
.share-preview pre {white-space:pre-wrap;overflow-wrap:anywhere}
</style>
