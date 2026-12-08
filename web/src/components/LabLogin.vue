<script setup lang="ts">
import {ref} from 'vue'
import {loadSession, login, register, session} from '../api/session'

const username = ref('')
const password = ref('')
const confirmation = ref('')
const invitation = ref('')
const registering = ref(false)
const busy = ref(false)
const error = ref('')
const notice = ref('')

function switchForm() {
  registering.value = !registering.value
  password.value = ''
  confirmation.value = ''
  invitation.value = ''
  error.value = ''
  notice.value = ''
}

async function submit() {
  if (busy.value) return
  error.value = ''
  notice.value = ''
  if (registering.value && password.value !== confirmation.value) {
    error.value = '两次输入的密码不一致。'
    return
  }
  busy.value = true
  try {
    if (registering.value) {
      const result = await register(username.value, password.value, invitation.value)
      username.value = result.username
      switchForm()
      notice.value = '账号已创建，请用刚设置的密码登录。'
    } else await login(username.value, password.value)
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '请求未完成，请重试。'
  } finally {
    password.value = ''
    confirmation.value = ''
    busy.value = false
  }
}
</script>

<template>
  <main class="lab-login">
    <form class="panel login-panel" @submit.prevent="submit">
      <h1>ResearchPilot</h1>
      <h2>{{ registering ? '注册实验室账号' : '登录实验室工作台' }}</h2>
      <template v-if="registering">
        <label for="lab-invite">邀请码</label>
        <input id="lab-invite" v-model.trim="invitation" autocomplete="off" autocapitalize="off" spellcheck="false" required maxlength="43" />
      </template>
      <label for="lab-username">账号</label>
      <input id="lab-username" v-model="username" autocomplete="username" autocapitalize="off" spellcheck="false" required maxlength="80" />
      <label for="lab-password">密码</label>
      <input id="lab-password" v-model="password" type="password" :autocomplete="registering ? 'new-password' : 'current-password'"
        :minlength="registering ? 12 : undefined" required maxlength="256" />
      <template v-if="registering">
        <span class="note">密码至少 12 个字符</span>
        <label for="lab-confirm-password">确认密码</label>
        <input id="lab-confirm-password" v-model="confirmation" type="password" autocomplete="new-password" required maxlength="256" />
      </template>
      <p v-if="error || session.error" class="error-text" role="alert">{{ error || session.error }}</p>
      <p v-if="notice" role="status">{{ notice }}</p>
      <el-button type="primary" native-type="submit" :loading="busy">{{ registering ? '创建账号' : '登录' }}</el-button>
      <el-button text :disabled="busy" @click="switchForm">{{ registering ? '返回登录' : '使用邀请码注册' }}</el-button>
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
