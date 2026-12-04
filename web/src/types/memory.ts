interface MemoryText {
  title: string
  content: string
  topics: string[]
  expires_at: string | null
}

export interface MemoryConsent {
  automatic_capture: boolean
  compare_explicit: boolean
  revision: number
}

export interface MemoryNote extends MemoryText {
  kind: 'preference' | 'progress' | 'hypothesis'
}

export interface MemoryItem {
  id: string
  revision: number
  status: 'active' | 'disabled' | 'revoked' | 'pending'
  updated_at: number
  note: MemoryNote
}

export interface MemorySnapshot {
  policy: string
  context_characters: number
  mode?: 'none' | 'preference' | 'research' | 'status' | 'original'
  time?: {kind: 'current' | 'as_of' | 'previous'; timezone: string; date?: string}
  entries: {id: string; revision: number; sha256: string; kind: MemoryNote['kind'] | LabMemoryNote['kind'];
    recorded_at?: number}[]
}

export interface LabMemoryNote extends MemoryText {
  kind: 'experience' | 'evidence_link' | 'hypothesis'
  source_ref: string | null
}

export interface LabMemoryItem extends Omit<MemoryItem, 'note' | 'status'> {
  note: LabMemoryNote & {source: {paper_title: string; page_number: number | null} | null}
  status: Exclude<MemoryItem['status'], 'pending'> | 'candidate'
  owner_id: string
  author: string
  reviewer?: string
  reviewed_at: number | null
  review_reason?: string | null
  unavailable_reason?: string
}

export type LabMemoryList = 'published' | 'mine' | 'review'
