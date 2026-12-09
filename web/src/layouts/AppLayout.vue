<script setup lang="ts">
import {ref} from 'vue'
import {useRoute,useRouter} from 'vue-router'
import Icon from '../components/Icon.vue'
import {mode} from '../api'
import {logout, session} from '../api/session'
import {useTaskStore} from '../stores/tasks'
const route=useRoute(),router=useRouter(),tasks=useTaskStore(),menu=ref(false),logoutError=ref(''),leaving=ref(false)
const nav=[['/','Odometer','工作台'],['/search','Search','文献检索'],['/library','Collection','我的文献库'],['/agent','ChatDotRound','科研 Agent'],['/analysis','Reading','论文分析'],['/reviews','Files','文献综述']]
async function signOut() {
  if (leaving.value) return
  leaving.value=true
  logoutError.value=''
  try {await logout();await router.replace('/')} catch (error) {logoutError.value=error instanceof Error?error.message:'暂时无法退出。'}
  finally {leaving.value=false}
}
</script>
<template><div class="app-shell"><aside class="sidebar" :class="{'mobile-open':menu}"><RouterLink class="brand" to="/" @click="menu=false"><span class="brand-symbol"><Icon name="Position"/></span><span>Research<span class="brand-light">Pilot</span><small>科研，从证据出发</small></span></RouterLink><div class="nav-caption">研究空间 <span>{{session.enabled?'LAB':'PERSONAL'}}</span></div><nav aria-label="主导航"><RouterLink v-for="[path,icon,label] in nav" :key="path" :to="path!" :class="{active:route.path===path||(path==='/library'&&route.path.startsWith('/papers/'))}" @click="menu=false"><Icon :name="icon!"/><span>{{path==='/library'&&session.enabled?'实验室文献库':label}}</span><span v-if="path==='/agent'" class="nav-beta">AI</span></RouterLink></nav><div class="sidebar-bottom"><div class="research-note"><Icon name="Connection"/><strong>让每个结论，都有出处。</strong><p>连接文献、原文与研究发现。</p></div><RouterLink v-if="!session.enabled" to="/evaluation" @click="menu=false"><Icon name="Reading"/><span>研究评测</span></RouterLink><RouterLink to="/tasks" @click="menu=false"><Icon name="Clock"/><span>任务中心</span><span v-if="tasks.active.length" class="task-dot">{{tasks.active.length}}</span></RouterLink><RouterLink to="/settings" @click="menu=false"><Icon name="Setting"/><span>设置</span></RouterLink><div v-if="!session.enabled" class="user-row"><span class="avatar">研</span><div><strong>我的研究工作区</strong><small>个人版 · 本地工作台</small></div><Icon name="ArrowRight"/></div></div></aside><button v-if="menu" class="nav-overlay" aria-label="关闭导航" @click="menu=false"/><div class="workspace"><header class="topbar"><div class="breadcrumb"><button class="mobile-menu" aria-label="打开导航" @click="menu=!menu"><Icon name="Menu"/></button><span>研究空间</span><span class="slash">/</span><strong>{{route.meta.title}}</strong></div><div class="topbar-right" :class="{'topbar-right-lab':session.enabled}">
  <span class="workspace-pill"><span class="dot"/>{{mode()==='demo'?'本地演示':'API 模式'}}</span>
  <RouterLink class="task-shortcut" to="/tasks"><Icon name="Clock"/><span>{{tasks.active.length?`${tasks.active.length} 个任务进行中`:'任务中心'}}</span></RouterLink>
  <div v-if="session.enabled && session.user" class="lab-account">
    <span class="lab-account-name" :title="session.user.username">{{session.user.username}}</span>
    <el-button text :loading="leaving" @click="signOut">退出登录</el-button>
  </div>
  <span v-else class="avatar small">研</span>
</div></header>
<p v-if="logoutError" role="alert" class="error-text logout-error">{{logoutError}}</p><div v-if="mode()==='demo'" class="demo-bar"><Icon name="InfoFilled"/><span>演示模式：使用项目导出快照与浏览器本地数据，不连接数据库或模型。</span><RouterLink to="/settings">连接后端 <span>→</span></RouterLink></div><main class="main-content"><slot/></main><footer class="app-footer"><span>ResearchPilot <span class="muted">/</span> Evidence-driven research</span><span>原文可追溯，结论需审慎。</span></footer></div></div></template>

<style scoped>
.lab-account { display:flex; align-items:center; gap:8px; min-width:0; }
.lab-account-name { max-width:min(14vw, 11rem); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:13px; }
.lab-account .el-button { flex-shrink:0; }
.logout-error { margin:8px 18px; }

@media (max-width:767px) {
  .topbar-right-lab .workspace-pill { display:none; }
  .lab-account-name { max-width:clamp(2.5rem, 16vw, 6rem); }
}
</style>
