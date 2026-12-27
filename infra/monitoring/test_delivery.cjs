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
const normal='【哈基米bot】',urgent='【哈基米bot｜紧急】'
function prefix(p){delivered();A(mail.every(m=>m.subject.startsWith(p)&&!m.subject.slice(p.length).includes('【')))}
test('three-hour replay, three Grok missing intervals stay silent',()=>{
 reset(Date.parse('2025-02-08T23:29:00+08:00'))
 for(let i=1;i<4;i++){
  const a=row('Grok',i);a.fill('',2,11);a[11]='missing_interval'
  row('Gemini',i)[4]=[20000,70000,50000][i-1]
 }
 run();run();delivered(0)
})
test('queries, missing values and authorization failures stay silent',()=>{
 for(const f of ['not_authorized','http_401','http_403','http_429','missing_interval','transport','invalid_response','tokens_unconfirmed','bad_amount']){
  reset();row()[4]=6000000;row()[11]=f;run();delivered(0)
  reset();row()[4]=6000000;row('Gemini',2)[11]=f;run();delivered(0)
 }
})
test('unavailable table retries silently and recovers in the same hour',()=>{
 bad=4;run();run();delivered(0);A(!db.has('foxHour'));row()[4]=5000000;run();delivered()
})
test('expired observation and missing row do not send',()=>{
 row()[4]=6000000;row()[12]=local(now-91*M);run();delivered(0)
 reset();row()[4]=6000000;values.splice(3,1);run();delivered(0)
})
test('invalid values and formulas never produce outage messages',()=>{
 row()[4]='=LEAK';run();delivered(0);reset();formulas=['=LEAK'];run();delivered(0)
})
test('cost, requests, errors, egress and partial usage alone are silent',()=>{
 Object.assign(row(),{3:20,4:4999999,5:10000,6:8000});Object.assign(row('Grok'),{2:23,9:9});run();delivered(0)
 reset();partialMetrics();row()[5]=101;row()[7]=6000000;run();delivered(0)
})
test('low baseline alone cannot trigger',()=>{row()[4]=4999999;row('Gemini',2)[4]=0;run();delivered(0)})
test('exact absolute threshold against a measured zero',()=>{row()[4]=5000000;row('Gemini',2)[4]=0;run();prefix(urgent);A(!/Infinity|NaN/.test(mail[0].body))})
test('unknown is never a zero baseline',()=>{row()[4]=6000000;row('Gemini',2)[4]='';run();delivered(0)})
test('sustained high values and decreases stay silent',()=>{
 for(let i=1;i<=5;i++)row('Gemini',i)[4]=8000000
 row()[4]=5500000;run();delivered(0)
})
test('growth threshold requires both limits',()=>{
 for(let i=2;i<=5;i++)row('Gemini',i)[4]=5000000
 row()[4]=7499999;run();delivered(0);now+=H
 values=data(now);for(let i=3;i<=5;i++)row('Gemini',i)[4]=5000000
 row('Gemini',2)[4]=7500000;run();prefix(urgent);A(mail[0].body.includes('+50.0%'))
})
test('token escalation and deduplication',()=>{
 row()[4]=5000000;run();run();prefix(urgent)
 advance();row('Gemini',2)[4]=7499999;run();delivered()
 advance();row('Gemini',3)[4]=7500000;run();delivered(2)
})
test('valid Gemini spike survives Grok outage',()=>{
 for(let i=1;i<=3;i++)row('Grok',i)[11]='missing_interval'
 row()[4]=5000000;run();prefix(urgent);A(mail[0].body.includes('Gemini ·')&&!mail[0].body.includes('采集失败'))
})
test('same-provider base only',()=>{row('Grok')[4]=6000000;row('Grok',2)[4]='';run();delivered(0)})
test('Grok spike remains urgent, costs never independently retrigger',()=>{
 row('Grok')[4]=5000000;row('Grok')[2]=5;run();prefix(urgent)
 advance();row('Grok',2)[4]=5000000;row('Grok',2)[2]=25;run();delivered()
})
test('both platforms merged into one urgent message',()=>{
 row()[4]=5000000;row('Grok')[4]=7500000;run();prefix(urgent)
 A(mail[0].body.includes('Grok ·')&&mail[0].body.includes('Gemini ·'))
})
test('missing table on Sunday never sends empty week or failure mail',()=>{
 reset(sun+9*H+22*M);bad=4;run();run();delivered(0);run();delivered();prefix(normal)
})
test('no manual mail entry point',()=>{A.equal((source.match(/MailApp.sendEmail/g)||[]).length,1)})
test('transient read error recovers before any mail',()=>{bad=1;run();delivered(0);A.equal(reads,2)})
test('Sunday weekly only, correct dates, HTML and totals',()=>{reset(sun+9*H+2*M);run();run();delivered();const w=mail.find(m=>m.to===fox);A(w.subject.includes('2025-02-03 至 2025-02-09')&&w.htmlBody.includes('$2.14')&&w.htmlBody.includes('$1.71')&&w.htmlBody.includes('6,426'));now+=20*M;run();delivered()})
test('Sunday non-empty weekly and real alerts both delivered once',()=>{reset(sun+9*H+22*M);row()[4]=5000000;run();run();delivered(2);A.equal(mail.filter(m=>m.subject.includes('突增')).length,1)})
test('retry Foxmail',()=>{failed=fox;row()[4]=5000000;A.throws(run);A.equal(mail.length,0);A.equal(release,1);failed='';run();run();delivered()})
test('unrelated legacy slots do not suppress direct alerts',()=>{db.set('lastHour',local(now).slice(0,13));row()[4]=5000000;run();A.deepEqual(mail.map(m=>m.to),[fox])})
test('overlapping lock and outside window ignored',()=>{row()[4]=5000000;locked=true;run();delivered(0);locked=false;now-=10*M;run();delivered(0);A.equal(reads,0)})
test('Sunday no empty week then independent retry',()=>{reset(sun+9*H+2*M);const all=values;values=values.slice(0,1);run();delivered(0);values=all;failed=fox;A.throws(run);failed='';run();delivered()})
test('all weekly amounts unknown stay unknown',()=>{reset(sun+9*H+2*M);for(const r of values.slice(1)){r.fill('',2,10);r[11]='tokens_unconfirmed'}run();delivered(0);now+=H;run();delivered(0);A(!mail.some(m=>m.body.includes('$0.00')))})
test('missing or ambiguous destinations fail closed',()=>{
 for (const badConfig of [{FOX_TO:''},{SHEET_ID:''},{FOX_TO:'broken-address'},{FOX_TO:'fixture@example.org'},{FOX_TO:fox+','+fox}]){
   const scope={PropertiesService:{getScriptProperties:()=>({getProperty:k=>({...config,...badConfig})[k]})}}
   vm.runInNewContext(source,scope)
   A.throws(()=>scope.checkRecipient_())
 }
 delivered(0)
})
test('Sunday report containing old threshold crossings ordinary',()=>{reset(sun+9*H+2*M);row('Gemini',11)[4]=7500000;run();prefix(normal)})
test('weekly report token alert marker uses 5M threshold',()=>{
 row()[4]=4999999;row()[7]=4999999;row()[8]=4999999
 const below=ctx.parse_(values,now).get((Math.floor(now/H)*H-H)+'_Gemini')
 A(!below.alerts.includes('Token'))
 row()[4]=5000000
 const atLimit=ctx.parse_(values,now).get((Math.floor(now/H)*H-H)+'_Gemini')
 A(atLimit.alerts.includes('Token'))
})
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
 row()[4]=5000000;run();delivered(0);A.equal(reads,0)
})
test('no extra weekly delivery at midnight, split weeks on Monday',()=>{
 reset(sun+10*H);run();delivered();now=sun+24*H;run();delivered()
 const r=ctx.calendar_(ctx.parse_(data(now+2*H),now+2*H),now+2*H,true)
 A.equal(r.days[0].day,'2025-02-10');A.equal(r.days[13].day,'2025-02-16')
 A.equal(ctx.amounts_(r)[1].amount,null);A.equal(ctx.amounts_(r)[1].tokens,null)
})
console.log('Verified',tests,'checks including subject routing.')
