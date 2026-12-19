/** @OnlyCurrentDoc */

const SHEET_ID = PropertiesService.getScriptProperties().getProperty('SHEET_ID')
const HOUR = 3600000
const LOCAL = 8 * HOUR
const DAY = 24 * HOUR
const FIELDS = ['Start_CST','Platform','Account_USD','Estimated_USD','Tokens','Requests','Errors','Input_quota','Output_tokens','Other_IP_requests','Alerts','Coverage','Observed_CST']
const FLAGS = ['not_authorized','missing_interval','http_401','http_403','http_429','ip_partial','ip_unavailable','requests_unconfirmed','output_unconfirmed','quota_input_unconfirmed','tokens_unconfirmed','unpriced','preview_rate_assumed','pro_preview_short_rate_assumed','transport','invalid_response','unaligned','truncated','partial','missing_type','bad_amount']
function checkRecipient_(){
  if(!SHEET_ID||!FOX_TO||!(/^[a-z0-9._%+-]+@foxmail[.]com$/i).test(FOX_TO))throw Error('请检查绑定表与唯一 Foxmail 地址')
}
function local_(t) { return new Date(t+LOCAL).toISOString().slice(0,16).replace('T',' ') }
function stamp_(raw) {
  if (typeof raw!=='string'||!/^20\d\d-\d\d-\d\d \d\d:\d\d$/.test(raw)) return NaN
  const t=Date.parse(raw.replace(' ','T')+':00+08:00')
  return Number.isFinite(t)&&local_(t)===raw?t:NaN
}
function numeric_(value,money) {
  if (value===''||value==null)return null
  if (typeof value!=='number'||value<0||value>1e13||!Number.isFinite(value)||(!money&&!Number.isSafeInteger(value))) throw Error('invalid_count')
  return value
}
function parse_(values,now) {
  if (!values.length||JSON.stringify(values[0])!==JSON.stringify(FIELDS))throw Error('schema_error')
  const rows=new Map()
  for (const row of values.slice(1)) {
    if (row.every(v=>v===''))continue
    const t=stamp_(row[0]),platform=row[1],seen=stamp_(row[12])
    if (!['Gemini','Grok'].includes(platform)||!Number.isFinite(t)||t%HOUR!==0||!Number.isFinite(seen)||seen>now+300000||seen<t+HOUR)throw Error('invalid_period')
    const key=t+'_'+platform
    if (rows.has(key)&&rows.get(key).seen>=seen)continue
    const [usd,estimate,tokens,calls,errors,input,output,other]=row.slice(2,10).map((v,i)=>numeric_(v,i<2))
    const flags=String(row[11]||'').split(' | ').filter(Boolean).map(v=>FLAGS.includes(v)?v:'source_error')
    const alerts=[]
    if (usd>=2)alerts.push('费用')
    if (estimate>=2)alerts.push('估值')
    if (Math.max(tokens||0,input||0,output||0)>=1000000)alerts.push('Token')
    if (calls>=100)alerts.push('请求')
    if (errors>=15&&calls>0&&errors*10>=3*calls)alerts.push('错误')
    if (other>0)alerts.push('来源待核')
    if (flags.some(x=>/^(not_authorized|http_40[13])$/.test(x)))alerts.push('未授权')
    rows.set(key,{platform,t,seen,usd,estimate,tokens,calls,errors,input,output,other,flags,alerts})
  }
  return rows
}
// Beijing civil days. The live preview may stop before the end of day seven.
function weeklyUsd_(value){
  if(value==null)return '—'
  const cents=Math.round((value+Number.EPSILON*Math.max(1,value))*100)
  return '$'+count_(Math.floor(cents/100))+'.'+String(cents%100).padStart(2,'0')
}
function week_(rows,end,cut,calendar){
  const days=[]
  for(let i=7;i>0;i--)for(const platform of ['Gemini','Grok']){
    const start=end-i*DAY,expected=Math.min(24,Math.max(0,((cut||end)-start)/HOUR))
    const records=[],issues={},events=[]
    let hours=0,quiet=0,partial=0,stale=0
    const amount=platform==='Gemini'?'estimate':'usd'
    for(let h=0;h<expected;h++){
      const t=start+h*HOUR,r=rows.get(t+'_'+platform),fault=fault_(r)
      if(r)hours++
      if(fault){issues[fault]=(issues[fault]||0)+1;continue}
      if(r.seen<end+8*HOUR-(calendar?DAY:0))stale++
      records.push(r)
      const inactive=platform==='Gemini'&&r.calls==null&&r.input==null&&r.output==null&&r.tokens==null&&r.estimate==null&&['requests_unconfirmed','quota_input_unconfirmed','output_unconfirmed'].every(x=>r.flags.includes(x))
      if(inactive)quiet++
      else if(r[amount]==null||r.calls==null||r.flags.includes('unpriced')||r.tokens==null&&r.calls!==0||platform==='Gemini'&&(r.flags.includes('output_unconfirmed')||r.flags.includes('quota_input_unconfirmed')))partial++
      if(r.alerts.length)events.push({t,amount:r[amount],tokens:r.tokens,labels:r.alerts,other:r.other,calls:r.calls,errors:r.errors,limit:Math.max(r.tokens||0,r.input||0,r.output||0)})
    }
    const d={day:local_(start).slice(0,10),dow:'周'+'日一二三四五六'[new Date(start+LOCAL).getUTCDay()],platform,expected,hours,good:records.length,quiet,partial,stale,issues,events}
    for(const k of ['usd','estimate','tokens','calls','errors','other']){
      d[k]=total_(records,k)
      d[k+'_hours']=records.filter(r=>r[k]!=null).length
    }
    d.flags=[...new Set(records.flatMap(r=>r.flags))]
    d.amount=d[amount]
    d.amount_hours=d[amount+'_hours']
    d.abnormal=total_(events,'amount')
    d.missing=expected-d.good
    d.short=d.day.slice(5).replace('-','/')
    days.push(d)
  }
  return days
}
function weekGroup_(days,platform){
  const a=days.filter(d=>d.platform===platform),g={platform,days:a}
  for(const k of ['expected','good','hours','quiet','partial','stale','amount','tokens','calls','errors','other','amount_hours','tokens_hours','calls_hours','errors_hours','other_hours','abnormal'])g[k]=total_(a,k)
  g.events=a.flatMap(d=>d.events)
  g.latest=g.events.slice().sort((a,b)=>(b.amount||0)-(a.amount||0)||b.limit-a.limit)[0]
  g.flags=[...new Set(a.flatMap(d=>d.flags))]
  g.title=platform+(platform==='Grok'?' 用量费':' 估值')
  g.missing=g.expected-g.good
  g.full=g.good===g.expected&&g.partial===0&&g.quiet===0&&g.amount_hours===g.expected
  return g
}
function changeText_(g,base,k){
  if(g.expected!==base.expected||g[k+'_hours']!==g.expected||base[k+'_hours']!==base.expected||!g.expected)return '覆盖不足'
  if(k==='amount'&&(!g.full||!base.full||g.flags.filter(x=>x.includes('assumed')).sort().join()!==base.flags.filter(x=>x.includes('assumed')).sort().join()))return '口径不齐'
  if(!base[k])return g[k]?'上期为零':'持平'
  const pct=100*(g[k]-base[k])/base[k]
  return Math.abs(pct)<0.05?'持平':(pct>0?'+':'−')+Math.abs(pct).toFixed(1)+'%'
}
function trendText_(g,base){
  const f=k=>changeText_(g,base,k)
  return '较上周同期 · 金额 '+f('amount')+' / Token '+f('tokens')+' / 请求 '+f('calls')
}
function dayNote_(d){
  const notes=Object.entries(d.issues).map(([k,n])=>k+' '+n+'h')
  if(d.quiet)notes.push('未观测到活动 '+d.quiet+'h')
  if(d.partial)notes.push('指标缺项 '+d.partial+'h')
  if(d.events.length)notes.push([...new Set(d.events.flatMap(e=>e.labels))].join('、')+' · '+d.events.length+'h')
  if(d.flags.some(x=>x.startsWith('ip_')))notes.push('出口未核全')
  if(vnote_(d))notes.push(vnote_(d))
  return notes.join('，')||'—'
}

function reviewLines_(g){
  const lines=[]
  if(g.events.length)lines.push(g.platform+' · 异常 '+g.events.length+'h · '+weeklyUsd_(g.abnormal))
  if(g.other>0)lines.push(g.platform+' · 其他出口 '+count_(g.other)+' 次')
  if(g.missing)lines.push(g.platform+' · 缺失 '+g.missing+'h')
  return lines
}
function reportWeek_(rows,end,cut,extra,calendar){
  cut=cut||end
  if(end%DAY!==DAY-LOCAL||cut<=end-(calendar?7:1)*DAY||cut>end||cut%HOUR)throw Error('invalid_window')
  const days=week_(rows,end,cut,calendar),previous=week_(rows,end-7*DAY,cut-7*DAY,calendar)
  const groups=['Gemini','Grok'].map(p=>{
    const g=weekGroup_(days,p),base=weekGroup_(previous,p)
    g.trend=trendText_(g,base)
    return g
  })
  const preview=!!extra,period=days[0].day+' 至 '+days[13].day
  const holes=groups.some(g=>g.missing||g.partial||g.stale)
  const partial=groups.some(g=>!g.full||g.tokens_hours!==g.expected||g.calls_hours!==g.expected)||(!preview&&holes)
  const hasData=groups.some(g=>g.amount_hours||g.tokens_hours||g.calls_hours)
  const events=groups.flatMap(g=>g.events),hours=new Set(events.map(e=>e.t)).size
  const subtitle='截至 '+local_(cut).slice(5).replace('-','/')+' 北京时间'+(partial?' · 部分数据':'')
  const subject=subject_('哈基米bot周报 '+period)
  const review=groups.flatMap(reviewLines_)
  const foot='USD 含 Gemini 估值与 Grok 用量费。缺失项不计入合计。'
  return {extra:extra||[],days,groups,hasData,holes,partial,preview,period,subtitle,subject,review,foot,hours,cut}
}

function readUsage_(now) {
  const ss=SpreadsheetApp.getActiveSpreadsheet()
  if(!ss||ss.getId()!==SHEET_ID)throw Error('wrong_spreadsheet')
  const sheet=ss.getSheetByName('工作表1')
  if(!sheet||sheet.getSheetId()!==0)throw Error('wrong_tab')
  const range=sheet.getRange('A1:M769')
  if(range.getFormulas().some(row=>row.some(Boolean)))throw Error('unexpected_formula')
  return parse_(range.getValues(),now)
}
function subject_(title,urgent=false){
  return (urgent?'【哈基米bot｜紧急】':'【哈基米bot】')+title
}

const FOX_TO = PropertiesService.getScriptProperties().getProperty('FOX_TO')
function cash_(v) {return v==null?'—':'$'+Number(v).toFixed(2)}
function count_(v) {return v==null?'—':String(v).replace(/\B(?=(\d{3})+(?!\d))/g,',')}
function total_(rr,k){
  const vals=rr.map(r=>r[k]).filter(x=>typeof x==='number'&&isFinite(x))
  return vals.length?vals.reduce((a,b)=>a+b,0):null
}
function price_(r) {return r.platform==='Gemini'?'估值 '+cash_(r.estimate):'用量费 '+cash_(r.usd)}
function vnote_(r){
  const f=r.flags||[],s=[]
  if(f.includes('unpriced'))s.push('部分缺价')
  if(f.some(x=>x.includes('assumed')))s.push('参考价')
  return s.length?'（'+s.join('、')+'）':''
}
function foxMail_(subject,parts,html){
  const body=parts.join('\n')+'\n\n北京时间 · 仅统计官方账户用量。Gemini 估值 · Grok 用量费'
  const m={to:FOX_TO,name:'哈基米 · 官方账户',subject,body}
  if(html)m.htmlBody=html
  return m
}
function fault_(r){
  if(!r)return '缺行'
  const f=r.flags
  if(f.some(x=>/^(not_authorized|http_401|http_403)$/.test(x)))return '未授权'
  if(f.some(x=>!['requests_unconfirmed','output_unconfirmed','quota_input_unconfirmed','tokens_unconfirmed','unpriced','preview_rate_assumed','pro_preview_short_rate_assumed','ip_partial','ip_unavailable'].includes(x)))return '采集失败'
  return ''
}
function changes_(rows,hour,now,prev){
  const lines=[], outages=[], seen=Object.create(null)
  let urgent=false
  function issue(key,msg){
    outages.push(key)
    if(!(prev.outages||[]).includes(key))lines.push(msg)
  }
  if(!rows||!rows.size){
    issue('sheet','无法读取或校验官方汇总表，请检查云端采集与表格权限。')
    return {lines,urgent,outages:[...new Set(outages.concat(prev.outages||[]))],seen:prev.seen||{}}
  }
  for(const p of ['Grok','Gemini']){
    const rec=[1,2,3].map(i=>rows.get((hour-i*HOUR)+'_'+p))
    const latest=Math.max(...rec.map(r=>r?r.seen:0))
    const faults=rec.map(fault_)
    if(faults.includes('未授权'))issue(p+'auth',p+' 用量读取未获授权，请检查凭据与权限。')
    if(!latest||now-latest>90*60000||faults.includes('缺行'))issue(p+'gap',p+' 监控缺行或采集已超过 90 分钟。'+(latest?'最近采集 '+local_(latest):''))
    if(faults.filter(x=>x==='采集失败').length>=2)issue(p+'api',p+' 多个小时采集失败，请检查用量接口。')
    for(const r of rec){
      if(!r)continue
      const values={'估值':r.estimate,'费用':r.usd,'Token':Math.max(r.tokens||0,r.input||0,r.output||0),'请求':r.calls,'错误':r.errors,'来源待核':r.other}
      const fresh=[]
      for(const label of r.alerts){
        if(!(label in values))continue
        const k=p+r.t+label, v=values[label],old=(prev.seen||{})[k]
        if(old==null||v>=old*1.5){fresh.push(label);seen[k]=v}
        else seen[k]=old
      }
      if(!fresh.length)continue
      if(fresh.includes('Token'))urgent=true
      lines.push([p+' '+price_(r)+vnote_(r)+' · '+fresh.join('、'),local_(r.t)+' 至 '+local_(r.t+HOUR).slice(-5)+' ｜ '+count_(r.tokens)+' Token ｜ 请求 '+count_(r.calls)+' ｜ 错误 '+count_(r.errors)+(r.other>0?' ｜ 其他出口 '+count_(r.other)+' 次':'')].join('\n'))
    }
  }
  for(const k of Object.keys(prev.seen||{})){
    const m=k.match(/^(?:Gemini|Grok)(\d+)/)
    if(m&&Number(m[1])>=hour-3*HOUR&&seen[k]==null)seen[k]=prev.seen[k]
  }
  return {lines,urgent,outages,seen}
}
function alertMail_(now,{lines,urgent}){
  if(!lines.length)throw Error('empty_alert')
  return foxMail_(subject_('官方用量报警 '+local_(now)+' · '+lines.length+' 项需复核',urgent),lines)
}
function hourList_(d){
  return d.events.map(e=>local_(e.t).slice(-5)+' '+e.labels.join('、')+' '+weeklyUsd_(e.amount)+' / '+count_(e.tokens)+' Token'+(e.other?' / 其他出口 '+count_(e.other):'')).join('，')
}

function calendar_(rows,now,preview){
  const today=Math.floor((now+LOCAL)/DAY)*DAY-LOCAL
  const monday=today-(new Date(today+LOCAL).getUTCDay()+6)%7*DAY
  const end=monday+7*DAY
  const cut=Math.min(Math.floor(now/HOUR)*HOUR,Math.max(...Array.from(rows.values(),r=>r.t+HOUR)))
  if(cut<=monday||cut>end)return null
  const r=reportWeek_(rows,end,cut,preview?[]:undefined,true)
  r.cutText=local_(cut).slice(5).replace('-','/')
  r.subject=subject_((preview?'哈基米bot周报预览 ':'哈基米bot周报 ')+r.period+(r.partial?' · 部分数据':''))
  return r
}
function amounts_(r){
  const [a,b]=r.groups
  return a.days.map((d,i)=>{
    const x=b.days[i],all=[d,x]
    return {dow:d.dow,day:d.day,amount:total_(all,'amount'),tokens:total_(all,'tokens'),expected:d.expected,
      incomplete:all.some(y=>y.missing||y.partial||y.amount_hours<y.expected||y.tokens_hours<y.expected)}
  })
}

function weekCsv_(r){
  const cells=[['date_cst','platform','expected_hours','valid_rows','estimated_usd','account_usd','tokens','requests','errors','amount_hours','token_hours','request_hours','error_hours','other_requests','other_hours','notes','events_cst']]
  const usd=v=>v==null?'':weeklyUsd_(v).replace(/[$,]/g,'')
  for(const d of r.days)cells.push([d.day,d.platform,d.expected,d.good,usd(d.estimate),usd(d.usd),d.tokens,d.calls,d.errors,d.amount_hours,d.tokens_hours,d.calls_hours,d.errors_hours,d.other,d.other_hours,dayNote_(d),hourList_(d)])
  return '\uFEFF'+cells.map(row=>row.map(v=>'"'+String(v==null?'':v).replace(/"/g,'""')+'"').join(',')).join('\r\n')
}
function weekHtml_(r){
  const blue='#204fd4',aqua='#52bfe5',slate='#8297ba',dark='#132443',muted='#536784',red='#bb263d',amber='#984b04'
  const esc=x=>String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
  const table=(rows,style='')=>'<table width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%;'+style+'">'+rows+'</table>'
  const cell=(v,s='')=>'<td style="'+s+'">'+v+'</td>'
  const row=x=>'<tr>'+x+'</tr>'
  const line=(x,s='')=>'<div style="'+s+'">'+x+'</div>'
  const title=x=>line(x,'font-size:17px;font-weight:700;margin:0 0 10px')
  const block=(x,s='')=>line(x,'background:#fff;border-radius:16px;padding:16px;margin:12px 0;'+s)
  const num=(x,c=blue)=>line(x,'font-size:27px;font-size:clamp(21px,4vw,33px);font-weight:750;line-height:1.28;color:'+c+';margin:6px 0')
  const small='font-size:12px;line-height:1.65;color:'+muted+';'
  const link=(id,x,c)=>'<a href="#'+id+'" style="color:'+c+';text-decoration:none">'+x+'</a>'
  const [a,b]=r.groups
  const severe=d=>d.events.some(e=>e.other>0)||d.missing>0
  const marked=d=>d.events.length||d.missing
  const shade=d=>severe(d)?'#fff0f1':marked(d)?'#fff6e6':'#ffffff'
  const accent=d=>severe(d)?red:marked(d)?amber:dark
  const cards=r.groups.map((g,i)=>{
    const c=i&&severe(g)?red:i?'#314c78':blue
    return cell(line(g.title,'font-weight:650')+num(weeklyUsd_(g.amount),c)+line('<b>'+count_(g.tokens)+'</b> Token')+line('请求 '+count_(g.calls)+' · 错误 '+count_(g.errors),small)+line((g.full&&g.expected===168?'日均 '+weeklyUsd_(g.amount/7)+' · ':'')+'金额 '+g.amount_hours+'/'+g.expected+'h · Token '+g.tokens_hours+'/'+g.expected+'h',small),'width:49%;vertical-align:top;padding:13px;border-radius:14px;background:'+(i?(severe(g)?'#fff0f1':'#e9eef7'):'#e7efff')+';overflow-wrap:anywhere')
  }).join(cell('','width:2%'))
  let top=heading_(r)+block(matrix_(r),'padding:8px')+table(row(cards))
  const peak=Math.max(...r.days.map(d=>d.amount||0),0.000001)
  const tPeak=Math.max(...a.days.map((d,i)=>(d.tokens||0)+(b.days[i].tokens||0)),1)
  const bar=(v,max,h,c)=>!v?'':'<div style="width:100%;height:'+Math.max(1,Math.round(v/max*h))+'px;background:'+c+';font-size:1px;line-height:1px">&nbsp;</div>'
  const tiny=v=>v==null?'—':weeklyUsd_(v)
  const datum=(v,col)=>'<span style="color:'+col+';font-weight:650">'+v+'</span>'
  const chartRows=[[],[],[],[]]
  let mobile=''
  a.days.forEach((d,i)=>{
    const x=b.days[i],focus=severe(x)?x:severe(d)||marked(d)?d:x
    const style='text-align:center;vertical-align:bottom;width:14.28%;padding:5px 1px;background:'+shade(focus)+';'
    const anchor=(marked(focus)?'flag-':'day-')+d.day
    const day=link(anchor,d.short+' '+d.dow,accent(focus))
    const note=!d.expected?'—':severe(focus)?(focus.events.some(e=>e.other)?'出口待核':'采集缺口'):marked(focus)?'异常 '+new Set(d.events.concat(x.events).map(e=>e.t)).size+'h':'—'
    chartRows[0].push(cell(day,style+'padding-top:10px;border-radius:11px 11px 0 0'))
    const pair=datum(tiny(d.amount),blue)+'<br>'+datum(tiny(x.amount),'#405477')
    const columns=table(row(cell(bar(d.amount,peak,78,'#3a68ee'),'width:46%;vertical-align:bottom')+cell('','width:8%')+cell(bar(x.amount,peak,78,'#405477'),'width:46%;vertical-align:bottom')))
    chartRows[1].push(cell(pair+line(columns,'width:64%;margin:5px auto 0'),style+'border-bottom:1px solid #ccd7eb;padding-bottom:0'))
    const token=total_([d,x],'tokens')
    chartRows[2].push(cell('<b>'+count_(token)+'</b>'+line(bar(x.tokens,tPeak,65,slate)+bar(d.tokens,tPeak,65,aqua),'width:50%;margin:5px auto 0'),style+'border-bottom:1px solid #ccd7eb;padding:10px 0 0'))
    chartRows[3].push(cell(link(anchor,note,accent(focus)),style+'font-size:11px;border-radius:0 0 11px 11px;padding-bottom:10px'))
    const strip=(v,max,col)=>v?'<span style="display:inline-block;height:6px;width:'+Math.max(.3,Math.round(100*v/max))+'%;background:'+col+'"></span>':''
    mobile+=line('<b>'+day+'</b>　'+datum(tiny(d.amount),blue)+' / '+datum(tiny(x.amount),'#405477')+'　'+count_(token)+' Token'+line(strip(d.amount,peak,'#3a68ee')+'<br>'+strip(x.amount,peak,'#405477')+'<br>'+strip(d.tokens,tPeak,aqua)+strip(x.tokens,tPeak,slate),'line-height:10px')+link(anchor,note,accent(focus)),'background:'+shade(focus)+';margin:5px 0;padding:8px;font-size:12px')
  })
  const legend=[['#3a68ee','Gemini 估值'],['#405477','Grok 用量费'],[aqua,'Gemini Token'],[slate,'Grok Token']].map(v=>datum('■',v[0])+' '+v[1]).join('　')
  let chart=title('每日金额与用量')+line(legend,small+'margin-bottom:10px')
  chart+='<div class="wide">'+table(chartRows.map(t=>row(t.join(''))).join(''),'font-size:12px;table-layout:fixed')+'</div><div class="narrow" style="display:none">'+mobile+'</div>'
  const summary=[]
  for(const g of r.groups){
    const show=g.trend.replace('较上周同期 · ','').split(' / ').filter(x=>!(/覆盖不足|口径不齐|上期为零/.test(x)))
    if(show.length)summary.push(g.platform+' 环比 · '+show.join(' / '))
  }
  const notes=r.review.concat(summary)
  const detail=notes.length?block(notes.map(x=>line(esc(x),'padding:3px 0;color:'+(x.includes('环比')?muted:red))).join('')):''
  function record(d){
    if(!d.expected)return '<tr><td colspan="5" style="padding:8px;color:#536784">'+d.platform+' · —</td></tr>'
    const s='text-align:right;border-bottom:1px solid #e1e7f1;padding:7px 3px;'
    const vals=[d.platform,tiny(d.amount),count_(d.tokens),count_(d.calls),count_(d.errors)]
    return row(vals.map((v,i)=>cell(v,s+(i===0?'text-align:left;font-weight:650':i===1?'font-weight:700;color:'+blue:''))).join(''))+row('<td colspan="5" style="'+small+'padding:5px 3px;background:'+shade(d)+'">金额 '+d.amount_hours+'/'+d.expected+'h · Token '+d.tokens_hours+'/'+d.expected+'h'+(dayNote_(d)==='—'?'':' · '+esc(dayNote_(d)))+'</td>')
  }
  let dates=''
  a.days.forEach((d,i)=>{
    const x=b.days[i],anchor='flag-'+d.day
    const heading='<a id="day-'+d.day+'" name="day-'+d.day+'"></a><b>'+d.short+' '+d.dow+'</b>'
    const tableHead=row([heading,'USD','Token','请求','错误'].map((v,j)=>cell(v,'font-size:12px;padding:7px 3px;background:#f0f4fb;text-align:'+(j?'right':'left'))).join(''))
    dates+='<div id="'+anchor+'" style="margin:12px 0 0">'+table(tableHead+record(d)+record(x),'font-size:13px')+[d,x].filter(k=>k.events.length).map(k=>line(k.platform+' · '+esc(hourList_(k)),'font-size:12px;color:'+accent(k)+';padding:5px 0')).join('')+'</div>'
  })
  const css='<style>@media(max-width:620px){.wide{display:none!important}.narrow{display:block!important}.sheet{padding:8px!important}}</style>'
  return css+'<div class="sheet" style="margin:auto;max-width:860px;background:#f4f7fc;padding:18px;color:'+dark+';font:14px/1.55 -apple-system,BlinkMacSystemFont,PingFang SC,Arial,sans-serif;font-variant-numeric:tabular-nums">'+top+block(chart)+detail+block(title('每日明细')+dates)+line(esc(r.foot),small)+'</div>'
}
function brief_(r){
  const top=amounts_(r).filter(d=>d.amount>0).sort((x,y)=>y.amount-x.amount)[0]
  const peak=top?top.dow+'最高 '+weeklyUsd_(top.amount)+'，':''
  return peak+(r.hours?r.hours+' 个小时需复核':'未见异常')+'。'
}
function matrix_(r){
  const d=amounts_(r)
  const cells=(label,fn,c)=>'<tr><th style="text-align:left;padding:8px">'+label+'</th>'+d.map(x=>'<td style="text-align:right;padding:8px 5px;color:'+c+';white-space:nowrap">'+fn(x)+'</td>').join('')+'</tr>'
  return '<div style="overflow-x:auto"><table cellspacing="0" style="font-size:13px;width:100%;font-variant-numeric:tabular-nums">'+cells('指标',x=>x.dow,'#536784')+cells('USD',x=>weeklyUsd_(x.amount),'#204fd4')+cells('Token',x=>count_(x.tokens),'#132443')+'</table></div>'
}
function heading_(r){
  return '<h1 style="font-size:21px;margin:0">哈基米bot周报</h1><div style="font-size:12px;color:#536784">'+r.period+' · '+r.subtitle+'</div><p style="margin:12px 0;font-weight:650">'+brief_(r)+'</p>'
}
function weekText_(r){
  const [a,b]=r.groups,days=amounts_(r)
  return ['哈基米bot周报',r.period+' · '+r.subtitle,brief_(r),
    a.title+' '+weeklyUsd_(a.amount)+' / '+b.title+' '+weeklyUsd_(b.amount),
    ['指标',...days.map(d=>d.dow)].join(' | '),['USD',...days.map(d=>weeklyUsd_(d.amount))].join(' | '),
    ['Token',...days.map(d=>count_(d.tokens))].join(' | '),r.foot].join('\n')
}
function weekFile_(r){
  return '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'"><title>哈基米bot周报 · '+r.period+'</title></head><body style="margin:0;background:#f4f7fc">'+weekHtml_(r)+'</body></html>'
}
function foxWeek_(r){
  const name='hajimi-'+r.days[0].day
  return {to:FOX_TO,name:'哈基米bot',subject:r.subject,body:weekText_(r),htmlBody:weekHtml_(r),
    attachments:[Utilities.newBlob(weekFile_(r),'text/html',name+'.html'),Utilities.newBlob(weekCsv_(r),'text/csv',name+'.csv')]}
}
function schedule_(now,props,read,send){
  const date=new Date(now+LOCAL),slot=local_(now).slice(0,13),day=slot.slice(0,10)
  const hourly=date.getUTCMinutes()>=20&&props.getProperty('foxHour')!==slot
  const weekly=date.getUTCDay()===0&&date.getUTCHours()>=9&&props.getProperty('foxWeek')!==day
  if(!hourly&&!weekly)return
  let rows=null
  for(let i=0;i<2&&(!rows||!rows.size);i++)try{rows=read(now)}catch(e){rows=null}
  const failed=[]
  if(hourly)try{
    const prev=JSON.parse(props.getProperty('foxStateV1')||'{}')
    const x=changes_(rows,Math.floor(now/HOUR)*HOUR,now,prev)
    if(x.lines.length)send(alertMail_(now,x))
    props.setProperty('foxStateV1',JSON.stringify({outages:x.outages,seen:x.seen}))
    props.setProperty('foxHour',slot)
  }catch(e){failed.push('hourly')}
  if(weekly&&rows&&rows.size)try{
    const r=calendar_(rows,now,false)
    if(r&&r.hasData&&(!r.holes||date.getUTCHours()>=10)){
      send(foxWeek_(r))
      props.setProperty('foxWeek',day)
    }
  }catch(e){failed.push('weekly')}
  if(failed.length)throw Error('投递未完成 '+failed.join(','))
}
function usageTimer(){
  checkRecipient_()
  const lock=LockService.getScriptLock()
  if(!lock.tryLock(1000))return
  try{
    schedule_(Date.now(),PropertiesService.getScriptProperties(),readUsage_,m=>{
      if(m.to!==FOX_TO||m.cc||m.bcc)throw Error('invalid_recipient')
      MailApp.sendEmail(m)
    })
  }finally{lock.releaseLock()}
}
function scratch_(){
  const db=new Map()
  return {getProperty:k=>db.get(k),setProperty:(k,v)=>db.set(k,v)}
}
function verifyDelivery(){
  checkRecipient_()
  const now=Date.now(),rows=readUsage_(now)
  const active=ScriptApp.getProjectTriggers().filter(t=>t.getHandlerFunction()==='usageTimer')
  if(!rows.size||active.length!==1||!MailApp.getRemainingDailyQuota())throw Error('检查采集、额度与触发器')
  const end=Math.max(...Array.from(rows.values(),r=>r.t))+HOUR
  const db=scratch_(),out=[],props=PropertiesService.getScriptProperties()
  db.setProperty('foxStateV1',props.getProperty('foxStateV1'))
  const run=t=>schedule_(t,db,()=>rows,m=>out.push(m))
  db.setProperty('foxWeek',local_(end).slice(0,10))
  run(end+25*60000)
  const count=out.length
  run(end+25*60000)
  if(count>1||out.length!==count||out.some(m=>m.to!==FOX_TO))throw Error('投递去重失败')
  const prevDay=new Date(end-HOUR+LOCAL)
  const start=Math.floor((end-HOUR+LOCAL)/DAY)*DAY-LOCAL-(prevDay.getUTCDay()+6)%7*DAY
  const sunday=start+6*DAY+10*HOUR
  const reports=[],sim=scratch_()
  for(let i=0;i<2;i++)schedule_(sunday,sim,()=>rows,m=>reports.push(m))
  const w=reports[0]
  if(reports.length!==1||w.to!==FOX_TO||!w.subject.startsWith('【哈基米bot】哈基米bot周报')||w.attachments.length!==2||w.attachments[0].getContentType()!=='text/html'||!w.attachments[0].getDataAsString().includes('哈基米bot周报')||!w.body.includes('周一 | 周二 | 周三 | 周四 | 周五 | 周六 | 周日'))throw Error('周报校验失败')
  const cells=[FIELDS]
  for(const p of ['Grok','Gemini'])for(let i=1;i<=3;i++)cells.push([local_(end-i*HOUR),p,'','',0,17,0,'','','','','',local_(end)])
  function probe(n,c){
    cells[1][4]=n;cells[1][5]=c
    const t=changes_(parse_(cells,end),end,end,{})
    return t.lines.length?alertMail_(now,t):null
  }
  const high=probe(1000000,17),ordinary=probe(999999,100)
  if(probe(999999,17)||high.to!==FOX_TO||ordinary.to!==FOX_TO||!high.subject.startsWith('【哈基米bot｜紧急】')||!ordinary.subject.startsWith('【哈基米bot】'))throw Error('前缀校验失败')
  console.log('F12 静默校验通过。真实行 '+rows.size+'，截至 '+local_(end)+'，定时器 1，唯一收件 Foxmail，模拟巡检 '+count+'，模拟周报 1，HTML 与 CSV 各 1，重复 0，实发 0。')
}
function setupHajimi(){
  checkRecipient_()
  if(!readUsage_(Date.now()).size)throw Error('empty_sheet')
  const active=ScriptApp.getProjectTriggers().filter(t=>t.getHandlerFunction()==='usageTimer')
  if(active.length>1)throw Error('重复触发器')
  if(!active.length)ScriptApp.newTrigger('usageTimer').timeBased().everyMinutes(10).create()
}
