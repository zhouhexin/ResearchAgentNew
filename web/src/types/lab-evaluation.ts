export interface Contribution {
  id: string
  task_id: string
  created_at: number
  revoked_at: number | null
}

interface ReleaseVersion {
  decision_id: string
  binding_id: string
  percent: number
}

export interface ReleaseState {
  revision: number
  active: ReleaseVersion | null
  canary: ReleaseVersion | null
  observations: Record<'baseline' | 'candidate', {
    tasks: number; succeeded: number; hard_errors: number; calls: number; seconds: number; timed_tasks: number
  }> | null
}

export interface ReleaseDecision {
  candidate_binding_id: string
  policy_sha256: string
  eligible: boolean
  reasons: string[]
  metrics: Record<string, Record<string, Record<'baseline' | 'anchor' | 'candidate', {
    success: number; quality: number; semantic: number
  }>>>
}
