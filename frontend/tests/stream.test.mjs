import test from 'node:test'
import assert from 'node:assert/strict'
import {parseSSE, postStream} from '../src/api/client.ts'

const encoder = new TextEncoder()
const token = {event_type:'answer_token', node_name:'node',duration_ms:null,payload:{text:'劳动合同\n第二行'}}
const done = {event_type:'done',node_name:'',duration_ms:null,payload:{task_type:'consult'}}
const wire = ': ping\r\n\r\nevent: answer_token\r\ndata: '+JSON.stringify(token).replace(',"payload"',',\r\ndata: "payload"')+
  '\r\n\r\nevent: done\ndata: '+JSON.stringify(done)

function stream(text, split) {
  const bytes = encoder.encode(text)
  return new ReadableStream({start(controller){
    if (split) for(const byte of bytes) controller.enqueue(Uint8Array.of(byte))
    else controller.enqueue(bytes)
    controller.close()
  }})
}

test('中文、CRLF、心跳与多行 data 在单字节分包和多帧同包时一致', async ()=>{
  for (const split of [false,true]){
    assert.deepEqual(await Array.fromAsync(parseSSE(stream(wire,split))),[token,done])
  }
})

test('事件名不一致或 JSON 破损会报错',async ()=>{
  await assert.rejects(Array.fromAsync(parseSSE(stream(wire.replace('event: done','event: node_start')))))
  await assert.rejects(Array.fromAsync(parseSSE(stream('data: {invalid}\n\n'))))
})

test('POST 流能分辨中断、服务错误和无终态断流', async t=>{
  const signal=new AbortController().signal
  const body={thread_id:'thread',message:'问题'}
  const receive=()=>{}
  const send=()=>postStream(body,signal,receive)
  let event={event_type:'hitl_interrupt',payload:{interrupt_id:'123'}}
  t.mock.method(globalThis,'fetch',async (url,opts)=>{
    assert.equal(url,'/api/consult/stream')
    assert.equal(opts.method,'POST')
    assert.deepEqual(JSON.parse(opts.body),body)
    return new Response(stream('data: '+JSON.stringify(event)+'\r\n\r\n',true),
      {headers:{'content-type':'text/event-stream'}})
  })
  await send()
  event={event_type:'error',payload:{message:'断点失效'}}
  await assert.rejects(send(),/断点失效/)
  event=token
  await assert.rejects(send(),/提前中断/)
})
