import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { Database, FileText, Layers, LockKeyhole, RefreshCw, Trash2, UploadCloud, X } from 'lucide-react'
import * as api from './api/admin'
import { ApiError } from './api/client'
import { TraceFrame } from './Trace'
import type { Panel, Trace } from './workspace'

export const tokenKey='lexguard.admin.token'
const formats='.pdf,.docx,.xlsx,.pptx,.txt,.html,.htm,.md'
const strategies={legal_article:'法规与案例',sliding_window:'语义滑窗'}
const message=(error:unknown)=>error instanceof Error?error.message:'请求失败，请重试'

interface AccessProps {
  token:string
  setToken:(value:string)=>void
  enter:()=>void
  logout:()=>void
  active:boolean
}

export function AdminAccess({token,setToken,enter,logout,active}:AccessProps){
  const dialog=useRef<HTMLDialogElement>(null)
  const [error,setError]=useState('')
  const [checking,setChecking]=useState(false)
  useEffect(()=>{
    const saved=sessionStorage.getItem(tokenKey)
    if(!saved) return
    const controller=new AbortController()
    api.verify(saved,controller.signal).then(()=>{
      if(!controller.signal.aborted)setToken(saved)
    }).catch(e=>{
      if(!controller.signal.aborted && e instanceof ApiError && e.status===401)sessionStorage.removeItem(tokenKey)
    })
    return ()=>controller.abort()
  },[setToken])
  async function login(e:FormEvent<HTMLFormElement>){
    e.preventDefault()
    const value=String(new FormData(e.currentTarget).get('token')??'').trim()
    setChecking(true)
    setError('')
    try {
      await api.verify(value,AbortSignal.timeout(12000))
      if(!dialog.current?.open)return
      sessionStorage.setItem(tokenKey,value)
      setToken(value)
      dialog.current.close()
      enter()
    }catch(err){setError(message(err))}
    finally{setChecking(false)}
  }
  return <>
    <button className="text-action kb-access" aria-pressed={active} onClick={()=>{
      if(token)enter()
      else {setError('');dialog.current?.showModal()}
    }}><LockKeyhole size={15}/>管理后台{token&&'（已认证）'}</button>
    {token&&<button className="text-action" onClick={logout}>退出管理</button>}
    <dialog ref={dialog} className="kb-dialog" aria-labelledby="kb-login"
      onClose={e=>e.currentTarget.querySelector('form')?.reset()}>
      <form onSubmit={login}>
        <div className="row justify-between"><h2 id="kb-login"><LockKeyhole size={18}/>管理员口令验证</h2>
          <button type="button" aria-label="关闭" onClick={()=>dialog.current?.close()}><X size={18}/></button></div>
        <p className="muted">通过验证后可管理知识库。口令仅保存在当前标签页。</p>
        <input autoFocus required type="password" name="token" aria-label="管理员口令" placeholder="输入管理员口令" autoComplete="off"/>
        {error&&<p role="alert" className="errorbar">{error}</p>}
        <button className="primary" disabled={checking}>{checking?'正在验证…':'进入管理后台'}</button>
      </form>
    </dialog>
  </>
}

export function AdminKB({token,logout}:Pick<AccessProps,'token'|'logout'>){
  const [file,setFile]=useState<File>()
  const [drag,setDrag]=useState(false)
  const [error,setError]=useState('')
  const [busy,setBusy]=useState(true)
  const [docs,setDocs]=useState<api.KBDocument[]>([])
  const [selected,select]=useState<api.KBDocument>()
  const [rows,setRows]=useState<api.Chunk[]>([])
  const [steps,setSteps]=useState<Trace[]>([])
  const [status,setStatus]=useState<Panel['status']>('idle')
  const [stats,setStats]=useState<Record<string,unknown>>({})
  const [last,setLast]=useState('')
  const preview=useRef<HTMLElement>(null)
  const mounted=useRef(false)

  const fail=useCallback((err:unknown)=>{
    if(!mounted.current)return
    if(err instanceof ApiError && err.status===401)logout()
    else setError(message(err))
  },[logout])
  useEffect(()=>{
    mounted.current=true
    const controller=new AbortController()
    api.documents(token,controller.signal).then(setDocs).catch(err=>{
      if(!controller.signal.aborted)fail(err)
    }).finally(()=>{if(!controller.signal.aborted)setBusy(false)})
    return ()=>{mounted.current=false;controller.abort()}
  },[token,fail])

  async function run(operation:()=>Promise<void>){
    setBusy(true)
    setError('')
    try{await operation()}catch(err){fail(err)}finally{setBusy(false)}
  }
  async function inspect(doc:api.KBDocument){
    const chunks=await api.chunks(token,doc.doc_id)
    setRows(chunks)
    select(doc)
    requestAnimationFrame(()=>preview.current?.scrollIntoView({block:'nearest'}))
  }
  function upload(event:FormEvent<HTMLFormElement>){
    event.preventDefault()
    if(!file)return
    const body=new FormData(event.currentTarget)
    body.set('file',file)
    if(!body.get('effective_date'))body.delete('effective_date')
    if(Number(body.get('chunk_overlap'))>=Number(body.get('chunk_size'))){
      setError('重叠字数必须小于切片大小')
      return
    }
    void run(async()=>{
      setSteps([])
      setStats({})
      setStatus('running')
      select(undefined)
      setLast('')
      const doc=await api.ingest(token,body,frame=>{
        const name=frame.node_name
        if(frame.event_type==='node_start')setSteps(old=>[...old,{name,status:'running'}])
        else {
          setSteps(old=>old.map(x=>x.name===name?{name,ms:frame.duration_ms,status:frame.payload.status}:x))
          setStats(old=>({...old,...frame.payload}))
        }
      }).catch(err=>{
        setStatus('error')
        setSteps(old=>old.map(x=>x.status==='running'?{...x,status:'error'}:x))
        throw err
      })
      if(!mounted.current)return
      setStatus('done')
      setLast(doc.doc_id)
      setDocs(old=>[doc,...old])
      setFile(undefined)
      await inspect(doc)
    })
  }
  function remove(doc:api.KBDocument){
    if(!window.confirm('确认删除《'+doc.title+'》的原件、台账和 '+doc.chunk_count+' 条向量？此操作无法撤销。'))return
    void run(async()=>{
      await api.remove(token,doc.doc_id)
      setDocs(old=>old.filter(x=>x.doc_id!==doc.doc_id))
      if(selected?.doc_id===doc.doc_id){select(undefined);setRows([])}
      if(last===doc.doc_id){setLast('');setStats({});setSteps([]);setStatus('idle')}
    })
  }
  function choose(value?:File){
    if(!value||busy)return
    const valid=formats.split(',').some(ext=>value.name.toLowerCase().endsWith(ext))
    const problem=!valid?'文件格式不支持':!value.size||value.size>32*1024**2?'文件不能为空且不能超过 32 MiB':''
    setError(problem)
    setFile(problem?undefined:value)
  }
  return <>
    <div className="panel bench kb">
      <div className="panel-title"><h2><Database size={19}/>知识库切片与入库</h2><span className="badge">管理员</span></div>
      {error&&<div className="errorbar" role="alert"><span>{error}</span><button aria-label="关闭提示" onClick={()=>setError('')}><X size={16}/></button></div>}
      <div className="scroll">
        <form onSubmit={upload}>
          <fieldset disabled={busy}>
            <label className={'dropzone '+(drag?'drag':'')} onDragOver={e=>{e.preventDefault();setDrag(true)}}
              onDragLeave={()=>setDrag(false)} onDrop={e=>{e.preventDefault();setDrag(false);choose(e.dataTransfer.files[0])}}>
              <input className="sr-only" type="file" accept={formats} onChange={e=>{choose(e.target.files?.[0]);e.target.value=''}}/>
              <UploadCloud size={26}/><strong>{file?.name??'拖入文件或点击选择'}</strong>
              <small>{formats.replaceAll(',',', ')} · 最大 32 MiB</small>
            </label>
            <div className="kb-fields">
              <label className="kb-title">文档标题<input name="title" placeholder={file?.name.replace(/\.[^.]+$/,'')||'默认使用文件名'}/></label>
              <label>文档类型<select name="doc_type"><option value="statute">法规条文</option><option value="guiding_case">指导案例</option></select></label>
              <label>效力状态<select name="validity_status"><option>现行有效</option><option>已修改</option><option>已废止</option></select></label>
              <label>生效日期<input type="date" name="effective_date"/></label>
              <label>切片模式<select name="chunk_strategy"><option value="auto">自动识别</option><option value="legal_article">法规与案例</option><option value="sliding_window">语义滑窗</option></select></label>
              <label>切片大小（字）<input name="chunk_size" type="number" required min={1} max={16384} defaultValue={800}/></label>
              <label>重叠字数<input name="chunk_overlap" type="number" required min={0} defaultValue={0}/></label>
            </div>
            <div className="row justify-between"><small>仅现行有效的内容参与默认检索</small>
              <button className="primary" disabled={!file}><Layers size={16}/>{status==='running'?'正在入库…':'切片并入库'}</button></div>
          </fieldset>
        </form>
        {selected&&<section ref={preview}>
          <h3><Layers size={17}/>{selected.doc_id===last?'本次入库完成':'切片明细'}<span className="badge">{rows.length} 片</span></h3>
          <p>{selected.title} · {strategies[selected.chunk_strategy]} · 平均 {selected.avg_chunk_chars} 字</p>
          <div className="kb-preview">{rows.map((row,i)=><details key={row.chunk_id}>
            <summary><b>{i+1}</b><span>{!row.content.startsWith(row.article_no)&&row.article_no+'　'}{row.content.slice(0,55)}</span><small>{row.char_count} 字</small></summary>
            <small>{row.parent_context} · {row.chunk_id}</small><p>{row.content}</p>
          </details>)}</div>
        </section>}
        <section>
          <h3><FileText size={17}/>已入库文档<span className="badge">{docs.length}</span>
            <button className="text-action ml-auto" disabled={busy} onClick={()=>run(async()=>{
              const list=await api.documents(token)
              setDocs(list)
              if(!list.some(doc=>doc.doc_id===selected?.doc_id))select(undefined)
            })}><RefreshCw size={14}/>刷新</button></h3>
          {!docs.length&&<p className="muted">{busy?'正在加载…':'尚无管理员上传的文档'}</p>}
          {docs.map(doc=><div className="kb-doc" key={doc.doc_id}>
            <button disabled={busy} onClick={()=>run(()=>inspect(doc))} aria-pressed={selected?.doc_id===doc.doc_id}>
              <strong>{doc.title} · {doc.chunk_count} 片</strong>
              <small>{doc.filename} · {doc.validity_status} · {strategies[doc.chunk_strategy]} · {new Date(doc.created_at).toLocaleString('zh-CN')}</small>
            </button>
            <button disabled={busy} onClick={()=>remove(doc)}><Trash2 size={15}/>删除</button>
          </div>)}
        </section>
      </div>
    </div>
    <TraceFrame steps={steps} status={status} preview={['解析文档与归档','生成知识切片','向量化与入库']}>
      <section><h3><Database size={17}/>本次入库统计</h3>
        {stats.format?<div className="facts">
          {Object.entries({format:'文档格式',total_chars:'解析字数',block_count:'解析块数',chunk_strategy:'切片模式',chunk_count:'切片总数',avg_chunk_chars:'平均字数',upsert_count:'向量条数'}).map(([key,label])=>
            stats[key]!=null&&<div key={key}><span>{label}</span>{key==='chunk_strategy'?strategies[stats[key] as keyof typeof strategies]:String(stats[key])}</div>)}
        </div>:<p className="placeholder">开始入库后，这里会显示解析字数、切片数量和向量写入结果。</p>}
      </section>
    </TraceFrame>
  </>
}
