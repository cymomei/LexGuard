import { useEffect, useRef, useState } from 'react'
import * as api from './api/client'
import type {CaseProfile, ClauseRiskItem, ContractReport, Fields, Interrupt, LegalCitation, SSETraceEvent, Stance, Task, ThreadState, UploadedContract} from './types/protocol'

export interface Trace { name:string; ms?:number | null; status:string }
export interface Panel {
  steps:Trace[]
  cites:LegalCitation[]
  pending?:Interrupt
  status: 'idle'|'running'|'paused'|'done'|'error'
}
interface Turn { question:string; answer:string }
export interface Workspace {
  consult:Panel
  contract:Panel
  turns:Turn[]
  profile?:CaseProfile
  file?:UploadedContract
  contractID?:string
  items:ClauseRiskItem[]
  report?:ContractReport
}
interface Entry {id:string; mode:Task; updated:number}
const storageKey='lexguard.sessions.v1'
const panel=():Panel=>({steps:[],cites:[],status:'idle'})
const empty=():Workspace=>({consult:panel(),contract:panel(),turns:[],items:[]})
function readHistory():Entry[] {
  try {
    const list=JSON.parse(localStorage.getItem(storageKey) || '[]')
    return Array.isArray(list) ? list.filter(x=>typeof x?.id==='string' && ['consult','contract'].includes(x.mode) && Number.isFinite(x.updated)) : []
  } catch { return [] }
}
function fromItems(items:ClauseRiskItem[]) {
  return [...new Map(items.flatMap(x=>x.citations).map(c=>[c.chunk_id,c])).values()]
}
function answer(turns:Turn[],text:string,append=false) {
  const last=turns.at(-1) ?? {question:'',answer:''}
  return [...turns.slice(0,-1),{...last,answer:(append?last.answer:'')+text}]
}

export function restore(s:Workspace, snapshot:ThreadState):Workspace {
  const report=snapshot.contract_report ?? undefined
  const items=report?.risk_items ?? []
  const consult=snapshot.interrupts.find(i=>i.task_type==='consult')
  const contract=snapshot.interrupts.find(i=>i.task_type==='contract')
  return {...s,
    profile:snapshot.case_profile ?? undefined,
    turns:snapshot.final_answer ? answer(s.turns,snapshot.final_answer) : s.turns,
    report,items,contractID:snapshot.contract_id ?? undefined,
    consult:{...s.consult,pending:consult,cites:snapshot.citations,status:consult?'paused':snapshot.final_answer?'done':'idle'},
    contract:{...s.contract,pending:contract,cites:fromItems(items),status:contract?'paused':report?'done':'idle'},
  }
}
export function applyEvent(s:Workspace,mode:Task,event:SSETraceEvent):Workspace {
  const current=s[mode]
  const update=(patch:Partial<Panel>):Workspace=>({...s,[mode]:{...current,...patch}})
  const name=event.node_name
  switch(event.event_type){
    case 'node_start': return update({steps:[...current.steps,{name,status:'running'}]})
    case 'node_end': {
      const steps=[...current.steps]
      const at=steps.findLastIndex(x=>x.name===name && x.status==='running')
      steps[at<0?steps.length:at]={name,ms:event.duration_ms,status:event.payload.status}
      return {...update({steps}),profile:event.payload.case_profile ?? s.profile}
    }
    case 'hitl_interrupt':
      return {...update({pending:event.payload,status:'paused'}),profile:event.payload.task_type==='consult'?event.payload.case_profile:s.profile}
    case 'citations': return update({cites:event.payload.citations})
    case 'answer_token': return {...s,turns:answer(s.turns,event.payload.text,true)}
    case 'clause_risk': {
      const item=event.payload.item
      const items=[...s.items.filter(x=>x.clause_id!==item.clause_id),item]
      return {...update({cites:fromItems(items)}),items}
    }
    case 'done': {
      const data=event.payload
      if(data.task_type==='consult') return {...update({status:'done',cites:data.citations}),turns:answer(s.turns,data.final_answer),profile:data.case_profile}
      return {...update({status:'done',cites:fromItems(data.risk_items)}),report:data,items:data.risk_items}
    }
    case 'error':return update({status:'error'})
  }
}

export function useWorkspace(){
  const [history,setHistory]=useState(readHistory)
  const [id,setId]=useState(()=>history[0]?.id ?? crypto.randomUUID())
  const [mode,setMode]=useState<Task>(history[0]?.mode ?? 'consult')
  const [rooms,setRooms]=useState<Record<string,Workspace>>({})
  const [busy,setBusy]=useState(false)
  const [error,setError]=useState('')
  const active=useRef<AbortController | null>(null)
  const room=Object.hasOwn(rooms,id) ? rooms[id] : empty()

  function change(key:string,update:(s:Workspace)=>Workspace){
    setRooms(all=>({...all,[key]:update(Object.hasOwn(all,key)?all[key]:empty())}))
  }
  function remember(key:string,task:Task){
    const entry={id:key,mode:task,updated:Date.now()}
    setHistory(list=>[entry,...list.filter(x=>x.id!==key)].slice(0,30))
  }
  useEffect(()=>{
    try {localStorage.setItem(storageKey,JSON.stringify(history))} catch { /* 受限浏览器仅使用内存 */ }
  },[history])
  function cancel(){
    active.current?.abort()
    active.current=null
    setBusy(false)
    setError('')
  }
  async function run(work:(signal:AbortSignal)=>Promise<void>){
    if(active.current) return
    const c=new AbortController()
    active.current=c
    setBusy(true)
    setError('')
    try { await work(c.signal) }
    catch(e){
      if(c.signal.aborted)return
      setError(e instanceof api.ApiError && e.status===404 ? '会话不存在或已过期，请检查编号或新建会话。' :
        e instanceof TypeError ? '连接失败，请检查后端服务。' : e instanceof Error ? e.message : '请求失败')
    } finally {
      if(active.current===c){active.current=null;setBusy(false)}
    }
  }
  function open(key:string,task:Task){
    cancel()
    setId(key)
    setMode(task)
    void run(async signal=>{
      const state=await api.snapshot(key,signal)
      signal.throwIfAborted()
      change(key,s=>restore(s,state))
      const restoredMode = state.contract_id && !state.case_profile && !state.final_answer
        ? 'contract' : !state.contract_id ? 'consult' : task
      setMode(restoredMode)
      remember(key,restoredMode)
    })
  }
  useEffect(()=>{
    const latest=readHistory()[0]
    if(!latest) return ()=>active.current?.abort()
    const timer=window.setTimeout(()=>open(latest.id,latest.mode),0)
    return ()=>{
      window.clearTimeout(timer)
      active.current?.abort()
    }
  },[])
  function create(task=mode){
    cancel()
    setId(crypto.randomUUID())
    setMode(task)
  }
  function send(value:string|Fields,description?:string){
    const pending=room[mode].pending
    const body=pending ? {thread_id:id,task_type:mode,interrupt_id:pending.interrupt_id,resume_value:value} :
      mode==='consult' ? {thread_id:id,message:String(value)} :
        {thread_id:id,contract_id:room.contractID,party_stance:value ? value as Stance : undefined}
    void run(async signal=>{
      remember(id,mode)
      change(id,s=>({...s,[mode]:{...(pending?s[mode]:panel()),pending:undefined,status:'running'},
        turns:mode==='consult'?[...s.turns,{question:description??String(value),answer:''}]:s.turns}))
      try {
        await api.postStream(body,signal,e=>change(id,s=>applyEvent(s,mode,e)))
      } catch(e){
        change(id,s=>({...s,[mode]:{...s[mode],status:'error',pending,steps:s[mode].steps.map(step=>step.status==='running'?{...step,status:'error'}:step)}}))
        throw e
      }
    })
  }
  function upload(file:File){
    if(!/\.(docx|pdf)$/i.test(file.name) || !file.size || file.size>32*1024**2){
      setError('请选择非空的 DOCX 或文字版 PDF 文件，大小不超过 32 MB。')
      return
    }
    void run(async signal=>{
      const uploaded=await api.upload(id,file,signal)
      signal.throwIfAborted()
      remember(id,'contract')
      change(id,s=>({...s,file:uploaded,contractID:uploaded.contract_id,contract:{...s.contract,status:'paused'}}))
    })
  }
  return {id,mode,history,room,busy,error,open,create,send,upload,
    switchMode:(task:Task)=>{if(!busy){setMode(task);setError('');if(history.some(x=>x.id===id))remember(id,task)}},
    retry:()=>open(id,mode),dismiss:()=>setError('')}
}
export type Work = ReturnType<typeof useWorkspace>
