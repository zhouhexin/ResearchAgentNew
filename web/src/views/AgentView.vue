<script setup lang="ts">
import {computed} from 'vue'
import {useRoute, useRouter} from 'vue-router'
import ResearchDialogue from '../components/ResearchDialogue.vue'
import ResearchPlanWorkspace from '../components/ResearchPlanWorkspace.vue'

const route = useRoute()
const router = useRouter()
const details = computed(() => route.query.mode === 'details' ||
  Boolean(route.query.planId || route.query.planningTask || route.query.searchRun))
const back = computed(() => typeof route.query.runId === 'string' ? {runId: route.query.runId} : {})
function opened(id: string) {
  if (route.query.planId !== id) void router.replace({query: {...back.value, planId: id}})
}
</script>

<template>
  <div class="page-heading">
    <h1>{{ details ? '研究计划与执行' : '科研 Agent' }}</h1>
    <RouterLink :to="{path:'/agent',query:details ? back : {...back,mode:'details'}}">
      {{ details ? '返回科研对话' : '打开手动工作台' }}
    </RouterLink>
  </div>
  <ResearchPlanWorkspace v-if="details"
    :initial-plan-id="typeof route.query.planId==='string'?route.query.planId:undefined"
    :initial-task-id="typeof route.query.planningTask==='string'?route.query.planningTask:undefined"
    :initial-search-run-id="typeof route.query.searchRun==='string'?route.query.searchRun:undefined"
    @opened="opened"/>
  <ResearchDialogue v-else />
</template>
