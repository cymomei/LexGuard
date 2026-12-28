export type Task = 'consult' | 'contract'
export type Stance = 'party_a' | 'party_b'
export type Risk = 'high' | 'medium' | 'low' | 'pass'
export type Fields = Record<string, unknown>
export interface HealthResponse {
  status: 'ok' | 'degraded'
  mock_external_services: boolean
  services: Record<string, 'ok' | 'mock' | 'error'>
  error_details?: Record<string, string> | null
}
export interface LegalCitation {
  chunk_id: string
  doc_type: 'statute' | 'guiding_case'
  title: string
  article_no: string
  content: string
  parent_context: string
  validity_status: '现行有效' | '已修改' | '已废止'
  effective_date: string
  rerank_score: number
}
export interface CaseProfile {
  dispute_category: string
  user_role: string
  confirmed_facts: string[]
  key_numbers: Fields
  missing_critical_slots: string[]
}
export interface ClauseRiskItem {
  clause_id: string
  clause_title: string
  original_text: string
  risk_level: Risk
  stance_impact: string
  citations: LegalCitation[]
  suggested_revision: string
  citation_verified: boolean
}
export interface Parties {
  contract_type: string
  party_a_name: string
  party_b_name: string
  party_a_role: string
  party_b_role: string
}
export interface UploadedContract extends Parties {
  contract_id: string
  task_id: string
  thread_id: string
  minio_url: string
  total_clauses: number
}
export interface ContractReport {
  thread_id: string
  task_id: string
  stance: Stance | 'neutral'
  total_clauses: number
  risk_items: ClauseRiskItem[]
  risk_counts: Record<Risk, number>
  summary_markdown: string
}
export interface ConsultRequest { thread_id: string; message: string }
export interface AgentResumeRequest {
  thread_id: string
  task_type: Task
  resume_value: string | Fields
  interrupt_id?: string
}
export interface ContractStreamRequest {
  thread_id: string
  contract_id?: string
  party_stance?: Stance
}
export type Interrupt = { interrupt_id: string; prompt: string } & (
  | { task_type: 'consult'; questions: Record<string, string>; missing_slots: string[]; case_profile: CaseProfile }
  | ({ task_type: 'contract'; options: Record<Stance, string> } & Parties)
)
export interface ThreadState {
  thread_id: string
  interrupted: boolean
  interrupts: Interrupt[]
  case_profile: CaseProfile | null
  final_answer: string
  citations: LegalCitation[]
  contract_id: string | null
  contract_report: ContractReport | null
  summary_markdown: string
}
export type Done = (ContractReport & { task_type: 'contract' }) | {
  task_type: 'consult'
  thread_id: string
  final_answer: string
  case_profile: CaseProfile
  citations: LegalCitation[]
  tool_results: Fields[]
  rewrite_count: number
}
interface Payloads {
  node_start: Fields
  node_end: Fields & { status: 'completed' | 'interrupted' | 'error'; case_profile?: CaseProfile }
  hitl_interrupt: Interrupt
  answer_token: { text: string }
  citations: { citations: LegalCitation[] }
  clause_risk: { item: ClauseRiskItem }
  done: Done
  error: { message: string }
}
export type SSETraceEvent = {
  [K in keyof Payloads]: {event_type: K; node_name: string; duration_ms: number | null; payload: Payloads[K]}
}[keyof Payloads]
