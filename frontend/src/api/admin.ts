import { checked, parseSSE } from './client.ts'
import type { LegalCitation, SSETraceEvent } from '../types/protocol.ts'

export interface KBDocument {
  doc_id:string
  title:string
  filename:string
  format:string
  chunk_count:number
  avg_chunk_chars:number
  created_at:string
  chunk_strategy:'sliding_window'|'legal_article'
  validity_status:LegalCitation['validity_status']
}
export interface Chunk extends Pick<LegalCitation,'chunk_id'|'parent_context'|'content'|'article_no'> {
  char_count:number
}
type NodeEvent = Extract<SSETraceEvent,{event_type:'node_start'|'node_end'}>
type IngestEvent = NodeEvent | Extract<SSETraceEvent,{event_type:'error'}>
  | {event_type:'done';payload:KBDocument & {task_type:'ingest'}}

async function request(token:string,path:string,options:RequestInit={}) {
  return checked(await fetch('/api/admin/'+path,{
    ...options, headers:{'X-Admin-Token':token}, cache:'no-store', redirect:'error',
  }))
}

export async function verify(token:string,signal?:AbortSignal) {
  const res=await request(token,'auth/verify',{method:'POST',signal})
  if (!(await res.json()).verified) throw new Error('管理员认证失败')
}

export async function documents(token:string,signal?:AbortSignal):Promise<KBDocument[]> {
  return (await request(token,'kb/documents',{signal})).json()
}

export async function chunks(token:string,id:string):Promise<Chunk[]> {
  return (await request(token,'kb/documents/'+encodeURIComponent(id)+'/chunks')).json()
}

export async function remove(token:string,id:string) {
  await request(token,'kb/documents/'+encodeURIComponent(id),{method:'DELETE'})
}

export async function ingest(token:string,body:FormData,receive:(event:NodeEvent)=>void) {
  const res=await request(token,'kb/ingest/stream',{method:'POST',body})
  if (!res.body || !res.headers.get('content-type')?.includes('text/event-stream')) {
    throw new Error('未收到入库事件流，请检查 API 代理。')
  }
  for await (const frame of parseSSE<IngestEvent>(res.body)) {
    if (frame.event_type==='error') throw new Error(frame.payload.message)
    if (frame.event_type==='done') {
      if (frame.payload.task_type!=='ingest' || !frame.payload.doc_id) break
      return frame.payload
    }
    if (frame.event_type==='node_start' || frame.event_type==='node_end') receive(frame)
  }
  throw new Error('连接中断，请刷新文档列表确认入库结果。')
}
