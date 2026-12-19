import collector as c
import unittest
from unittest.mock import patch
import json
T=c.dt.datetime(2026,2,7,15,tzinfo=c.TZ)
H=c.H
c.PROJECT='sandbox-only';c.TEAM='0'*36
class Test(unittest.TestCase):
 def setUp(self):
  env=patch.dict(c.os.environ,{'USAGE_WRITER':'fake-writer','USAGE_XAI_SECRET':'mock-usage-key','BACKFILL':'0','USAGE_EGRESS':'','USAGE_XAI_VERSION':''})
  env.start()
  self.addCleanup(env.stop)
 def test_thresholds(self):
  self.assertEqual(c.notices(dict(usd=c.D('1.9998'),calls=99,tokens=999999,errors=15)),[])
  self.assertEqual(set(c.notices(dict(usd=c.D(2),calls=100,tokens=1000000,errors=30))),{'requests','tokens','errors','account_cost'})
 def test_no_key(self):
  with self.assertRaises(c.Unavailable):c.xai('',T,T+H)
 def test_optional_secret(self):
  with patch.dict(c.os.environ,{'USAGE_XAI_VERSION':'1'}),patch.object(c,'request',side_effect=c.Unavailable('http_404')) as fetch,patch.object(c,'google',return_value={T:dict(calls=17,flags=[])}):
   rows=c.records('cloud-identity',T+H,T)
   self.assertEqual(rows[T,'Gemini']['calls'],17)
   self.assertEqual(rows[T,'Grok']['flags'],['not_authorized'])
   fetch.assert_called_once_with('https://secretmanager.googleapis.com/v1/projects/sandbox-only/secrets/mock-usage-key/versions/1:access','cloud-identity')
 def test_secret_guard(self):
  data=dict(name='projects/1/secrets/mock-usage-key/versions/1',payload={'data':c.base64.b64encode(b'not-a-management-key').decode()})
  with patch.dict(c.os.environ,{'USAGE_XAI_VERSION':'1'}),patch.object(c,'request',return_value=data) as fetch,patch.object(c,'google',return_value={}):
   rows=c.records('mock',T+H,T)
   self.assertEqual(rows[T,'Grok']['flags'],['invalid_secret'])
   self.assertEqual(fetch.call_count,1)
   self.assertNotIn('not-a-management-key',str(rows))
   data['payload']['data']=c.base64.b64encode(b'xai-'+b'a'*64).decode()
   self.assertEqual(len(c.read_xai_key('mock')),68)
 def test_price_change(self):
  for t,cost in ((T,'0.75'),(T.replace(year=2027),'1.50')):
   def sample(token,k,start,end):
    return {(t,'gemini-3.8-flash',''):1000000} if k.endswith('_paid_tier_input_token_count/usage') else {}
   with patch.object(c,'metric',side_effect=sample):
    row=c.google('fake',t,t+H)[t]
    self.assertEqual(row['estimate'],c.D(cost))
    self.assertIn('tokens',c.notices(row))
 def test_missing(self):
  with patch.object(c,'metric',return_value={}):
   r=c.google('mock',T,T+H)
   self.assertIsNone(r[T]['estimate']);self.assertIsNone(r[T]['calls']);self.assertTrue(r[T]['flags'])
 def test_clock_and_input(self):
  def sample(t,k,start,end):
   if k.startswith('serviceruntime'):return {(T,'unknown','429'):15,(T,'unknown','200'):35}
   if k.endswith('_paid_tier_input_token_count/usage'):return {(T,'gemini-helium',''):1000000}
   if k.endswith('output_token_count'):return {(T,'gemini-helium',''):100000}
   return {}
  with patch.object(c,'metric',side_effect=sample):
   v=c.google('stub',T,T+H)[T]
   self.assertEqual(v['estimate'],c.D('2.25'));self.assertIsNone(v['usd']);self.assertEqual(v['tokens'],1100000)
   self.assertIn('errors',c.notices(v))
 def test_privacy(self):
  def fake(uri,key,method,q):
   self.assertTrue(uri.endswith('/usage'))
   g=q['analyticsRequest']['groupBy']
   if not g:res=[([],[c.D('1.24'),4])]
   elif g==['unit_type']:res=[(['Prompt text tokens'],[124]),(['Completion text tokens'],[11]),(['Image'],[2])]
   else:res=[(['127.0.0.2'],[3]),(['127.0.0.1'],[1])]
   return {'timeSeries':[{'group':group,'dataPoints':[{'timestamp':c.iso(T),'values':v}]} for group,v in res]}
  with patch.dict(c.os.environ,{'USAGE_EGRESS':'127.0.0.2'}),patch.object(c,'request',side_effect=fake):
   got=c.xai('stub',T,T+H)[T]
   self.assertEqual((got['calls'],got['tokens'],got['other_ip']),(4,135,1))
   self.assertNotIn('127.0.0.',str(got));self.assertEqual(c.notices(got),['check_source'])
 def test_no_partial(self):
  with patch.object(c,'request',return_value={'limitReached':True}):
   with self.assertRaises(c.Unavailable):c.xai('key',T,T+H)
 def test_dedup(self):
  x={(T-i*H,k):dict(alerts=[],flags=[],usd=c.D('1.235')) for i in range(192) for k in ('Gemini','Grok')}
  res=[]
  def stub(uri,key,method,body):
   if 'iamcredentials' in uri:return {'accessToken':'temporary'}
   res.append(body)
   return dict(totalUpdatedRows=len(body['data']))
  with patch.object(c,'SHEET','testsheet'+'9'*25),patch.object(c,'request',side_effect=stub):
   c.publish('fake',x,T);c.publish('fake',x,T)
   self.assertEqual(res[0],res[1]);self.assertEqual(len(set(v['range'] for v in res[0]['data'])),385)
   self.assertEqual(res[0]['data'][1]['values'][0][2],1.235)
   self.assertNotIn('temporary',json.dumps(res))
 def test_aligned(self):
  sample=dict(metricKind='DELTA',metric=dict(labels={}),points=[dict(interval=dict(endTime=c.iso(T+H)),value=dict(int64Value='15'))])
  with patch.object(c,'request',return_value={'timeSeries':[sample]}):
   self.assertEqual(c.metric('fake','metric',T,T+H)[T,'unknown',''],15)
 def test_redirects(self):
  with self.assertRaises(c.Unavailable):c.request('https://untrusted.invalid','stub')
 def test_quota_once(self):
  series=[dict(metricKind='DELTA',metric=dict(labels=dict(model='gemini-helium',limit_name='GenerateContentPaidTierInputTokensPerModelPerMinute'+suffix)),points=[dict(interval=dict(endTime=c.iso(T+H)),value=dict(int64Value='62'))]) for suffix in ['','PerUser']]
  with patch.object(c,'request',return_value={'timeSeries':series}):
   self.assertEqual(c.metric('fake',c.GEM+'quota/generate_content_paid_tier_input_token_count/usage',T,T+H)[T,'gemini-helium',''],62)
if __name__=='__main__':unittest.main(verbosity=1)
