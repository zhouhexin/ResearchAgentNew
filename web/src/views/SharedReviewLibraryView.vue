<script setup lang="ts">
import {onMounted, ref} from 'vue'
import {api} from '../api'
import {session} from '../api/session'
import type {SharedReviewSummary} from '../types/research'

const reviews = ref<SharedReviewSummary[]>([])
const next = ref<string|null>(null)
const loading = ref(false)
const error = ref('')
const dateFormat = new Intl.DateTimeFormat('zh-CN', {dateStyle:'medium'})

function reviewLink(id: string) {
  return {path:'/reviews', query:{reviewId:id}}
}

async function load() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    const page = await api.sharedReviews(next.value ?? undefined)
    reviews.value.push(...page.items)
    next.value = page.next_cursor
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '暂时无法读取共享综述。'
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  if (session.enabled) void load()
})
</script>

<template>
  <div class="page-heading">
    <h1>实验室共享综述</h1>
    <RouterLink class="back-link" to="/reviews">返回文献综述</RouterLink>
  </div>
  <p v-if="!session.enabled" class="quiet-empty panel">此页面在实验室模式下可用。</p>
  <template v-else>
    <ul v-if="reviews.length" class="panel shared-review-list">
      <li v-for="review in reviews" :key="review.id" class="shared-review-row">
        <div class="shared-review-content">
          <h2><RouterLink :to="reviewLink(review.id)">{{ review.title }}</RouterLink></h2>
          <p v-if="review.topic !== review.title">{{ review.topic }}</p>
          <p class="muted">
            {{ review.lab_share.author }} · {{ review.paper_count }} 篇论文 ·
            <time :datetime="new Date(review.lab_share.shared_at * 1000).toISOString()">
              {{ dateFormat.format(review.lab_share.shared_at * 1000) }}
            </time>
          </p>
        </div>
        <RouterLink v-if="review.owned_review_id" class="manage-link" :to="reviewLink(review.owned_review_id)">
          管理共享
        </RouterLink>
      </li>
    </ul>
    <p v-if="!reviews.length && !loading && !error" class="quiet-empty panel">目前没有共享综述。</p>
    <p v-if="loading" class="muted" role="status">正在读取共享综述…</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <el-button v-if="next || error" :disabled="loading" @click="load">{{ error ? '重试' : '加载更多' }}</el-button>
  </template>
</template>

<style scoped>
.page-heading { flex-wrap:wrap; align-items:center; gap:12px }
.back-link, .manage-link { white-space:nowrap }
.shared-review-list { padding:0; margin:0 0 16px; list-style:none }
.shared-review-row { display:flex; align-items:start; justify-content:space-between; gap:16px; padding:16px 20px }
.shared-review-row + .shared-review-row { border-top:1px solid var(--rp-border) }
.shared-review-content { min-width:0; overflow-wrap:anywhere }
.shared-review-content h2 { font-size:16px; margin:0 0 6px }
.shared-review-content p { margin:4px 0 0 }
@media (max-width:540px) {
  .shared-review-row { flex-direction:column; gap:8px; padding:14px }
}
</style>
