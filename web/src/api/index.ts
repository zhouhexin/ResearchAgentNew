import type {DialogueMemoryText,DialogueReply,DialogueRun} from '../types/dialogue'
import type {ModelConfiguration,ModelConfigurationState} from '../types/model-configuration'
import type {LabMemoryItem,LabMemoryList,LabMemoryNote,MemoryConsent,MemoryItem,MemoryNote} from '../types/memory'
import type {Contribution,ReleaseDecision,ReleaseState} from '../types/lab-evaluation'
import type {SopDraft,SopPair,SopSelection,SopTemplate,SopVersion} from '../types/sop'
import {http} from './http'
import {session} from './session'
import {ollamaThinkingPreference} from './ollama-preference'
import type {ResearchExecution} from '../types/execution'
import {demoRequest} from './demo'
import {cleanParams} from './utils'
import type {ResearchPlan,ResearchPlanRecord} from '../types/planning'
import type {ResearchSearchResponse} from '../types/research-search'
import type {AbstractTranslationResponse} from '../types/translation'
import type {ClaimReviewRecord} from '../types/claim-review'
import type {SharedReviewSummary} from '../types/research'
import type {AnalysisResult,AnalysisSharing,DocumentSummary,EvidenceRecord,Health,PageResult,PaperSummary,ReviewResult,ReviewSharing,ReviewComparison,SearchPaper,VenueSummary,TaskInfo,HttpBackend,ModelCheckMode} from '../types/research'
export const mode=()=>session.enabled?'api':localStorage.getItem('rp-data-mode')||import.meta.env.VITE_DATA_MODE||'demo'
async function request<T>(method:string,path:string,data?:unknown,params?:Record<string,unknown>):Promise<T>{
  const cleanedParams=cleanParams(params)
  if(mode()==='demo')return demoRequest<T>(method,path,data,cleanedParams)
  const thinking = /^\/(agent|analyses|reviews|system|translations)(\/|$)/.test(path) ? ollamaThinkingPreference() : undefined
  return (await http.request<T>({
    method,url:path,data,params:cleanedParams,
    ...(thinking === undefined ? {} : {headers: {'X-RP-Ollama-Thinking': String(thinking)}}),
    ...(data instanceof FormData?{timeout:120000}:path.startsWith('/venues/')?{timeout:240000}:path==='/agent/chat'?{timeout:600000}:{}),
  })).data
}
export const api={
 researchSops:()=>request<{templates:SopTemplate[];items:SopVersion[]}>('GET','/sops'),
 createSop:(body:SopDraft)=>request<SopVersion>('POST','/sops',body),
 reviseSop:(item:SopVersion,body:SopDraft)=>request<SopVersion>(
   'POST',`/sops/${encodeURIComponent(item.id)}/revisions`,{...body,expected_revision:item.latest_revision}),
 activateSop:(item:SopVersion,pairs:SopPair[])=>request<SopVersion>(
   'POST',`/sops/${encodeURIComponent(item.id)}/revisions/${item.revision}/activate`,{expected_active:item.active_revision,pairs}),
 revokeSop:(item:SopVersion)=>request<SopVersion>(
   'POST',`/sops/${encodeURIComponent(item.id)}/revisions/${item.revision}/revoke`,{expected_active:item.active_revision}),
 disableSop:(item:SopVersion)=>request<void>(
   'POST',`/sops/${encodeURIComponent(item.id)}/disable`,{expected_active:item.active_revision}),
 evaluationContributions:()=>request<{items:Contribution[]}>('GET','/lab-evaluation/contributions'),
 grantEvaluation:(task_id:string)=>request<Contribution>('POST','/lab-evaluation/contributions',{task_id,confirmed:true}),
 withdrawEvaluation:(id:string)=>request<Contribution>('POST',`/lab-evaluation/contributions/${encodeURIComponent(id)}/revoke`),
 answerRelease:()=>request<ReleaseState>('GET','/lab-evaluation/release'),
 answerDecision:(id:string)=>request<ReleaseDecision>('GET',`/lab-evaluation/release/decisions/${encodeURIComponent(id)}`),
 publishAnswer:(decision_id:string,expected_revision:number,percent:number,reason:string,monitoring_review_id?:string)=>request<void>(
   'POST','/lab-evaluation/release/publish',{decision_id,expected_revision,percent,reason,monitoring_review_id}),
 rollbackAnswer:(expected_revision:number)=>request<void>('POST','/lab-evaluation/release/rollback',{expected_revision}),
 startDialogue:(message:string,request_id:string,useMemory=false,useLabMemory=false,sop?:SopSelection)=>request<{task_id:string}>(
   'POST','/agent/runs',{message,request_id,...(useMemory?{use_personal_memory:true,
     memory_timezone:Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'}:{}),
     ...(useLabMemory?{use_lab_memory:true}:{}),...(sop?{sop}:{})}),
 personalMemory:()=>request<{items:MemoryItem[]}>('GET','/memory'),
 memoryConsent:()=>request<MemoryConsent>('GET','/memory/consent'),
 updateMemoryConsent:({revision, automatic_capture, compare_explicit}:MemoryConsent)=>
   request<MemoryConsent>('PUT','/memory/consent',{expected_revision:revision, automatic_capture, compare_explicit}),
 createMemory:(note:MemoryNote)=>request<MemoryItem>('POST','/memory',note),
 updateMemory:(item:MemoryItem,note:MemoryNote,status:'active'|'disabled')=>request<MemoryItem>('PATCH',`/memory/${encodeURIComponent(item.id)}`,{expected_revision:item.revision,note,status}),
 revokeMemory:(item:MemoryItem)=>request<MemoryItem>('POST',`/memory/${encodeURIComponent(item.id)}/revoke`,{expected_revision:item.revision}),
 labMemory:(view:LabMemoryList,offset:number)=>request<{items:LabMemoryItem[];has_more:boolean;page_size:number}>('GET','/memory/lab',undefined,{view,offset}),
 submitLabMemory:(note:LabMemoryNote,consent:boolean)=>request<LabMemoryItem>('POST','/memory/lab',{note,consent}),
 reviewLabMemory:(item:LabMemoryItem,decision:'approve'|'reject',reason:string)=>request<LabMemoryItem>(
   'POST',`/memory/lab/${encodeURIComponent(item.id)}/review`,{expected_revision:item.revision,decision,reason}),
 revokeLabMemory:(item:LabMemoryItem)=>request<LabMemoryItem>(
   'POST',`/memory/lab/${encodeURIComponent(item.id)}/revoke`,{expected_revision:item.revision}),
 labMemorySource:(item:LabMemoryItem)=>request<EvidenceRecord>(
   'GET',`/memory/lab/${encodeURIComponent(item.id)}/source`,undefined,{revision:item.revision}),
 dialogueRun:(id:string)=>request<DialogueRun>('GET',`/agent/runs/${encodeURIComponent(id)}`),
 dialogueMemoryOriginals:(id:string)=>request<{items:DialogueMemoryText[]}>(
   'GET',`/agent/runs/${encodeURIComponent(id)}/memory-originals`),
 replyDialogue:(id:string,body:DialogueReply)=>request<{task_id:string}>('POST',`/agent/runs/${encodeURIComponent(id)}/reply`,body),
 reviewDraft:(id:string)=>request<import('../types/report-check').ReviewDraftSource>('GET',`/reviews/drafts/${encodeURIComponent(id)}`),
 resumeReviewPublication:(id:string)=>request<{task_id:string}>('POST',`/reviews/drafts/${encodeURIComponent(id)}/publish`),
 reportChecks:(id:string)=>request<{items:import('../types/report-check').ReportCheckTask[]}>('GET',`/reviews/${encodeURIComponent(id)}/checks`),
 reportCheck:(id:string,result:string)=>request<import('../types/report-check').ReportCheckResult>('GET',`/reviews/${encodeURIComponent(id)}/checks/${encodeURIComponent(result)}`),
 startReportCheck:(id:string,kind:import('../types/report-check').CheckKind,resume_request_id?:string,budget?:{max_calls:number;total_seconds:number})=>request<{task_id:string;request_id:string}>('POST',`/reviews/${encodeURIComponent(id)}/checks`,{kind,...budget,...(resume_request_id?{resume_request_id}:{})}),
 handoffReport:(id:string,body:Record<string,unknown>)=>request<{artifact_id:string;issues:unknown[]}>('POST',`/evaluation/reports/${encodeURIComponent(id)}/handoff`,body),
 analysisSharing:(id:string)=>request<AnalysisSharing>('GET',`/analyses/${encodeURIComponent(id)}/sharing`),
 shareAnalysis:(id:string,preview_sha256:string)=>request<AnalysisSharing>('POST',`/analyses/${encodeURIComponent(id)}/sharing`,{preview_sha256}),
 revokeAnalysis:(id:string,share_id:string)=>request<AnalysisSharing>('POST',`/analyses/${encodeURIComponent(id)}/sharing/revoke`,{share_id}),
 sharedReviews:(after?:string)=>request<{items:SharedReviewSummary[];next_cursor:string|null}>(
   'GET','/reviews/shared',undefined,{after}),
 reviewSharing:(id:string)=>request<ReviewSharing>('GET',`/reviews/${encodeURIComponent(id)}/sharing`),
 shareReview:(id:string,preview_sha256:string)=>request<ReviewSharing>('POST',`/reviews/${encodeURIComponent(id)}/sharing`,{preview_sha256}),
 revokeReview:(id:string,share_id:string)=>request<ReviewSharing>('POST',`/reviews/${encodeURIComponent(id)}/sharing/revoke`,{share_id}),
 sharedReviewEvidence:(id:string,ref:string)=>request<EvidenceRecord>('GET',`/reviews/${encodeURIComponent(id)}/evidence/${encodeURIComponent(ref)}`),
 claimReviews:(id:string)=>request<{items:ClaimReviewRecord[]}>('GET',`/analyses/${encodeURIComponent(id)}/claim-reviews`),
 claimReview:(id:string)=>request<ClaimReviewRecord>('GET',`/claim-reviews/${encodeURIComponent(id)}`),
 startClaimReview:(id:string,resume_review_id?:string,new_run=false)=>request<{task_id:string;review_id:string;reused:boolean}>('POST',`/analyses/${encodeURIComponent(id)}/claim-reviews`,undefined,{resume_review_id,...(new_run?{new_run:true}:{})}),
 lookupAbstractTranslation:(title:string,abstract:string)=>request<AbstractTranslationResponse|null>('POST','/translations/abstract/lookup',{title,abstract}),
 startAbstractTranslation:(title:string,abstract:string)=>request<{task_id:string;translation_id:string;reused:boolean}>('POST','/translations/abstract',{title,abstract}),
 abstractTranslation:(id:string)=>request<AbstractTranslationResponse>('GET',`/translations/abstract/${encodeURIComponent(id)}`),
 startResearchPlan:(goal:string)=>request<{task_id:string;reused?:boolean}>('POST','/agent/plans',{goal}),
 researchPlan:(id:string)=>request<ResearchPlanRecord>('GET',`/agent/plans/${encodeURIComponent(id)}`),
 saveResearchPlan:(id:string,plan:ResearchPlan,expected_revision:number)=>request<ResearchPlanRecord>('PUT',`/agent/plans/${encodeURIComponent(id)}`,{plan,expected_revision}),
 startPlanSearch:(id:string,expected_revision:number,per_query:number,refresh=false)=>request<{task_id:string;run_id:string;reused:boolean}>('POST',`/agent/plans/${encodeURIComponent(id)}/search`,{expected_revision,per_query,...(refresh?{refresh:true}:{})}),
 planSearch:(id:string,run_id?:string)=>request<ResearchSearchResponse>('GET',`/agent/plans/${encodeURIComponent(id)}/search`,undefined,{run_id}),
 startPlanExecution:(id:string,body:{expected_revision:number;search_run_id:string;candidate_ids:string[];analysis_scope?:'full'|'fast';review_after_analysis?:boolean})=>request<{task_id:string;execution_id:string;reused:boolean}>('POST',`/agent/plans/${encodeURIComponent(id)}/executions`,body),
 startLibraryExecution:(id:string,body:{expected_revision:number;papers:{paper_id:number;analysis_id?:string}[];analysis_scope:'full'|'fast';review_after_analysis:boolean})=>request<{task_id:string;execution_id:string;reused:boolean}>('POST',`/agent/plans/${encodeURIComponent(id)}/library-executions`,body),
 resumePlanExecution:(id:string,execution_id:string)=>request<{task_id:string;execution_id:string;reused:boolean}>('POST',`/agent/plans/${encodeURIComponent(id)}/executions/${encodeURIComponent(execution_id)}/resume`),
 planExecutions:(id:string,search_run_id?:string)=>request<{items:ResearchExecution[]}>('GET',`/agent/plans/${encodeURIComponent(id)}/executions`,undefined,{search_run_id}),
 planComparison:(id:string,execution:string)=>request<ReviewComparison>('GET',`/agent/plans/${encodeURIComponent(id)}/executions/${encodeURIComponent(execution)}/comparison`),
 startPlanReport:(id:string,execution:string,body:{research_question:string;comparison_dimensions:string[]})=>request<{task_id:string;report_id:string;reused:boolean}>('POST',`/agent/plans/${encodeURIComponent(id)}/executions/${encodeURIComponent(execution)}/reports`,body),
 planReports:(id:string,execution:string)=>request<{items:unknown[]}>('GET',`/agent/plans/${encodeURIComponent(id)}/executions/${encodeURIComponent(execution)}/reports`),
 health:()=>request<Health>('GET','/system/health'),
  modelConfiguration:()=>request<ModelConfigurationState>('GET','/system/model-config'),
  saveModelConfiguration:(settings:ModelConfiguration|null,expected_revision:string|null,api_key?:string)=>
    request<ModelConfigurationState>('PUT','/system/model-config',{settings,expected_revision,api_key}),
 latestModelCheck:(p:{mode:ModelCheckMode;http_backend?:HttpBackend})=>request<TaskInfo|null>('GET','/system/model-check',undefined,p),
 startModelCheck:(body:{mode:ModelCheckMode;http_backend?:HttpBackend;timeout?:number})=>request<{task_id:string;reused?:boolean}>('POST','/system/model-check',body),
 search:(p:Record<string,unknown>)=>request<PageResult<SearchPaper>>('GET','/papers/search',undefined,p),
 startSearchQuery:(description:string, source:'arxiv'|'venues')=>request<{task_id:string}>('POST','/search-query',{description,source}),
 venues:()=>request<{items:VenueSummary[]}>('GET','/venues'),
 venueSearch:(p:Record<string,unknown>)=>request<PageResult<SearchPaper>&{notice:string}>('GET','/venues/papers',undefined,p),
 cvprSearch:(p:Record<string,unknown>)=>request<PageResult<SearchPaper>&{notice:string}>('GET','/venues/cvpr/papers',undefined,p),
 paperPublication:(id:number)=>request<{items:(import('../types/research').PublicationInfo&{year:number;venue:{slug:string;name:string}})[]}>('GET',`/papers/${id}/publication`),
 savePapers:(papers:SearchPaper[])=>request<{created:number;existing:number;rejected:number}>('POST','/papers/batch',{papers}),
 papers:(p:Record<string,unknown>={})=>request<PageResult<PaperSummary>>('GET','/papers',undefined,p),
 paper:(id:number)=>request<PaperSummary>('GET',`/papers/${id}`),documents:(id:number)=>request<DocumentSummary[]>('GET',`/papers/${id}/documents`),
 chunks:(id:number,p:Record<string,unknown>)=>request<PageResult<EvidenceRecord>>('GET',`/documents/${id}/chunks`,undefined,p),
 evidence:(id:string)=>request<EvidenceRecord>('GET',`/evidence/${encodeURIComponent(id)}`),
 upload:(id:number,file:File)=>{const f=new FormData();f.append('file',file);f.append('confirmed','true');return request<{task_id:string}>('POST',`/papers/${id}/documents`,f)},
 fetchFulltext:(id:number)=>request<{task_id:string}>('POST',`/papers/${id}/documents/fetch`),
 importUrl:(id:number,url:string)=>request<{task_id:string}>('POST',`/papers/${id}/documents/from-url`,{url}),
 analyses:(id:number)=>request<AnalysisResult[]>('GET','/analyses',undefined,{paper_id:id}),analysis:(id:string)=>request<AnalysisResult>('GET',`/analyses/${encodeURIComponent(id)}`),
 analysisProgress:(id:number)=>request<TaskInfo|null>('GET',`/analyses/progress/${id}`),
 startAnalysis:(id:number,max_chunks:number,options:Record<string,unknown>={})=>request<{task_id:string;reused?:boolean;source_reparsed?:boolean}>('POST','/analyses',{paper_id:id,max_chunks,...options}),
 comparePapers:(paper_ids:number[],analysis_ids?:string[])=>request<ReviewComparison>('POST','/reviews/compare',{paper_ids,...(analysis_ids?{analysis_ids}:{})}),
 suggestReviewQuestions:(paper_ids:number[],analysis_ids:string[])=>request<{task_id:string;reused?:boolean}>('POST','/reviews/questions',{paper_ids,analysis_ids}),
 startReview:(paper_ids:number[],topic:string,analysis_ids?:string[],source_question_task_id?:string)=>request<{task_id:string;reused?:boolean}>('POST','/reviews',{paper_ids,topic,analysis_ids,source_question_task_id}),review:(id:string)=>request<ReviewResult>('GET',`/reviews/${encodeURIComponent(id)}`),
 tasks:(p:Record<string,unknown>={})=>request<PageResult<TaskInfo>>('GET','/tasks',undefined,p),task:(id:string)=>request<TaskInfo>('GET',`/tasks/${encodeURIComponent(id)}`),
 cancelTask:(id:string)=>request<{task_id:string}>('POST',`/tasks/${encodeURIComponent(id)}/cancel`),
 chat:(message:string,session_id:string|null)=>request<{session_id:string;answer:string;citations:string[];tools_used:{name:string;status:string}[];citation_status:string}>('POST','/agent/chat',{message,session_id}),
 evaluationCapabilities:()=>request<Record<string,unknown>>('GET','/evaluation/capabilities'),
 evaluationAction:(action:string,content:Record<string,unknown>)=>request<Record<string,unknown>>('POST',`/evaluation/${action}`,{content}),
 evaluationExecute:(job_id:string)=>request<{task_id:string;job_id:string}>('POST','/evaluation/execute',{job_id,confirm_model_calls:true}),
 evaluationArtifact:(id:string)=>request<Record<string,unknown>>('GET',`/evaluation/artifacts/${encodeURIComponent(id)}`),
 inspectAcceptance:(plan:string,execution:string,body:{coverage_id?:string;report_id?:string;report_review_id?:string;report_replay_id?:string})=>request<import('../types/acceptance').Inspection>('POST',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/acceptance/inspect`,body),
 saveAcceptance:(plan:string,execution:string,body:Record<string,unknown>)=>request<import('../types/acceptance').Acceptance>('POST',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/acceptance`,body),
 acceptanceHistory:(plan:string,execution:string)=>request<{items:{id:string;created_at:string;reviewer:string}[]}>('GET',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/acceptance`),
 acceptance:(id:string)=>request<import('../types/acceptance').Acceptance>('GET',`/acceptance/${encodeURIComponent(id)}`),
 acceptanceFileUrl:(id:string,format:string)=>`${import.meta.env.VITE_API_BASE_URL||'/api/v1'}/acceptance/${encodeURIComponent(id)}/files/${format}`,
 executionReviewVersions:(plan:string,execution:string)=>request<{model_name:string;read_timeout:number;sdk_retries:number;items:{paper_id:number;title:string;analysis_id:string;claim_count:number;selected_review_id?:string;reviews:import('../types/claim-review').ClaimReviewSummary[]}[]}>('GET',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/review-versions`),
 startExecutionReview:(plan:string,execution:string,body:{analysis_id:string;resume_review_id?:string})=>request<{task_id:string;review_id:string;reused:boolean}>('POST',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/review-versions`,body),
 linkExecutionReviews:(plan:string,execution:string,body:{review_ids:string[];research_questions:string[]})=>request<{execution_id:string;task_id:string;review_selection_id:string}>('POST',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/review-links`,body),
 supplementReadings:(id:string)=>request<{remaining_slots:number;items:{candidate_id:string;title:string;screening:{decision:string}|null;analyses:{paper_id:number;analysis_id:string;scope:string;selected_chunks:number;total_chunks:number}[]}[]}>('GET',`/supplement-search/${encodeURIComponent(id)}/readings`),
 adoptSupplementReadings:(id:string,body:{readings:{candidate_id:string;analysis_id:string}[];reason:string})=>request<{execution_id:string;task_id:string;reading_selection_id:string}>('POST',`/supplement-search/${encodeURIComponent(id)}/readings`,body),
 startSupplementSearch:(id:string,body:Record<string,unknown>)=>request<{task_id:string;request_id:string}>('POST',`/coverage/${encodeURIComponent(id)}/supplement-search`,body),
 supplementSearchHistory:(id:string)=>request<{items:{task:TaskInfo;request_id:string;budget:{calls_used:number;max_calls:number}|null}[]}>('GET',`/coverage/${encodeURIComponent(id)}/supplement-search`),
 supplementSearch:(id:string)=>request<{run:import('../types/research-search').ResearchSearchRun|null}>('GET',`/supplement-search/${encodeURIComponent(id)}`),
 resumeSupplementSearch:(id:string)=>request<{task_id:string;request_id:string}>('POST',`/supplement-search/${encodeURIComponent(id)}/resume`,{}),
 rereadPreview:(id:string,body:{question_id:string;suggestion_index:number;paper_id:number;locator:string})=>request<import('../types/reread').RereadPreview>('POST',`/coverage/${encodeURIComponent(id)}/reread-preview`,body),
 startReread:(body:{preview_id:string;evidence_ids:string[];max_calls:number;total_seconds:number})=>request<{task_id:string;request_id:string}>('POST','/rereads',body),
 resumeReread:(id:string)=>request<{task_id:string;request_id:string}>('POST',`/rereads/${encodeURIComponent(id)}/resume`,{}),
 rereadHistory:(id:string)=>request<{items:import('../types/reread').RereadTask[]}>('GET',`/coverage/${encodeURIComponent(id)}/rereads`),
 recheckReread:(id:string)=>request<{task_id:string;execution_id:string;plan_id:string}>('POST',`/rereads/${encodeURIComponent(id)}/recheck`,{}),
 startCoverage:(plan:string,execution:string,body:{research_questions?:string[];resume_request_id?:string})=>request<{task_id:string;request_id:string;reused:boolean}>('POST',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/coverage`,body),
 coverageTasks:(plan:string,execution:string)=>request<{items:import('../types/coverage').CoverageTask[]}>('GET',`/agent/plans/${encodeURIComponent(plan)}/executions/${encodeURIComponent(execution)}/coverage`),
 coverageResult:(id:string)=>request<import('../types/coverage').CoverageResult>('GET',`/coverage/${encodeURIComponent(id)}`),
 coverageFileUrl:(id:string,format:string)=>`${import.meta.env.VITE_API_BASE_URL||'/api/v1'}/coverage/${encodeURIComponent(id)}/files/${format}`,
 reviewFileUrl:(id:string,format:string)=>`${import.meta.env.VITE_API_BASE_URL||'/api/v1'}/reviews/${encodeURIComponent(id)}/files/${format}`,
}
