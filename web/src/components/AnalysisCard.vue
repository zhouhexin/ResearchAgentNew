<script setup lang="ts">
import type {Finding} from '../types/research'
import EvidenceCitation from './EvidenceCitation.vue'
defineProps<{title:string;findings:Finding[];paperId?:number;number?:number;archived?:boolean}>()
</script>
<template>
  <section class="panel analysis-card">
    <header><span class="section-number">{{String(number||1).padStart(2,'0')}}</span><h3>{{title}}</h3><span class="count">{{findings.length}} 项</span></header>
    <div v-if="!findings.length" class="quiet-empty">本次没有足够的原文证据。</div>
    <article v-for="(finding,i) in findings" :key="i" class="finding">
      <p>{{finding.statement}}</p>
      <ul v-if="archived" class="note">
        <li v-for="(e,index) in finding.evidence" :key="index"><code>{{e.evidence_id}}</code> {{e.quote}}</li>
      </ul>
      <div v-else class="citation-row">
        <EvidenceCitation v-for="e in finding.evidence" :key="e.evidence_id" :ref-id="paperId?`P${paperId}:${e.evidence_id}`:e.evidence_id"/>
      </div>
    </article>
  </section>
</template>
