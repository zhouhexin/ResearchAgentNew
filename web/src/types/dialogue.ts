import type {MemorySnapshot} from './memory'
import type {SopTemplate} from './sop'

export interface DialogueEvidence {
  evidence_id: string
  paper_id: number
  paper_title: string
  page_number: number | null
  document_id: number
  start_char: number
  end_char: number
  text: string
}

export interface DialogueMemoryText {
  title: string
  content: string
}

export interface DialogueRun {
  id: string
  status: 'queued' | 'running' | 'waiting' | 'partial' | 'succeeded' | 'failed'
  stage: string
  messages: {role: 'user' | 'assistant'; text: string}[]
  pending: {id: string; kind: 'external' | 'clarify'; question: string} | null
  result: {
    claims?: {statement: string; evidence_ids: string[]}[]
    gaps?: string[]
    evidence?: Record<string, DialogueEvidence>
    paper_ids?: number[]
    report_id?: string
    coverage_id?: string
    draft_id?: string
    stop_reason?: string
    message?: string
    memory_lookup?: boolean
  } | null
  error?: {code: string; message: string} | null
  plan_id?: string
  execution_id?: string
  steps: string[]
  calls_used: number
  can_resume: boolean
  personal_memory?: MemorySnapshot | null
  memory_originals?: DialogueMemoryText[]
  memory_summaries?: DialogueMemoryText[]
  memory_lookup_error?: string
  memory_originals_error?: string
  memory_input_tokens_estimate?: number
  explicit_memory_write?: {ids: string[]; pending_ids?: string[]; withheld: number; failed: boolean;
    comparison_authorized?: boolean} | null
  memory_check_pending?: boolean
  memory_conflicts?: {id:string; question:string; incoming:string; previous:string[];
    decision:'this_dialogue'|'update'|null}[]
  memory_operations?: string[]
  lab_memory?: MemorySnapshot | null
  lab_memory_operations?: string[]
  sop?: (SopTemplate & {preview: boolean; sha256: string}) | null
  budget: {max_calls: number}
}

export interface DialogueReply {
  action: 'clarify' | 'allow_external' | 'local_only' | 'resume' | 'memory_this_dialogue' | 'memory_update'
  prompt_id?: string
  message?: string
}
