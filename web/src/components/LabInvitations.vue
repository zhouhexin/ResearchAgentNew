<script setup lang="ts">
import {ref} from 'vue'
import {createInvitation} from '../api/session'

const invitation = ref<Awaited<ReturnType<typeof createInvitation>>>()
const busy = ref(false)
const error = ref('')
const dateFormat = new Intl.DateTimeFormat('zh-CN', {dateStyle:'medium', timeStyle:'short'})

async function generate() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    invitation.value = await createInvitation()
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '暂时无法生成邀请码。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="panel settings-panel" aria-labelledby="lab-invitations-heading">
    <h2 id="lab-invitations-heading">实验室成员邀请</h2>
    <div class="settings-row">
      <p>邀请码在 24 小时内有效，可开通一个普通成员账号。</p>
      <el-button type="primary" :loading="busy" @click="generate">生成邀请码</el-button>
    </div>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <div v-if="invitation" class="invitation-result">
      <label for="lab-new-invitation">邀请码</label>
      <el-input id="lab-new-invitation" :model-value="invitation.invitation_code" readonly />
      <p class="note" role="status">请复制并发给新成员。到期时间 {{ dateFormat.format(invitation.expires_at * 1000) }}</p>
    </div>
  </section>
</template>

<style scoped>
.invitation-result {display:grid;gap:8px;margin-top:12px}
.invitation-result .note {margin:0}
</style>
