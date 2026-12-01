interface MemoryText {
  title: string
  content: string
  topics: string[]
  expires_at: string | null
}

export interface MemoryNote extends MemoryText {
  kind: 'preference' | 'progress' | 'hypothesis'
}

export interface MemoryItem {
  id: string
  revision: number
  status: 'active' | 'disabled' | 'revoked'
  updated_at: number
  note: MemoryNote
}

export interface MemorySnapshot {
  policy: string
  context_characters: number
  entries: {id: string; revision: number; sha256: string; kind: MemoryNote['kind'] | LabMemoryNote['kind']}[]
}

export interface LabMemoryNote extends MemoryText {
  kind: 'experience' | 'evidence_link' | 'hypothesis'
  source_ref: string | null
}

export interface LabMemoryItem extends Omit<MemoryItem, 'note' | 'status'> {
  note: LabMemoryNote & {source: {paper_title: string; page_number: number | null} | null}
  status: MemoryItem['status'] | 'candidate'
  owner_id: string
  author: string
  reviewer?: string
  reviewed_at: number | null
  review_reason?: string | null
  unavailable_reason?: string
}

export type LabMemoryList = 'published' | 'mine' | 'review'
