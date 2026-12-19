"""Private Cloud Run Job for official account-level usage. No inbound server."""
import ipaddress,base64
import concurrent.futures as futures, datetime as dt, decimal, json, os, re, sys, time
import urllib.request as http, urllib.error as errors, urllib.parse as url
from collections import defaultdict
D=decimal.Decimal
TZ=dt.timezone(dt.timedelta(hours=8))
H=dt.timedelta(hours=1)
METADATA='http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token'
GEM='generativelanguage.googleapis.com/'
PROJECT=os.environ.get('USAGE_PROJECT','')
TEAM=os.environ.get('USAGE_TEAM','')
SHEET=os.environ.get('USAGE_SHEET','')
PRICES={'gemini-helium':('1.50','7.50'),'gemini-4-hydrogen':('1.50','7.50'),
        'gemini-3-flash':('0.50','3.00'),'gemini-3-flash-preview':('0.50','3.00'),
        'gemini-3.5-flash-lite':('0.30','2.50'),'gemini-3.1-flash-lite':('0.25','1.50'),
        'gemini-3.6-flash':('0.75','3.75'),'gemini-3.8-flash':('0.75','3.75'),
        'gemini-3.8-flash-tts':('0.50','9.00'),'gemini-4-carbon':('4.00','20.00'),
        'gemini-3.1-pro':('2.00','12.00'),'gemini-3.1-pro-preview':('2.00','12.00'),
        'gemini-4-neon':('3.00','15.00'),'gemini-2.5-flash-preview-tts':('0.50','10.00')}
class NoRedirect(http.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):return None
class Unavailable(Exception):pass
def request(uri,token=None,method='GET',payload=None):
 headers={'Metadata-Flavor':'Google'} if uri==METADATA else {'Authorization':'Bearer '+token}
 if uri!=METADATA and (url.urlsplit(uri).scheme!='https' or url.urlsplit(uri).netloc not in {
  'iamcredentials.googleapis.com','monitoring.googleapis.com','sheets.googleapis.com','management-api.x.ai','secretmanager.googleapis.com'}):
  raise Unavailable('unexpected_endpoint')
 if payload is not None:headers['Content-Type']='application/json'
 req=http.Request(uri,headers=headers,method=method,data=None if payload is None else json.dumps(payload).encode())
 opener=http.build_opener(NoRedirect(),http.ProxyHandler({}) if uri==METADATA else http.ProxyHandler())
 for attempt in range(3):
  try:
   with opener.open(req,timeout=18) as resp:
    obj=json.loads(resp.read(12000001),parse_float=D)
    if not isinstance(obj,dict):raise Unavailable('bad_response')
    return obj
  except errors.HTTPError as e:
   if e.code not in (429,500,502,503,504) or attempt==2:raise Unavailable('http_'+str(e.code)) from None
  except (OSError,ValueError):
   if attempt==2:raise Unavailable('transport') from None
  time.sleep(2**attempt)
def iso(t):return t.astimezone(dt.timezone.utc).isoformat().replace('+00:00','Z')
def at(t):return dt.datetime.fromisoformat(t.replace('Z','+00:00')).astimezone(TZ)
def hour(t):return t.replace(minute=0,second=0,microsecond=0)
def whole(n):
 x=D(str(n))
 if not x.is_finite() or x<0 or x!=int(x):raise Unavailable('bad_count')
 return int(x)
def metric(token,kind,start,end):
 f='metric.type="'+kind+'"'
 if kind.startswith('serviceruntime'):
  f+=' AND resource.type="consumed_api" AND resource.labels.service="generativelanguage.googleapis.com"'
 q={'filter':f,'interval.startTime':iso(start),'interval.endTime':iso(end),'view':'FULL','pageSize':50000}
 out=defaultdict(int)
 for page in range(40):
  r=request('https://monitoring.googleapis.com/v3/projects/'+PROJECT+'/timeSeries?'+url.urlencode(q),token)
  if r.get('executionErrors') or r.get('unreachable'):raise Unavailable('partial')
  for s in r.get('timeSeries',[]):
   res=s.get('resource',{}).get('labels',{})
   if res.get('project_id',PROJECT)!=PROJECT:continue
   if s.get('metricKind')!='DELTA':raise Unavailable('metric_kind')
   labels=s['metric'].get('labels',{})
   # A request is charged against both project and per-user quota limits.
   # Select only the per-model per-minute project series.
   if kind.startswith(GEM+'quota/'):
    limit=labels.get('limit_name','')
    if limit.endswith('PerUser'):continue
    if not limit.endswith('PerModelPerMinute'):raise Unavailable('unknown_quota_dimension')
   model=labels.get('model','unknown').removeprefix('models/')
   if not re.fullmatch(r'[a-zA-Z0-9._-]{1,96}',model):model='unknown'
   code=str(labels.get('response_code',''))
   for p in s.get('points',[]):
    t=hour(at(p['interval']['endTime'])-dt.timedelta(microseconds=1))
    if start<=t<end:out[t,model,code]+=whole(p['value']['int64Value'])
  if not r.get('nextPageToken'):return out
  q['pageToken']=r['nextPageToken']
 raise Unavailable('truncated')
def google(token,start,end):
 q={'requests':'serviceruntime.googleapis.com/api/request_count','output':GEM+'generate_content_usage_output_token_count'}
 for tier in ['paid_tier','paid_tier_2','paid_tier_3','free_tier','free_plus_tier']:
  q[tier]=GEM+'quota/generate_content_'+tier+'_input_token_count/usage'
 data={};faults=[]
 with futures.ThreadPoolExecutor(4) as pool:
  fs={n:pool.submit(metric,token,m,start,end) for n,m in q.items()}
  for n,f in fs.items():
   try:data[n]=f.result()
   except Unavailable as exc:faults.append(n+'_'+str(exc))
 result={}
 for i in range((end-start)//H):
  t=start+i*H
  counts=[(c,v) for (ts,_,c),v in data.get('requests',{}).items() if ts==t]
  totals=[defaultdict(int),defaultdict(int)]
  for key,records in data.items():
   if key=='requests':continue
   for (ts,m,_),n in records.items():
    if ts==t:totals[int(key=='output')][m]+=n
  a,b=totals
  # Input is quota consumption, not billed input. Never double-count missing
  # cache metadata as an observed charge.
  rates=dict(PRICES)
  if t.year>=2027:
   for k in ('gemini-3.6-flash','gemini-3.8-flash'):rates[k]=('1.50','7.50')
   rates['gemini-3.8-flash-tts']=('1.00','18.00')
  estimate=sum((D(rates[m][j])*v for j,s in enumerate(totals) for m,v in s.items() if m in rates),D(0))/1000000
  priced=any(m in PRICES for m in set(a)|set(b))
  flags=list(faults)
  if not counts:flags.append('requests_unconfirmed')
  if not a:flags.append('quota_input_unconfirmed')
  if not b:flags.append('output_unconfirmed')
  if (set(a)|set(b))-PRICES.keys():flags.append('unpriced')
  if 'gemini-3-flash' in (set(a)|set(b)):flags.append('preview_rate_assumed')
  if {'gemini-3.1-pro','gemini-3.1-pro-preview'} & (set(a)|set(b)):flags.append('pro_preview_short_rate_assumed')
  result[t]=dict(usd=None,estimate=estimate if priced else None,
   calls=sum(v for c,v in counts) if counts else None,errors=sum(v for c,v in counts if c.startswith(('4','5'))) if counts else None,
   token_in=sum(a.values()) if a else None,token_out=sum(b.values()) if b else None,
   tokens=sum(a.values())+sum(b.values()) if a and b else None,flags=flags)
 return result
def xai(key,start,end):
 if not re.fullmatch('[0-9a-fA-F-]{36}',TEAM):raise Unavailable('team')
 if not key:raise Unavailable('not_authorized')
 def report(values,group):
  q={'timeRange':dict(startTime=start.strftime('%Y-%m-%d %H:%M:%S'),endTime=end.strftime('%Y-%m-%d %H:%M:%S'),timezone='Asia/Shanghai'),
     'timeUnit':'TIME_UNIT_HOUR','values':[{'name':v,'aggregation':'AGGREGATION_SUM'} for v in values],
     'groupBy':group,'filters':[]}
  r=request('https://management-api.x.ai/v1/billing/teams/'+TEAM+'/usage',key,'POST',{'analyticsRequest':q})
  if r.get('limitReached') or r.get('nextPageToken'):raise Unavailable('truncated')
  for s in r.get('timeSeries',[]):
   for p in s.get('dataPoints',[]):
    t=at(p['timestamp'])
    if t!=hour(t) or not start<=t<end or len(p['values'])!=len(values):raise Unavailable('unaligned')
    yield t,s.get('group',[]),p['values']
 out={}
 for t,g,v in report(['usd','transactions'],[]):
  cost=D(str(v[0]))
  if t in out or not cost.is_finite() or cost<0:raise Unavailable('bad_amount')
  out[t]=dict(usd=cost,estimate=None,calls=whole(v[1]),errors=None,tokens=None,flags=[])
 for t,g,v in report(['units'],['unit_type']):
  if t not in out:raise Unavailable('missing_hour')
  if not g or not isinstance(g[0],str):raise Unavailable('missing_type')
  if re.search(r'\btokens?\b',g[0],re.I):
   out[t]['tokens']=(out[t]['tokens'] or 0)+whole(v[0])
 for r in out.values():
  if r['tokens'] is None and r['calls']:r['flags'].append('tokens_unconfirmed')
 # IP values never leave this process. Outbound NAT changes need human review.
 trusted=set(os.environ.get('USAGE_EGRESS','').split(','))-{''}
 if trusted:
  try:
   known=defaultdict(int);other=defaultdict(int);unmapped=set()
   for t,g,v in report(['transactions'],['request_ip']):
    count=whole(v[0])
    if not count:continue
    if not g or not g[0]:unmapped.add(t);continue
    try:ip=ipaddress.ip_address(g[0])
    except ValueError:unmapped.add(t);continue
    ip=str(getattr(ip,'ipv4_mapped',None) or ip)
    if ip not in trusted:other[t]+=count
    known[t]+=count
   for t,r in out.items():
    if t in unmapped or known[t]!=r['calls']:r['flags'].append('ip_partial')
    else:r['other_ip']=other[t]
  except Unavailable:
   for r in out.values():r['flags'].append('ip_unavailable')
 return out
def notices(row):
 hits=[]
 if row.get('other_ip'):hits.append('check_source')
 if row.get('usd') is not None and row['usd']>=D('2.00'):hits.append('account_cost')
 if row.get('estimate') is not None and row['estimate']>=D('2.00'):hits.append('estimated_cost')
 if (row.get('tokens') or row.get('token_out') or row.get('token_in') or 0)>=1000000: hits.append('tokens')
 if (row.get('calls') or 0)>=100:hits.append('requests')
 if (row.get('errors') or 0)>=15 and row.get('calls') and row['errors']*10>=3*row['calls']:hits.append('errors')
 return hits
def read_xai_key(token):
 version=os.environ.get('USAGE_XAI_VERSION','')
 if not version:return os.environ.get('XAI_USAGE','').strip()
 if not re.fullmatch(r'[1-9][0-9]{0,8}',version):raise Unavailable('bad_version')
 secret=os.environ.get('USAGE_XAI_SECRET','')
 if not re.fullmatch(r'[A-Za-z0-9_-]{1,255}',secret):raise Unavailable('bad_secret_name')
 path='secrets/'+secret+'/versions/'+version
 try:
  data=request('https://secretmanager.googleapis.com/v1/projects/'+PROJECT+'/'+path+':access',token)
 except Unavailable as ex:
  if str(ex)=='http_404':raise Unavailable('not_authorized') from None
  raise Unavailable('vault_'+str(ex)) from None
 if not data.get('name','').endswith('/'+path):raise Unavailable('unexpected_version')
 try:key=base64.b64decode(data['payload']['data'],validate=True).decode('ascii').strip()
 except (KeyError,ValueError,TypeError):raise Unavailable('invalid_secret') from None
 if not re.fullmatch(r'xai-[a-zA-Z0-9._~-]{32,512}',key):raise Unavailable('invalid_secret')
 return key
def records(token,end,start):
 sources={'Gemini':lambda:google(token,start,end),'Grok':lambda:xai(read_xai_key(token),start,end)}
 data={}
 for platform,load in sources.items():
  problem='missing_interval'
  try:by_hour=load()
  except Unavailable as exc:by_hour={};problem=str(exc)[:40]
  except Exception:by_hour={};problem='invalid_response'
  for k in range((end-start)//H):
   t=start+k*H
   r=by_hour.get(t,dict(flags=[problem]))
   r['alerts']=notices(r)
   data[(t,platform)]=r
 return data
def format_sheet(base,access):
 meta=request(base+'?fields=sheets(properties(sheetId,title))',access)
 props=[s['properties'] for s in meta['sheets']]
 if len(props)!=1 or props[0]['title']!='工作表1' or props[0]['sheetId']!=0:raise Unavailable('unexpected_sheet')
 def area(first,last,row=1,stop=769):
  return dict(sheetId=0,startColumnIndex=first,endColumnIndex=last,startRowIndex=row,endRowIndex=stop)
 def style(r,**fmt):
  return dict(repeatCell=dict(range=r,cell={'userEnteredFormat':fmt},fields=','.join('userEnteredFormat.'+k for k in fmt)))
 def bg(r,g,b):return dict(red=r/255,green=g/255,blue=b/255)
 req=[dict(updateSheetProperties=dict(properties=dict(sheetId=0,gridProperties=dict(frozenRowCount=1,frozenColumnCount=2)),fields='gridProperties.frozenRowCount,gridProperties.frozenColumnCount')),
  style(area(0,13,0,1),backgroundColor=bg(25,74,75),textFormat=dict(bold=True,foregroundColor=bg(255,255,255))),
  style(area(2,4),numberFormat=dict(type='CURRENCY',pattern='"$"#,##0.00'),textFormat=dict(bold=True,foregroundColor=bg(12,94,84))),
  style(area(4,10),numberFormat=dict(type='NUMBER',pattern='#,##0'))]
 for idx,width in enumerate((162,100,142,150,106,98,82,120,120,168,210,310,165)):
  req.append(dict(updateDimensionProperties=dict(range=dict(sheetId=0,dimension='COLUMNS',startIndex=idx,endIndex=idx+1),properties=dict(pixelSize=width),fields='pixelSize')))
 req.append(style(area(10,11),textFormat=dict(bold=True,foregroundColor=bg(167,32,32))))
 request(base+':batchUpdate',access,'POST',dict(requests=req))
def publish(token,records,now):
 # Isolated writer with no project-level role. The sheet owner explicitly
 # shares just one newly created spreadsheet with this identity.
 if not re.fullmatch(r'[a-zA-Z0-9_-]{18,100}',SHEET):raise Unavailable('sheet_id')
 writer=os.environ.get('USAGE_WRITER','')
 if not re.fullmatch(r'[a-z][a-z0-9-]{4,28}[a-z0-9]',writer):raise Unavailable('bad_writer')
 sa=writer+'@'+PROJECT+'.iam.gserviceaccount.com'
 item=request('https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/'+sa+':generateAccessToken',token,
              'POST',dict(scope=['https://www.googleapis.com/auth/spreadsheets'],lifetime='300s'))
 access=item['accessToken']
 base='https://sheets.googleapis.com/v4/spreadsheets/'+SHEET
 if os.environ.get('BACKFILL')=='1':format_sheet(base,access)
 title="'工作表1'"
 header=['Start_CST','Platform','Account_USD','Estimated_USD','Tokens','Requests','Errors','Input_quota','Output_tokens','Other_IP_requests','Alerts','Coverage','Observed_CST']
 updates=[dict(range=title+'!A1:M1',values=[header])]
 def fmt(x):
  if x is None:return ''
  if isinstance(x,D):return float(x)
  return x
 for (t,p),r in sorted(records.items()):
  # One slot per hour per provider for a 16-day buffer. Retries are idempotent.
  origin=dt.datetime(2026,12,11,0,tzinfo=TZ)
  row=2+((t-origin)//H%(16*24))*2+int(p=='Grok')
  vals=[t.strftime('%Y-%m-%d %H:00'),p]+[fmt(r.get(k)) for k in ['usd','estimate','tokens','calls','errors','token_in','token_out','other_ip']]
  vals+=[' | '.join(r['alerts']),' | '.join(r['flags']),now.strftime('%Y-%m-%d %H:%M')]
  updates.append(dict(range=title+'!A'+str(row)+':M'+str(row),values=[vals]))
 resp=request(base+'/values:batchUpdate',access,'POST',dict(valueInputOption='RAW',data=updates,includeValuesInResponse=False))
 if resp.get('totalUpdatedRows')!=len(updates):raise Unavailable('partial_sheet')
 if os.environ.get('BACKFILL')=='1':
  result=request(base+'/values/'+url.quote(title+'!A1:M769',safe='')+'?valueRenderOption=UNFORMATTED_VALUE',access)
  vals=result.get('values',[])
  for edit in updates:
   num=int(edit['range'].split('!A')[1].split(':')[0])
   if len(vals)<num or [str(x) for x in vals[num-1][:2]]!=edit['values'][0][:2]:raise Unavailable('row_mismatch')
  print(json.dumps(dict(verified_rows=len(updates)-1)))
def run():
 if not re.fullmatch('[a-z][a-z0-9-]{4,28}[a-z0-9]',PROJECT):raise Unavailable('project')
 token=request(METADATA)['access_token']
 now=dt.datetime.now(TZ)
 end=hour(now-dt.timedelta(minutes=5))
 start=end-(192 if now.weekday()==6 and now.hour==8 or os.environ.get('BACKFILL')=='1' else 3)*H
 data=records(token,end,start)
 for (t,p),r in sorted(data.items()):
  # Do not duplicate usage figures or provider responses in runtime logs.
  print(json.dumps(dict(start=t.isoformat(),platform=p,alert_count=len(r['alerts']),flag_count=len(r['flags']))))
 if SHEET:publish(token,data,now)
 required=['Gemini']
 if os.environ.get('XAI_USAGE') or (os.environ.get('USAGE_XAI_VERSION') and any(r.get('flags')!=['not_authorized'] for (t,p),r in data.items() if p=='Grok')):required.append('Grok')
 if any(not any(p==brand and t>=end-2*H and (any(r.get(k)!=None for k in ('calls','tokens','usd')) or set(r.get('flags',[]))=={'requests_unconfirmed','quota_input_unconfirmed','output_unconfirmed'}) for (t,p),r in data.items()) for brand in required):
  raise Unavailable('incomplete_official_sources')
if __name__=='__main__':
 try:run()
 except Exception as e:
  print(json.dumps(dict(severity='ERROR',failure=str(e) if isinstance(e,Unavailable) else 'worker_error')),file=sys.stderr)
  sys.exit(1)
