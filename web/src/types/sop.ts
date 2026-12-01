export interface SopDefinition {
  title: string
  workflow: 'close_read' | 'compare' | 'review' | 'coverage'
  steps: string[]
  skills: string[]
  max_calls: number
  max_seconds: number
  rereads: number
}

export interface SopTemplate {
  id: string
  revision: number
  definition: SopDefinition
}

export interface SopVersion extends SopTemplate {
  scope: 'personal' | 'lab'
  owner: boolean
  manage: boolean
  latest_revision: number
  active_revision: number | null
  state: 'candidate' | 'approved' | 'revoked'
  experience: {id: string; revision: number; sha256: string}[]
  evolution: {decision_id: string; candidate_id: string} | null
}

export interface SopDraft {
  yaml: string
  scope: SopVersion['scope']
  share: boolean
  experiences: string[]
  based_on_decision: string | null
}

export interface SopPair {
  baseline_task: string
  candidate_task: string
  baseline_quality: number
  candidate_quality: number
  reason: string
}

export interface SopSelection {
  id: string
  revision: number
  paper_ids: number[]
  preview: boolean
}
