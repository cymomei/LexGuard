import test from 'node:test'
import assert from 'node:assert/strict'
import {verify,documents,chunks,remove,ingest} from '../src/api/admin.ts'

test('管理员请求仅通过请求头发送口令，multipart 上传可逐节点解析',async t=>{
  const calls=[]
  const body=new FormData()
  body.set('file',new File(['第一条 测试'],'a.txt'))
  t.mock.method(globalThis,'fetch',async (url,opts)=>{
    calls.push([opts.method??'GET',url])
    assert.equal(opts.headers['X-Admin-Token'],'test-only')
    if(url.endsWith('/stream')){
      assert.equal(opts.body,body)
      assert.equal(opts.headers['Content-Type'],undefined)
      const frames=[
        {event_type:'node_start',node_name:'parse_document',payload:{}},
        {event_type:'node_end',node_name:'parse_document',duration_ms:8,payload:{status:'completed'}},
        {event_type:'done',payload:{task_type:'ingest',doc_id:'id'}}
      ]
      return new Response(frames.map(frame=>'data: '+JSON.stringify(frame)+'\r\n\r\n').join(''),{headers:{'content-type':'text/event-stream'}})
    }
    return Response.json({verified:true})
  })
  const seen=[]
  await verify('test-only')
  const doc=await ingest('test-only',body,event=>seen.push(event.event_type))
  assert.deepEqual(seen,['node_start','node_end'])
  await documents('test-only')
  await chunks('test-only',doc.doc_id)
  await remove('test-only',doc.doc_id)
  assert.deepEqual(calls,[
    ['POST','/api/admin/auth/verify'],['POST','/api/admin/kb/ingest/stream'],
    ['GET','/api/admin/kb/documents'],['GET','/api/admin/kb/documents/id/chunks'],
    ['DELETE','/api/admin/kb/documents/id'],
  ])
})

test('管理员口令错误和入库失败均可显示',async t=>{
  t.mock.method(globalThis,'fetch',async url=>url.endsWith('/verify')
    ?Response.json({detail:'口令无效'},{status:401})
    :new Response('data: {"event_type":"error","payload":{"message":"写入失败"}}\n\n',{headers:{'content-type':'text/event-stream'}}))
  await assert.rejects(verify('bad'),{status:401,message:'口令无效'})
  await assert.rejects(ingest('test',new FormData(),()=>{}),/写入失败/)
})
