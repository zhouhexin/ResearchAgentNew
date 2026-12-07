import {session} from './session'

function storageKey() {
  if (!session.enabled) return 'rp-ollama-thinking'
  return session.user ? `rp-ollama-thinking:${session.user.id}` : null
}

export function ollamaThinkingPreference(): boolean | undefined {
  const key = storageKey()
  if (!key) return
  try {
    const saved = localStorage.getItem(key)
    if (saved === 'true' || saved === 'false') return saved === 'true'
  } catch {
    return
  }
}

export function saveOllamaThinkingPreference(value?: boolean) {
  const key = storageKey()
  if (!key) throw new Error('请先登录实验室工作台。')
  if (value === undefined) localStorage.removeItem(key)
  else localStorage.setItem(key, String(value))
}
