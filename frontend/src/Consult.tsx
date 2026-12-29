import { useEffect, useRef, useState } from 'react'
import { ArrowUp, ArrowUpRight, BriefcaseBusiness, House, Landmark, ListPlus, Scale } from 'lucide-react'
import type { Work } from './workspace'
import { formatFact } from './facts'
import type { Fields, Interrupt } from './types/protocol'

const examples = [
  {icon:BriefcaseBusiness,label:'劳动争议',text:'公司突然辞退我，经济补偿金怎么算？'},
  {icon:House,label:'房屋租赁',text:'租房期间，房屋维修责任有什么规定？'},
  {icon:Landmark,label:'民间借贷',text:'借款年利率 24% 是否合法？'},
]

function Emblem(){
  return <svg viewBox="0 0 260 110" className="emblem" aria-hidden="true" fill="none">
    <g stroke="#bddbd2" strokeWidth="1">
      <circle cx="130" cy="64" r="50" fill="#f0f8f4" stroke="none"/>
      <path d="M55 96H205M29 101H90m80 0h61M89 60a41 41 0 0 1 82 0" strokeDasharray="2 3"/>
      <path d="M83 91Q55 90 53 61q14 7 19 21M71 86q-14 0-23-9 12-1 23 9m6 3q-12-16-5-26 7 10 5 26M177 91q28-1 30-30-14 7-19 21m1 4q14 0 23-9-12-1-23 9m-6 3q12-16 5-26-7 10-5 26" fill="#d9eee4"/>
    </g>
    <path d="M130 19 81 41v4h98v-4zM88 87h84v5H88zm-5 6h94v5H83z" fill="#f8faf7" stroke="#226858" strokeWidth="2" strokeLinejoin="round"/>
    <path d="M94 40h72L130 25Z" fill="#216957"/>
    {[96,116,137,157].map(x=><g key={x} stroke="#216957" strokeWidth="1.6">
      <path d={'M'+x+' 50v33h7V50Z'} fill="white"/><path d={'M'+(x-2)+' 48h11m-11 37h11m-5-33v29'}/>
    </g>)}
    <path d="M68 97h124M81 101h98" stroke="#226858" strokeLinecap="round"/>
    <circle cx="130" cy="34" r="3.2" fill="#e8c68d"/>
    <path fill="#d5aa60" d="m190 26 2 6 6 2-6 2-2 6-2-6-6-2 6-2zM69 36l1.6 4.4L75 42l-4.4 1.6L69 48l-1.6-4.4L63 42l4.4-1.6z"/>
  </svg>
}

function Welcome({ask}:{ask:(text:string)=>void}){
  return <div className="welcome">
    <Emblem/>
    <h1>有什么法律问题想咨询？</h1>
    <p>描述你的情况，我会帮你梳理案情、查找依据，并给出行动建议。</p>
    <div className="examples">
      {examples.map(({icon:Icon,label,text})=><button key={label} onClick={()=>ask(text)}>
        <span className="example-icon"><Icon size={20}/></span>
        <ArrowUpRight className="corner" size={17}/>
        <strong>{label}</strong><span>{text}</span>
      </button>)}
    </div>
  </div>
}

function Answer({text}:{text:string}){
  return <div className="answer">{text.split('\n').map((raw,i)=>{
    const line=formatFact(raw)
    if(/^(大前提|小前提|结论与行动建议)$/.test(line)) return <h3 key={i}>{line}</h3>
    const parts=line.match(/^(大前提|小前提|结论与行动建议|合计)[：= ]+(.*)$/)
    if(parts) return <p key={i}><strong>{parts[1]}　</strong>{parts[2]}</p>
    const label=line.trim().match(/^#{1,5}\s+(.+)$|^\*\*([^*]+)\*\*$/)
    if(label)return <h3 key={i}>{(label[1] || label[2]).replaceAll('**','')}</h3>
    return line && <p key={i}>{line.split('**').map((piece,j)=>j%2?<b key={j}>{piece}</b>:piece)}</p>
  })}</div>
}

function FollowUp({pending,send,busy}:{pending:Extract<Interrupt,{task_type:'consult'}>;send:Work['send'];busy:boolean}){
  const [inputs,set]=useState<Record<string,string>>({})
  const slots=Object.entries(pending.questions)
  const values:Fields={}
  for(const [key] of slots){
    const input=inputs[key]?.trim()
    if(!input)continue
    if(key==='has_written_contract')values[key]=input==='是'
    else if(/^(work_months|borrow_days|avg_monthly_salary|monthly_rent|deposit|principal_promised|pre_deducted_fee|lpr_1y|agreed_annual_rate)$/.test(key) && /^\d+(\.\d+)?$/.test(input))values[key]=Number(input)
    else values[key]=input
  }
  return <form className="follow" onSubmit={e=>{
    e.preventDefault()
    send(values,slots.filter(([key])=>key in values).map(([key,q])=>q+' '+inputs[key]).join('\n'))
  }}>
    <h3><ListPlus size={19}/>补充案情</h3><p>{pending.prompt}</p>
    {slots.map(([key,q])=><label key={key}>{q}
      {key==='has_written_contract'?<select aria-label={q} value={inputs[key]||''} onChange={e=>set({...inputs,[key]:e.target.value})}>
        <option value="">请选择</option><option>是</option><option>否</option></select>:
        <input aria-label={q} placeholder={key==='work_months'?'例如 36（个月）':key.includes('rate')||key==='lpr_1y'?'例如 3.1% 或 0.031':'填写已确认的信息'} value={inputs[key]||''} onChange={e=>set({...inputs,[key]:e.target.value})}/>}</label>)}
    <div className="flex items-center gap-4"><button className="primary" disabled={busy||!Object.keys(values).length}>提交补充</button>
    <button className="text-action" type="button" disabled={busy} onClick={()=>send({no_more_info:true},'无更多信息')}>无更多信息</button></div>
  </form>
}

export function Consult({work}:{work:Work}){
  const {room:{turns,consult:{pending,status}},send,busy}=work
  const [text,setText]=useState('')
  const list=useRef<HTMLDivElement>(null)
  const sticky=useRef(true)
  useEffect(()=>{
    const el=list.current
    if(!el || !sticky.current)return
    if(pending)el.querySelector('.follow')?.scrollIntoView({block:'start'})
    else el.scrollTop=el.scrollHeight
  },[turns,pending])
  function ask(value:string){
    if(busy || !value.trim())return
    sticky.current=true
    send(value.trim())
    setText('')
  }
  return <>
    <div className="conversation scroll" ref={list} onScroll={e=>{
      const el=e.currentTarget
      sticky.current=el.scrollHeight-el.scrollTop-el.clientHeight<90
    }}>
      {!turns.length && !pending && !busy && <Welcome ask={ask}/>}
      {turns.map((turn,i)=><div key={i} className="turn">
        {turn.question && <div className="bubble">{turn.question}</div>}
        {(turn.answer || (i===turns.length-1 && status==='running')) && <>
          <div className="speaker"><Scale size={17}/>律盾智审</div>
          {turn.answer?<Answer text={turn.answer}/>:<p className="muted animate-pulse">正在分析案情…</p>}
        </>}
      </div>)}
      {pending?.task_type==='consult' && <FollowUp key={pending.interrupt_id} pending={pending} send={(v,d)=>{sticky.current=true;send(v,d)}} busy={busy}/>}
    </div>
    <div className="compose-area">
      <form className="composer" onSubmit={e=>{e.preventDefault();ask(text)}}>
        <textarea aria-label="咨询内容" placeholder={pending?'也可以在这里直接回复追问…':'请描述你的法律问题，如事情经过、时间和金额…'}
        value={text} rows={2} onChange={e=>setText(e.target.value)}
        onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing){e.preventDefault();ask(text)}}}/>
        <div className="flex items-center justify-between gap-2">
          <span className="hint">Enter 发送　Shift + Enter 换行</span>
          <button className="primary send" disabled={busy||!text.trim()}>{busy?'处理中':'发送'}<ArrowUp size={17}/></button>
        </div>
      </form>
    </div>
  </>
}
