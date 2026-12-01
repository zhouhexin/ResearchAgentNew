<script setup lang="ts">
import {ref} from 'vue'
import {ElMessage,ElMessageBox} from 'element-plus'
import {api} from '../api'
import {session} from '../api/session'
import type {ReviewResult,ReviewSharing} from '../types/research'
import ReviewReportBody from './ReviewReportBody.vue'

const props=defineProps<{review:ReviewResult}>()
const visible=ref(false)
const pending=ref(false)
const state=ref<ReviewSharing>()
const error=ref('')

async function load(){
  state.value=await api.reviewSharing(props.review.id)
}

async function perform(action:()=>Promise<void>){
  if(pending.value)return
  pending.value=true
  error.value=''
  try{
    await action()
  }catch(cause){
    error.value=cause instanceof Error?cause.message:'共享操作未完成，请重试。'
  }finally{
    pending.value=false
  }
}

function open(){
  state.value=undefined
  visible.value=true
  void perform(load)
}

function publish(){
  const digest=state.value?.preview_sha256
  if(!digest)return
  void perform(async()=>{
    state.value=await api.shareReview(props.review.id,digest)
  })
}

async function revoke(){
  const identifier=state.value?.active_share_id
  if(!identifier)return
  try{
    await ElMessageBox.confirm('撤回后，成员无法再通过共享链接读取综述、查看引用或下载报告。', '撤回共享',
      {confirmButtonText:'撤回',cancelButtonText:'取消'})
  }catch{return}
  await perform(async()=>{
    state.value=await api.revokeReview(props.review.id,identifier)
    visible.value=false
    ElMessage.success('已撤回综述共享。')
  })
}
</script>

<template>
  <template v-if="session.enabled && review.can_manage_share">
    <el-button type="primary" plain @click="open">共享此版本</el-button>
    <el-dialog v-model="visible" title="共享综述版本" width="min(760px, 94vw)">
      <p v-if="error" role="alert" class="error-text">
        {{error}} <button type="button" class="text-link" :disabled="pending" @click="perform(load)">重新读取</button>
      </p>
      <p v-if="pending && !state" class="muted" role="status">正在核对综述与原文…</p>
      <template v-else-if="state?.active_share_id">
        <p>实验室成员可打开此固定版本并导出。</p>
        <RouterLink :to="{path:'/reviews',query:{reviewId:state.active_share_id}}">打开共享链接</RouterLink>
        <p class="muted"><code>{{state.active_share_id}}</code></p>
      </template>
      <template v-else-if="state?.preview">
        <p>成员可查看下方综述、所引原文和论文信息，并导出综述正文与比较结论。</p>
        <div class="review-share-preview">
          <h2>{{state.preview.draft.title}}</h2>
          <p class="muted">{{state.preview.topic}}</p>
          <ReviewReportBody :draft="state.preview.draft" :review="{...state.preview,id:review.id}"/>
        </div>
      </template>
      <template #footer>
        <el-button @click="visible=false">关闭</el-button>
        <el-button v-if="state?.active_share_id" type="danger" plain :loading="pending" @click="revoke">撤回共享</el-button>
        <el-button v-else-if="state?.preview && !error" type="primary" :loading="pending" @click="publish">共享给实验室</el-button>
      </template>
    </el-dialog>
  </template>
</template>

<style scoped>
.review-share-preview { max-height:55vh;overflow:auto;padding:8px 12px 0 0 }
</style>
