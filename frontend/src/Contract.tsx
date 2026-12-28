import { useState } from 'react'
import { Check, Copy, FileCheck2, FileUp, ShieldCheck, UploadCloud } from 'lucide-react'
import type { ClauseRiskItem, Risk, Stance } from './types/protocol'
import type { Work } from './workspace'

const labels:Record<Risk,string>={high:'高风险',medium:'中风险',low:'低风险',pass:'通过'}

export function CopyButton({value,label}:{value:string;label:string}){
  const [state,set]=useState('')
  async function copy(){
    try {
      await navigator.clipboard.writeText(value)
      set('已复制')
    }catch{set('请手动选择复制')}
    setTimeout(()=>set(''),2200)
  }
  return <button className="copy" title={label} aria-label={label} onClick={copy}>{state==='已复制'?<Check size={15}/>:<Copy size={15}/>}{state||label}</button>
}

function RiskCard({item}:{item:ClauseRiskItem}){
  const heading=item.clause_title.split('　').slice(0,2).join('　')
  return <article className={'risk '+item.risk_level}>
    <div className="row"><span className="level">{labels[item.risk_level]}</span><h3>{heading}</h3></div>
    {heading!==item.original_text && <blockquote>{item.original_text}</blockquote>}
    <p>{item.stance_impact}</p>
    {item.citation_verified && <div className="sources"><ShieldCheck size={15}/>已核验　{item.citations.map(c=>c.title+c.article_no).join('、')}</div>}
    {item.suggested_revision && <section>
      <div className="row justify-between"><b>修订示范条款</b><CopyButton value={item.suggested_revision} label="复制修订条款"/></div>
      <p>{item.suggested_revision}</p>
    </section>}
  </article>
}

export function Contract({work}:{work:Work}){
  const {room:{file,contractID,contract:{pending,status},items,report},busy,send,upload,create}=work
  const [stance,select]=useState<Stance>()
  const [filter,setFilter]=useState<Risk|'all'>('all')
  const [drag,setDrag]=useState(false)
  const parties=pending?.task_type==='contract'? pending:file
  if(!contractID && !parties) return <div className="scroll upload">
    <h1>上传需要审查的合同</h1>
    <p>识别合同主体后，选择你的立场，逐条查看风险与修订建议。</p>
    <label className={'dropzone '+(drag?'drag':'')} onDragOver={e=>{e.preventDefault();setDrag(true)}} onDragLeave={()=>setDrag(false)}
      onDrop={e=>{e.preventDefault();setDrag(false);if(e.dataTransfer.files[0]&&!busy)upload(e.dataTransfer.files[0])}}>
      <input className="sr-only" type="file" aria-label="上传合同" accept=".docx,.pdf" disabled={busy} onChange={e=>{
        const f=e.target.files?.[0]
        if(f)upload(f)
        e.target.value=''
      }}/>
      <UploadCloud size={43} strokeWidth={1.5}/>
      <strong>{busy?'正在读取合同…':'拖放文件至此，或点击上传'}</strong>
      <span>DOCX 或文字版 PDF · 最大 32 MB</span>
      <span className="primary"><FileUp size={17}/>选择合同</span>
    </label>
    <small>请先隐去与审查无关的个人信息。每个会话可上传一份合同。</small>
  </div>
  const waiting=!report && status!=='running' && (parties||pending)
  return <div className="scroll review">
    <div className="row justify-between flex-wrap gap-3">
      <h2><FileCheck2 size={20}/>{parties?.contract_type||report?.summary_markdown.split(' · ')[0].replace(/^## /,'')||'合同审查'}</h2>
      <button disabled={busy} className="text-action" onClick={()=>create('contract')}>新建合同会话</button>
    </div>
    {waiting && parties ? <>
      <p className="muted">{file?'已解析 '+file.total_clauses+' 条合同条款。':''}请选择需要保护的一方。</p>
      <div className="parties">{(['party_a','party_b'] as const).map(key=>
        <button key={key} aria-pressed={stance===key} onClick={()=>select(key)}>
          <span>{key==='party_a'?'甲方':'乙方'}　{key==='party_a'?parties.party_a_role:parties.party_b_role}</span>
          <strong>{key==='party_a'?parties.party_a_name||'未识别名称':parties.party_b_name||'未识别名称'}</strong>
        </button>)}</div>
      <button className="primary" disabled={!stance||busy} onClick={()=>stance&&send(stance)}>确认立场并开始审查</button>
    </> : <>
      {report ? <p className="muted">{report.stance==='party_a'?'甲方':report.stance==='party_b'?'乙方':'中立'}立场 · 共 {report.total_clauses} 条，已审查 {items.length} 条</p>:
        busy?<p className="muted animate-pulse">正在审查，已收到 {items.length} 条批注…</p>:
        <button className="text-action" onClick={()=>send('')}>继续审查</button>}
      {items.length>0 && <div className="filters">{(['all','high','medium','low','pass'] as const).map(k=>
        <button key={k} aria-pressed={filter===k} onClick={()=>setFilter(k)}>
          {k==='all'?'全部 '+items.length:labels[k]+' '+items.filter(x=>x.risk_level===k).length}
        </button>)}</div>}
      {items.filter(i=>filter==='all'||filter===i.risk_level).map(item=><RiskCard key={item.clause_id} item={item}/>)}
      {report && !items.some(i=>filter==='all'||filter===i.risk_level) && <p className="muted">当前没有对应的批注。</p>}
    </>}
  </div>
}
