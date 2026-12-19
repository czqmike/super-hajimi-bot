"""Exercise the collector's real serializer and the Apps Script recipient gate offline."""
import os, json, subprocess, pathlib
from unittest.mock import patch
here=pathlib.Path(__file__).resolve().parent
import collector as c
end=c.dt.datetime(2025,2,8,20,tzinfo=c.TZ)
hours=[end-i*c.H for i in [1,2,3]]
c.PROJECT='test-project';c.TEAM='0'*36;c.SHEET='integration-sandbox-only'
sheets={}
def run(scenario):
    def metric(token,k,a,b):
        if k.startswith('serviceruntime'):
            return {(t,'gemini-3.8-flash','200'): (100 if scenario=='requests' else 17) for t in hours}
        if k.endswith('_paid_tier_input_token_count/usage'):
            return {(t,'gemini-3.8-flash',''):78000 for t in hours[1:]}
        if k.endswith('output_token_count'):
            return {(t,'gemini-3.8-flash',''):2077 for t in hours[1:]}
        return {}
    def api(url,key,method,body):
        if url.endswith('/usage'):
            if scenario=='denied':raise c.Unavailable('http_403')
            group=body['analyticsRequest']['groupBy']
            if not group: k=[];v=[2 if scenario=='cost' else .05,3]
            elif group==['unit_type']:k=['Tokens'];v=[1000000 if scenario=='tokens' else 50000]
            else:k=['127.0.0.2' if scenario=='egress' else '127.0.0.1'];v=[3]
            return {'timeSeries':[{'group':k,'dataPoints':[{'timestamp':c.iso(t),'values':v if i==0 else [0]*len(v)} for i,t in enumerate(hours)]}]}
        if 'iamcredentials' in url:return {'accessToken':'dummy'}
        assert url.endswith('/values:batchUpdate')
        cells=[x['values'][0] for x in body['data']]
        assert len(cells)==7 and '127.0.0.' not in str(cells)
        sheets[scenario]=cells
        return {'totalUpdatedRows':len(cells)}
    with patch.dict(os.environ,{'USAGE_WRITER':'fake-writer','USAGE_EGRESS':'127.0.0.1','XAI_USAGE':'test','BACKFILL':'0','USAGE_XAI_VERSION':''}),patch.object(c,'request',side_effect=api),patch.object(c,'metric',side_effect=metric):
        records=c.records('dummy',end,end-3*c.H)
        c.publish('dummy',records,end+c.dt.timedelta(minutes=10))
for k in ['quiet','requests','denied','cost','egress','tokens']:run(k)
js="""
const fs=require('fs'),vm=require('vm'),a=require('assert/strict')
const config={SHEET_ID:'fixture-table',FOX_TO:['offline-fixture','foxmail.com'].join('@')}
const context={PropertiesService:{getScriptProperties:()=>({getProperty:k=>config[k]})}};vm.createContext(context);vm.runInContext(fs.readFileSync('Code.gs','utf8'),context)
context.checkRecipient_()
const t=Date.parse('2025-02-08T20:23:00+08:00')
const cases=JSON.parse(fs.readFileSync(0,'utf8'))
for (const [name,vals] of Object.entries(cases)){
 const out=[],db=context.scratch_()
 for(let i=0;i<2;i++)context.schedule_(t,db,()=>context.parse_(vals,t),m=>out.push(m))
 a.equal(out.length,name==='quiet'?0:1)
 if(out.length){
   a.deepEqual(new Set(out.map(m=>m.to)),new Set([config.FOX_TO]))
   a(out.every(m=>m.subject.startsWith(name==='tokens'?'【哈基米bot｜紧急】':'【哈基米bot】')))
   a(out.every(m=>m.body.includes(({requests:'请求 100',denied:'未获授权',cost:'$2.00',egress:'其他出口 3',tokens:'1,000,000 Token'})[name])))
 }
 console.log('collector -> sheet payload -> parser -> scheduler -> simulated outgoing messages',name,out.length)
}
"""
subprocess.run(['node','-e',js],input=json.dumps(sheets),text=True,check=True,cwd=here)
