<script setup lang="ts">
import {computed,onMounted,onUnmounted,onErrorCaptured,ref,watch} from 'vue'
import AppLayout from './layouts/AppLayout.vue'
import EvidenceDrawer from './components/EvidenceDrawer.vue'
import LabLogin from './components/LabLogin.vue'
import {loadSession, session} from './api/session'
import {useEvidenceStore} from './stores/evidence'
import {useTaskStore} from './stores/tasks'

const tasks=useTaskStore(),evidence=useEvidenceStore(),crash=ref('')
const workspace = computed(() => session.ready && (!session.enabled || session.user !== null))
watch(() => [workspace.value, session.user?.id] as const, ([visible]) => {
  tasks.reset()
  evidence.reset()
  crash.value = ''
  if (visible) tasks.resume()
})
onMounted(loadSession)
onUnmounted(()=>tasks.stop())
onErrorCaptured(e=>{crash.value=e.message;return false})
</script>

<template>
  <div v-if="!session.ready" class="panel state-panel" role="status">正在连接工作台…</div>
  <LabLogin v-else-if="!workspace" />
  <AppLayout v-else :key="session.user?.id">
    <div v-if="crash" class="panel state-panel" role="alert">
      <h2>页面暂时无法显示</h2><p>{{crash}}</p><el-button @click="crash=''">重新显示</el-button>
    </div>
    <RouterView v-else />
    <EvidenceDrawer />
  </AppLayout>
</template>
