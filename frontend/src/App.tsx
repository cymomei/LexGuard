import { useCallback, useEffect, useRef, useState } from 'react'
import { Activity, ChevronDown, FileSearch, History, MessageSquareText, Plus, RefreshCw, ShieldCheck, X } from 'lucide-react'
import { health } from './api/client'
import type { HealthResponse } from './types/protocol'
import { useWorkspace, type Work } from './workspace'
import { Consult } from './Consult'
import { Contract, CopyButton } from './Contract'
import { TracePanel } from './Trace'
import { AdminAccess, AdminKB, tokenKey } from './AdminKB'
import './App.css'

function Health(){
  const [info,set]=useState<HealthResponse|null>()
  useEffect(()=>{
    const abort=new AbortController()
    async function refresh(){
      try{set(await health(AbortSignal.any([abort.signal,AbortSignal.timeout(6500)])))}
      catch{if(!abort.signal.aborted)set(null)}
    }
    void refresh()
    const timer=setInterval(refresh,30000)
    return ()=>{clearInterval(timer);abort.abort()}
  },[])
  return <span className={'health '+(info?.status??'offline')} title={info?Object.entries(info.services).map(([name,val])=>name+' · '+val).join(' / '):'等待后端健康检查'}>
    <i/>{info?(info.status==='ok'?'服务在线':'服务降级'):info===null?'服务离线':'连接中'}
    {info&&<b>{info.mock_external_services?'MOCK':'LIVE'}</b>}
  </span>
}

function Sessions({work:w}:{work:Work}){
  const [input,set]=useState('')
  const ref=useRef<HTMLDetailsElement>(null)
  function close(){ref.current?.removeAttribute('open')}
  useEffect(()=>{
    function outside(e:Event){if(!ref.current?.contains(e.target as Node))close()}
    document.addEventListener('pointerdown',outside)
    return ()=>document.removeEventListener('pointerdown',outside)
  },[])
  return <details ref={ref} className="sessions" onKeyDown={e=>{if(e.key==='Escape')close()}}>
    <summary><History size={17}/><span>切换会话</span><ChevronDown size={14}/></summary>
    <div className="menu">
      <div className="row justify-between"><strong>当前会话</strong><CopyButton value={w.id} label="复制编号"/></div>
      <p>{w.id}</p>
      <form className="row" onSubmit={e=>{e.preventDefault();if(input.trim()){w.open(input.trim(),w.mode);close();set('')}}}>
        <input aria-label="会话编号" placeholder="输入会话编号" value={input} onChange={e=>set(e.target.value)}/>
        <button className="primary" disabled={!input.trim()}>恢复</button>
      </form>
      <strong>最近会话</strong>
      <div className="history">{w.history.map(x=><button key={x.id} aria-pressed={w.id===x.id} onClick={()=>{w.open(x.id,x.mode);close()}}>
        <span>{x.mode==='consult'?'咨询':'合同'} · {x.id.slice(0,8)}</span>
        <small>{new Date(x.updated).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'})}</small>
      </button>)}
      {!w.history.length&&<p>还没有保存的会话</p>}</div>
    </div>
  </details>
}

export default function App(){
  const w=useWorkspace()
  const [trace,show]=useState(false)
  const [admin,setAdmin]=useState(false)
  const [token,setToken]=useState('')
  const logout=useCallback(()=>{
    sessionStorage.removeItem(tokenKey)
    setToken('')
    setAdmin(false)
    show(false)
  },[])
  return <div className="app">
    <header><div className="shell">
      <div className="brand"><img src="/shield.svg" alt=""/>律盾智审<span>LexGuard</span></div>
      <Health/>
      <div className="actions">
        <AdminAccess token={token} setToken={setToken} active={admin}
          enter={()=>{setAdmin(true);show(false)}} logout={logout}/>
        {admin?<button className="primary" onClick={()=>{setAdmin(false);show(false)}}>返回工作台</button>:<>
        <Sessions work={w}/>
        <button className="primary" onClick={()=>{w.create();show(false)}}><Plus size={17}/>新建会话</button>
        </>}
      </div>
    </div></header>
    <main className={'shell '+(trace?'trace-open':'')}>
      <button className="mobile" onClick={()=>show(!trace)}><Activity size={16}/>{trace?(admin?'返回知识库':'返回工作台'):'查看白盒追踪'}</button>
      {admin?<AdminKB token={token} logout={logout}/>:<>
      <div className="panel bench">
        <div className="panel-title">
          <nav aria-label="业务模式">
            <button disabled={w.busy} aria-pressed={w.mode==='consult'} onClick={()=>w.switchMode('consult')}><MessageSquareText/>多轮法律咨询</button>
            <button disabled={w.busy} aria-pressed={w.mode==='contract'} onClick={()=>w.switchMode('contract')}><FileSearch/>合同合规智审</button>
          </nav>
          <span className="thread" title={w.id}>会话　{w.id.slice(0,8)}</span>
        </div>
        {w.error&&<div className="errorbar" role="alert"><span>{w.error}</span>
          {w.history.some(x=>x.id===w.id)&&<button onClick={w.retry}><RefreshCw size={14}/>读取会话</button>}
          <button onClick={w.dismiss} aria-label="关闭"><X size={16}/></button></div>}
        {w.mode==='consult'?<Consult key={w.id} work={w}/>:<Contract key={w.id} work={w}/>}
      </div>
      <TracePanel work={w}/>
      </>}
    </main>
    <footer><ShieldCheck size={14}/>内容由 AI 生成，仅供法律信息检索与合规参考，不构成正式法律意见。</footer>
  </div>
}
