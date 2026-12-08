import {reactive} from 'vue'
import {http, setSessionHeaders} from './http'

interface Member {id: string; username: string; role: string}
interface Session {enabled: boolean; user: Member | null; csrf_token: string | null}
const expectedLab = import.meta.env.VITE_LAB_MODE === 'true'
export const session = reactive({
  enabled: expectedLab,
  user: null as Member | null,
  csrf: null as string | null,
  ready: false,
  error: '',
})

function apply(state: Session) {
  session.enabled = state.enabled
  session.user = state.user
  session.csrf = state.csrf_token
}

function forget() {
  session.user = null
  session.csrf = null
}

setSessionHeaders(() => session.csrf, () => {
  if (session.enabled) forget()
})

export async function loadSession() {
  session.error = ''
  try {
    const {data} = await http.get<Session>('/auth/me', {timeout: 4000})
    if (expectedLab && !data.enabled) {
      session.error = '后端尚未启用实验室模式。'
      return
    }
    apply(data)
  } catch {
    if (expectedLab || session.enabled) session.error = '无法连接实验室账号服务。'
  } finally {
    session.ready = true
  }
}

export async function login(username: string, password: string) {
  const {data} = await http.post<Session>('/auth/login', {username, password})
  apply(data)
  await loadSession()
}

export async function register(username: string, password: string, invitationCode: string) {
  const {data} = await http.post<{username: string}>('/auth/register', {
    username, password, invitation_code: invitationCode,
  })
  return data
}

export async function createInvitation() {
  const {data} = await http.post<{invitation_code: string; expires_at: number}>('/auth/invitations')
  return data
}

export async function logout() {
  await http.post('/auth/logout')
  forget()
}
