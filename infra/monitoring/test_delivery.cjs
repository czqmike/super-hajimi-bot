const fs=require('node:fs'),vm=require('node:vm'),A=require('node:assert/strict')
const source=fs.readFileSync(__dirname+'/Code.gs','utf8')
const fox=['offline-fixture','foxmail.com'].join('@')
const H=3600000,M=60000,sat=Date.parse('2025-02-08T00:00:00+08:00'),sun=sat+24*H
let now,db,mail,failed,locked,active,values,below,formulas,reads,bad,release,tests=0
const config={FOX_TO:fox,SHEET_ID:'test-sheet'}
const store={getProperty:k=>config[k]??db.get(k),setProperty:(k,v)=>db.set(k,v)}
const sheet={getSheetId:()=>0,getRange:x=>({getFormulas:()=>[formulas],getValues(){reads++;if(bad-->0)throw Error('flaky');return values}})}
const ctx={Utilities:{newBlob:(value,type,name)=>({value,type,name,getContentType:()=>type,getDataAsString:()=>value})},Date:class extends Date{static now(){return now}},console,
  MailApp:{sendEmail:m=>{
    A(m.to===fox&&!m.cc&&!m.bcc)
    A(!JSON.stringify(m).includes('LEAK'))
    if(failed===m.to)throw Error('test')
    mail.push(m)
  },getRemainingDailyQuota:()=>90},
  SpreadsheetApp:{getActiveSpreadsheet:()=>({getId:()=>vm.runInContext('SHEET_ID',ctx),getSheetByName:n=>n==='工作表1'?sheet:null})},
  PropertiesService:{getScriptProperties:()=>store},
  ScriptApp:{getProjectTriggers:()=>Array.from({length:active},()=>({getHandlerFunction:()=>'usageTimer'}))},
  LockService:{getScriptLock:()=>({tryLock:()=>!locked,releaseLock(){release++}})}}
vm.createContext(ctx);vm.runInContext(source,ctx)
const local=ctx.local_,fields=Array.from(vm.runInContext('FIELDS',ctx))
function data(t){
 const hr=Math.floor(t/H)*H
 const v=[fields]
 for(let i=1;i<=192;i++)for(const p of ['Gemini','Grok']){
   const grok=p==='Grok'
   v.push([local(hr-i*H),p,grok?.014:'',grok?'':.0112,42,6,0,34,8,grok?0:'','LEAK','',local(Math.min(t,hr+10*M))])
 }
 return v
}
function reset(t=sat+20*H+23*M){
 now=t;db=new Map();mail=[];failed='';locked=false;active=1;formulas=[];bad=0;reads=release=0;values=data(now)
}
function row(p='Gemini',i=1){return values[(i-1)*2+(p==='Grok'?2:1)]}
function advance(){now+=H;values=data(now)}
const run=()=>ctx.usageTimer(),delivered=(n=1)=>{A.equal(mail.length,n);A(mail.every(m=>m.to===fox))}
function test(name,f){reset();f();console.log('OK',++tests,name)}
function partialMetrics(){
 Object.assign(row(),{3:'',4:'',5:17,7:'',8:'',11:'quota_input_unconfirmed | output_unconfirmed'})
 Object.assign(row('Gemini',2),{3:.20,4:85000});Object.assign(row('Gemini',3),{3:.10,4:90000})
 Object.assign(row('Grok'),{2:.05,4:50000})
 for(const i of [2,3])Object.assign(row('Grok',i),{2:0,4:0,5:0})
}
test('live verifier writes nothing, checks trigger count',()=>{ctx.verifyDelivery();delivered(0);A.equal(db.size,0);active=2;A.throws(ctx.verifyDelivery)})
test('normal hour silent + 10-minute calls skipped',()=>{run();run();delivered(0);A.equal(reads,1);A.equal(db.get('foxHour'),'2025-02-08 20')})
test('partial metrics with normal traffic stay silent',()=>{partialMetrics();run();run();delivered(0)})
test('Grok denied once, not repeated, alert returns only after recovery',()=>{
 reset(sat+18*H+22*M)
 const deny=()=>{for(let i=1;i<4;i++)Object.assign(row('Grok',i),{2:'',4:'',5:'',9:'',11:'not_authorized'})}
 deny();run();delivered();A(mail.every(m=>m.body.includes('未获授权')&&!m.body.includes('$0.00')));advance();deny();run();delivered()
 advance();run();delivered();advance();deny();run();delivered(2)
})
test('partial and pricing flags alone silent',()=>{for(const r of values.slice(1)){r[11]='requests_unconfirmed | quota_input_unconfirmed | output_unconfirmed | tokens_unconfirmed | unpriced | preview_rate_assumed | ip_partial';r.fill('',2,10)}run();delivered(0)})
test('missing tokens never hide a real threshold',()=>{partialMetrics();row()[5]=100;run();delivered();A(mail.every(m=>m.body.includes('请求 100')&&m.body.includes('估值 —')&&!m.body.includes('50,000')))})
test('all numeric boundaries and other egress',()=>{Object.assign(row(),{3:2,4:1000000,5:100,6:30});Object.assign(row('Grok'),{2:2,9:1});run();delivered();A(mail.every(m=>m.body.includes('估值、Token、请求、错误')&&m.body.includes('费用、来源待核')&&!m.body.includes('2025-02-08 18:00')))})
test('just below each threshold',()=>{Object.assign(row(),{3:1.99999,4:999999,5:99,6:29});Object.assign(row('Grok'),{2:1.9999,5:14,6:14});run();delivered(0)})
test('15/50 errors threshold inclusive',()=>{Object.assign(row(),{5:50,6:15});run();delivered()})
test('overlap muted and +50% from last notification',()=>{row()[3]=2;run();run();delivered();advance();row('Gemini',2)[3]=2.99;run();delivered();advance();row('Gemini',3)[3]=3;run();delivered(2)})
test('API failures two hours and stale source',()=>{row()[11]='transport';run();delivered(0);advance();row()[11]=row('Gemini',2)[11]='http_429';run();delivered();advance();now+=20*M;values.splice(1,2);for(const r of values.slice(1))r[12]=local(now-91*M);run();delivered(2);A(mail.slice(-1).every(m=>m.body.includes('90 分钟')))})
test('missing row',()=>{values.splice(3,1);run();delivered();A(mail.every(m=>m.body.includes('缺行')))})
test('transient read error recovers before any mail',()=>{bad=1;run();delivered(0);A.equal(reads,2)})
test('repeated read outage, no empty weekly mail, recovery then recurrence',()=>{reset(sun+9*H+22*M);bad=4;run();delivered();advance();run();delivered();run();delivered(2);advance();run();delivered(2);advance();formulas=['=LEAK'];run();delivered(3);A(mail.at(-1).body.includes('无法读取'))})
test('reject invalid counts and keep unknown fields private',()=>{row()[4]='=LEAK';run();delivered();A(mail.every(m=>m.body.includes('无法读取')))})
test('Sunday weekly only, correct dates, HTML and totals',()=>{reset(sun+9*H+2*M);run();run();delivered();const w=mail.find(m=>m.to===fox);A(w.subject.includes('2025-02-03 至 2025-02-09')&&w.htmlBody.includes('$2.14')&&w.htmlBody.includes('$1.71')&&w.htmlBody.includes('6,426'));now+=20*M;run();delivered()})
test('Sunday non-empty weekly and real alerts both delivered once',()=>{reset(sun+9*H+22*M);row()[5]=100;run();run();delivered(2);A.equal(mail.filter(m=>m.subject.includes('报警')).length,1)})
test('retry Foxmail',()=>{failed=fox;row()[5]=100;A.throws(run);A.equal(mail.length,0);A.equal(release,1);failed='';run();run();delivered()})
test('unrelated legacy slots do not suppress direct alerts',()=>{db.set('lastHour',local(now).slice(0,13));row()[5]=100;run();A.deepEqual(mail.map(m=>m.to),[fox])})
test('overlapping lock and outside window ignored',()=>{row()[5]=100;locked=true;run();delivered(0);locked=false;now-=10*M;run();delivered(0);A.equal(reads,0)})
test('Sunday no empty week then independent retry',()=>{reset(sun+9*H+2*M);const all=values;values=values.slice(0,1);run();delivered(0);values=all;failed=fox;A.throws(run);failed='';run();delivered()})
test('all weekly amounts unknown stay unknown',()=>{reset(sun+9*H+2*M);for(const r of values.slice(1)){r.fill('',2,10);r[11]='tokens_unconfirmed'}run();delivered(0);now+=H;run();delivered(0);A(!mail.some(m=>m.body.includes('$0.00')))})
test('no manual test delivery entry point in final version',()=>{A.equal((source.match(/MailApp.sendEmail/g)||[]).length,1);A(!source.includes('官方用量巡检'))})
test('missing or ambiguous destinations fail closed',()=>{
 for (const badConfig of [{FOX_TO:''},{SHEET_ID:''},{FOX_TO:'broken-address'},{FOX_TO:'fixture@example.org'},{FOX_TO:fox+','+fox}]){
   const scope={PropertiesService:{getScriptProperties:()=>({getProperty:k=>({...config,...badConfig})[k]})}}
   vm.runInNewContext(source,scope)
   A.throws(()=>scope.checkRecipient_())
 }
 delivered(0)
})
const normal='【哈基米bot】',urgent='【哈基米bot｜紧急】'
function prefix(p){delivered();A(mail.every(m=>m.subject.startsWith(p)&&!m.subject.slice(p.length).includes('【')))}
test('cloud exact Token threshold gets urgent for direct delivery',()=>{row()[4]=1000000;run();prefix(urgent)})
test('Grok token + cost bundled urgent',()=>{row('Grok')[4]=1000000;row('Grok')[2]=2;run();prefix(urgent)})
test('new cost alone after deduped high tokens is ordinary',()=>{row()[4]=1000000;run();advance();mail=[];row('Gemini',2)[4]=1000001;row('Gemini',2)[3]=2;run();prefix(normal)})
test('token escalation urgent',()=>{row()[4]=1000000;run();advance();mail=[];row('Gemini',2)[4]=1500000;run();prefix(urgent)})
test('non-token usage alerts ordinary',()=>{Object.assign(row(),{3:2,4:999999,5:100,6:30});row('Grok')[9]=2;run();prefix(normal)})
test('unauthorized and stale reporting ordinary',()=>{row('Grok')[11]='http_403';values.splice(3,1);run();prefix(normal)})
test('unreadable sheet ordinary',()=>{bad=2;run();prefix(normal)})
test('Sunday report containing old threshold crossings ordinary',()=>{reset(sun+9*H+2*M);row('Gemini',11)[4]=1500000;run();prefix(normal)})
test('Monday to Sunday digest, attachments and compact copy',()=>{
 reset(sun+9*H+2*M);run();run();delivered()
 const w=mail[0];A(w.subject.startsWith(normal+'哈基米bot周报'))
 A(w.body.includes('周一 | 周二 | 周三 | 周四 | 周五 | 周六 | 周日'))
 A(w.body.includes('USD | $0.60')&&w.body.includes('Token | 2,016'))
 A.deepEqual(Array.from(w.attachments,b=>b.type),['text/html','text/csv'])
 A.equal(w.attachments[1].value.trim().split('\n').length,15)
 A(w.attachments[0].value.startsWith('<!doctype html>')&&w.attachments[0].value.includes(w.htmlBody))
 A(!/暂不计算|来源变化需|已定价估值|两组刻度|美元分列|NaN|undefined|<script/.test(w.htmlBody))
 for(const m of w.htmlBody.matchAll(/href="#([^"]+)"/g))A(w.htmlBody.includes('id="'+m[1]+'"'))
})
test('late backfill and missing fields are never zero-filled',()=>{
 reset(sun+9*H+2*M);row('Gemini',31)[11]='not_authorized';run();delivered(0)
 now+=H;run();run();delivered();A(mail[0].subject.includes('部分数据'))
})
test('same window week over week',()=>{
 reset(sun+9*H+2*M)
 const v=values.slice(1,307).map(r=>{const a=r.slice();a[0]=local(ctx.stamp_(a[0])-168*H);a[4]/=2;return a})
 values=values.slice(0,307).concat(v);run();delivered();A(mail[0].htmlBody.includes('Token +100.0%'))
})
test('existing delivery cursors survive an upgrade',()=>{
 reset(sun+9*H+22*M)
 db.set('foxWeek',local(now).slice(0,10))
 db.set('foxHour',local(now).slice(0,13))
 row()[4]=1000000;run();delivered(0);A.equal(reads,0)
})
test('no extra weekly delivery at midnight, split weeks on Monday',()=>{
 reset(sun+10*H);run();delivered();now=sun+24*H;run();delivered()
 const r=ctx.calendar_(ctx.parse_(data(now+2*H),now+2*H),now+2*H,true)
 A.equal(r.days[0].day,'2025-02-10');A.equal(r.days[13].day,'2025-02-16')
 A.equal(ctx.amounts_(r)[1].amount,null);A.equal(ctx.amounts_(r)[1].tokens,null)
})
console.log('Verified',tests,'checks including subject routing.')
