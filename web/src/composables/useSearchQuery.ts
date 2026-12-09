import {computed, onBeforeUnmount, ref, watch} from 'vue'
import {api, mode} from '../api'

type Years = {start_year?: number; end_year?: number}

export function useSearchQuery(input: () => string, source: 'arxiv' | 'venues', years: Years,
                               options: {keywords?: string; explicitYears?: boolean; inferredYears?: boolean} = {}) {
  const described = computed(() => /\p{Script=Han}/u.test(input()) && (source !== 'arxiv'
    || !/^\s*\(?(?:all|ti|au|abs|cat|id):/i.test(input())))
  const keywords = ref(options.keywords ?? '')
  const stage = ref('')
  const initialYears = options.inferredYears ? {start_year:undefined, end_year:undefined}
    : {start_year:years.start_year, end_year:years.end_year}
  let editedYears = Boolean(options.explicitYears)
  const inferredYears = ref(Boolean(options.inferredYears))
  let disposed = false

  watch(input, () => {
    keywords.value = ''
    if (inferredYears.value) Object.assign(years, initialYears)
    inferredYears.value = false
  }, {flush:'sync'})
  onBeforeUnmount(() => { disposed = true })

  function chooseYears() {
    editedYears = true
    inferredYears.value = false
  }

  async function prepare() {
    const description = input().trim()
    if (!described.value) return description
    if (keywords.value.trim()) return keywords.value.trim()
    if (mode() === 'demo') throw Error('演示模式可手动输入英文检索词，自动生成需要连接真实 API。')
    stage.value = '正在准备检索词…'
    try {
      const {task_id} = await api.startSearchQuery(description, source)
      const deadline = Date.now() + 120000
      while (!disposed && description === input().trim() && Date.now() < deadline) {
        const task = await api.task(task_id)
        if (disposed || description !== input().trim()) break
        if (task.status === 'succeeded' && task.search_query_result) {
          const result = task.search_query_result
          keywords.value = result.query
          if (!editedYears && (result.start_year !== null || result.end_year !== null)) {
            years.start_year = result.start_year ?? undefined
            years.end_year = result.end_year ?? undefined
            inferredYears.value = true
          }
          return result.query
        }
        if (task.status !== 'queued' && task.status !== 'running') {
          throw Error(task.error?.message || '未生成检索词，可手动输入英文检索词。')
        }
        stage.value = task.stage ?? stage.value
        await new Promise(resolve => setTimeout(resolve, 1200))
      }
      throw Error('检索词任务尚未返回，可查看任务进度后重试，或手动输入英文检索词。')
    } finally {
      stage.value = ''
    }
  }

  return {described, keywords, stage, inferredYears, chooseYears, prepare}
}
