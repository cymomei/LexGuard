import { Activity, BookOpenText, BrainCircuit, Check, ChevronDown, Clock3, ExternalLink, Pause, Route, X } from 'lucide-react'
import type { LegalCitation } from './types/protocol'
import type { ReactNode } from 'react'
import type { Panel, Work } from './workspace'
import { fields, formatFact } from './facts'

const names:Record<string,string>={
 parse_document:'解析文档与归档',chunk_document:'生成知识切片',embed_and_upsert:'向量化与入库',
 update_case_profile:'提取案情要素',ask_clarification:'补充关键事实',hybrid_retrieve_node:'混合检索与精排',
 grade_retrieval_confidence:'评估检索置信度',rewrite_query:'改写检索问题',safe_refusal_guard:'安全边界检查',
 generate_syllogism_answer:'生成法律意见',parse_and_detect_parties:'解析合同与主体',
 confirm_stance_hitl:'确认审查立场',triage_boilerplate_clauses:'初筛合同条款',
 parallel_clause_workers:'并行审查条款',verify_citations_reflector:'核验法律引用',compile_contract_report:'汇总审查报告',
}
const statuses={idle:'等待开始',running:'运行中',paused:'待确认',done:'已完成',error:'已中断'}
function Citation({cite:c}:{cite:LegalCitation}){
  const [context,url]=c.parent_context.split('\n来源：')
  const score=Math.round(c.rerank_score*100)
  return <details className="citation">
    <summary>
      <div className="row justify-between"><span className={c.validity_status==='现行有效'?'valid':'invalid'}>{c.validity_status}</span>
        <small>{c.doc_type==='statute'?'法条':'指导案例'} · {c.effective_date}</small><ChevronDown size={15}/></div>
      <strong>{c.title} {c.article_no}</strong>
      <div className="row score">相关度 <progress max="100" value={score} aria-label="重排相关度"/>{score}%</div>
    </summary>
    <p>{c.content}</p><small>{context}</small>
    {url && /^https?:\/\//.test(url) && <a href={url} target="_blank" rel="noreferrer">查看来源<ExternalLink size={13}/></a>}
  </details>
}

export function TraceFrame({steps,status,preview,children}:Pick<Panel,'steps'|'status'> & {preview:string[];children:ReactNode}){
  return <aside className="panel trace">
    <div className="panel-title"><h2><Activity size={19}/>白盒追踪</h2><span className={'status '+status}><i/>{statuses[status]}</span></div>
    <div className="scroll">
      <section>
        <h3><Route size={17}/>执行时间轴
          {steps.length>0 && <small className="ml-auto row"><Clock3 size={13}/>{steps.reduce((a,x)=>a+(x.ms??0),0)} ms</small>}
        </h3>
        <ol className="timeline">
          {steps.map((x,i)=><li key={i} className={x.status}>
            <i>{x.status==='completed'?<Check/>:x.status==='interrupted'?<Pause/>:x.status==='error'?<X/>:null}</i>
            <span title={x.name}>{names[x.name]||x.name}</span><small>{x.ms==null?(x.status==='error'?'已中断':'执行中'):x.ms+' ms'}</small>
          </li>)}
          {!steps.length && status==='idle' && preview.map((name,i)=><li className="planned" key={name}><i>{i+1}</i>{name}<small>待执行</small></li>)}
          {!steps.length && status!=='idle' && <p className="muted">{status==='paused'?'等待确认后继续执行':'当前快照未包含节点耗时'}</p>}
        </ol>
      </section>
      {children}
    </div>
  </aside>
}

export function TracePanel({work}:{work:Work}){
  const {mode,room}=work
  const {steps,status,cites}=room[mode]
  const p=room.profile
  const parties=room.contract.pending?.task_type==='contract'?room.contract.pending:room.file
  const preview=mode==='consult'?['提取案情要素','检索法律依据','生成法律意见']:['确认审查立场','审查合同条款','核验引用与汇总']
  return <TraceFrame steps={steps} status={status} preview={preview}>
      <section><h3><BrainCircuit size={18}/>{mode==='consult'?'案情工作记忆':'审查信息'}</h3>
        {mode==='consult' ? p ? <div className="facts">
          <b>{[p.dispute_category,p.user_role].filter(Boolean).join(' · ')||'一般咨询'}</b>
          {p.confirmed_facts.map((v,i)=><p key={i}>{formatFact(v)}</p>)}
          {Object.entries(p.key_numbers).map(([k,v])=><div key={k}><span>{fields[k]||k}</span>{typeof v==='boolean'?(v?'是':'否'):typeof v==='object'?JSON.stringify(v):String(v)}</div>)}
          {!!p.missing_critical_slots.length && <p>待补充　{p.missing_critical_slots.map(k=>fields[k]||k).join('、')}</p>}
        </div>:<p className="placeholder">咨询开始后，将在这里整理当事人身份、争议类型与关键事实。</p>
        :parties||room.report?<div className="facts">
          {parties&&<><p>甲方　{parties.party_a_name}</p><p>乙方　{parties.party_b_name}</p></>}
          {room.report&&<p>{room.report.summary_markdown.replace(/^## /,'')}</p>}
        </div>:<p className="placeholder">上传后将在这里展示合同主体和审查摘要。</p>}
      </section>
      <section><h3><BookOpenText size={17}/>法律依据<span className="badge">{cites.length}</span></h3>
        {cites.length?cites.map(c=><Citation key={c.chunk_id} cite={c}/>):<p className="placeholder">{status==='done'?'本次未返回可展示的法律依据。':'检索到的法条与指导案例将在这里显示。'}</p>}
      </section>
  </TraceFrame>
}
