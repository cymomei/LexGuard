import type {
  AgentResumeRequest, ConsultRequest, ContractStreamRequest, HealthResponse,
  SSETraceEvent, ThreadState, UploadedContract,
} from '../types/protocol.ts'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export async function checked(response: Response) {
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new ApiError(response.status, typeof body?.detail === 'string'
      ? body.detail : '请求失败（HTTP ' + response.status + '），请检查服务状态或输入。')
  }
  return response
}

export async function health(signal: AbortSignal): Promise<HealthResponse> {
  const response = await fetch('/api/health', {signal})
  if (response.status !== 503) await checked(response)
  const data = await response.json()
  if (typeof data.mock_external_services !== 'boolean') throw new Error('服务状态未知')
  return data
}

export async function snapshot(thread: string, signal: AbortSignal): Promise<ThreadState> {
  const res = await checked(await fetch('/api/threads/' + encodeURIComponent(thread) + '/state', {signal}))
  return res.json()
}

export async function upload(thread: string, file: File, signal: AbortSignal): Promise<UploadedContract> {
  const body = new FormData()
  body.set('thread_id', thread)
  body.set('file', file)
  const res = await checked(await fetch('/api/contract/upload', {method:'POST', body, signal}))
  return res.json()
}

const kinds = new Set(['node_start','node_end','hitl_interrupt','answer_token','citations','clause_risk','done','error'])

// Keep incomplete UTF-8 sequences in the decoder and incomplete lines in the buffer.
export async function* parseSSE<T = SSETraceEvent>(stream: ReadableStream<Uint8Array>): AsyncGenerator<T> {
  const reader = stream.getReader()
  const decoder = new TextDecoder('utf-8', {fatal: true})
  let buffer = '', eventName = ''
  let data: string[] = []
  function dispatch() {
    const name = eventName
    eventName = ''
    if (!data.length) return
    const raw = data.join('\n')
    data = []
    const frame: SSETraceEvent = JSON.parse(raw)
    if (!kinds.has(frame?.event_type) || (name && name !== frame.event_type) ||
        !frame.payload || typeof frame.payload !== 'object') {
      throw new Error('无法识别的服务端事件，请重新读取会话。')
    }
    return frame as T
  }
  try {
    while (true) {
      const {value, done} = await reader.read()
      buffer += decoder.decode(value, {stream: !done})
      if (done) buffer += '\n\n'
      let start = 0
      for (let i = 0; i < buffer.length; i++) {
        if (buffer[i] !== '\n' && buffer[i] !== '\r') continue
        if (buffer[i] === '\r' && i === buffer.length - 1 && !done) break
        const line = buffer.slice(start, i)
        if (buffer[i] === '\r' && buffer[i+1] === '\n') i++
        start = i + 1
        if (!line) {
          const frame = dispatch()
          if (frame) yield frame
        } else if (!line.startsWith(':')) {
          const colon = line.indexOf(':')
          const field = colon < 0 ? line : line.slice(0, colon)
          const text = colon < 0 ? '' : line.slice(colon+1).replace(/^ /, '')
          if (field === 'event') eventName = text
          if (field === 'data') data.push(text)
        }
      }
      buffer = buffer.slice(start)
      if (done) break
    }
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

type Request = ConsultRequest | AgentResumeRequest | ContractStreamRequest
export async function postStream(body: Request, signal: AbortSignal, receive: (frame: SSETraceEvent) => void) {
  const path = 'message' in body ? 'consult/stream' : 'resume_value' in body ? 'agent/resume' : 'contract/review/stream'
  const response = await checked(await fetch('/api/' + path, {
    method:'POST', body: JSON.stringify(body), signal,
    headers:{'Content-Type':'application/json', Accept:'text/event-stream'},
  }))
  if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
    throw new Error('未收到事件流，请检查 API 代理。')
  }
  for await (const event of parseSSE(response.body)) {
    signal.throwIfAborted()
    if (event.event_type === 'error') throw new Error(event.payload.message)
    receive(event)
    if (event.event_type === 'done' || event.event_type === 'hitl_interrupt') return
  }
  throw new Error('连接提前中断，请重新读取会话。')
}
