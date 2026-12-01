<script setup lang="ts">
import {ref} from 'vue'
import {loadSession, login, session} from '../api/session'

const username = ref('')
const password = ref('')
const busy = ref(false)
const error = ref('')

async function submit() {
  busy.value = true
  error.value = ''
  try {
    await login(username.value, password.value)
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '暂时无法登录。'
  } finally {
    password.value = ''
    busy.value = false
  }
}
</script>

<template>
  <main class="lab-login">
    <form class="panel login-panel" @submit.prevent="submit">
      <h1>ResearchPilot</h1>
      <h2>登录实验室工作台</h2>
      <label for="lab-username">账号</label>
      <input id="lab-username" v-model="username" autocomplete="username" required maxlength="80" />
      <label for="lab-password">密码</label>
      <input id="lab-password" v-model="password" type="password" autocomplete="current-password" required maxlength="256" />
      <p v-if="error || session.error" class="error-text" role="alert">{{ error || session.error }}</p>
      <el-button type="primary" native-type="submit" :loading="busy">登录</el-button>
      <el-button v-if="session.error" text @click="loadSession">重新连接</el-button>
    </form>
  </main>
</template>

<style scoped>
.lab-login {min-height:100dvh;display:grid;place-items:center;padding:20px}
.login-panel {width:min(100%,380px);padding:28px;display:grid;gap:12px}
.login-panel h1,.login-panel h2 {margin:0}
.login-panel h2 {margin-bottom:8px}
.login-panel input {width:100%;padding:8px 10px;border:1px solid #ccd3df;border-radius:6px;background:transparent;color:inherit}
.login-panel button {margin-left:0}
</style>
