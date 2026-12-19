#!/usr/bin/python3
"""Scheduled host backup. Sends only summary statistics to the existing alert mailbox."""

import http.client,json,os,sys,re
from pathlib import Path
root=Path('/srv/astrbot-stack')
if os.uname().nodename!=os.environ.get('METER_HOST'):raise RuntimeError('unexpected host')
def ask(path,body=None,token=None):
 conn=http.client.HTTPConnection("127.0.0.1",6185,timeout=15)
 headers={'Content-Type':'application/json'}
 if token:headers['Authorization']='Bearer '+token
 conn.request('GET' if body is None else 'POST','/api/v1/'+path,json.dumps(body).encode() if body else None,headers=headers)
 r=conn.getresponse()
 if r.status!=200:raise ValueError('dashboard HTTP '+str(r.status))
 d=json.loads(r.read(2**21))
 conn.close()
 if d.get('status')!='ok':raise ValueError('dashboard response')
 return d['data']
def query(days):
 cred=root/'credentials.json'
 if cred.resolve()!=cred:raise ValueError('unexpected credential path')
 v=json.loads(cred.read_bytes())
 token=ask('auth/login',dict(username=v['astrbot_username'],password=v['astrbot_password']))['token']
 return ask('stats/provider-tokens?days='+str(days),token=token)
import datetime as dt,sqlite3,resource
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
def emit():
 try:
  result=query(7)
  if result['days']!=7:raise ValueError('window')
  counts=[[int(ts),int(n)] for ts,n in result['trend']['total_series']]
  stats=dict(calls=int(result['range_total_calls']),tokens=int(result['range_total_tokens']),hourly=counts)
 except Exception as e:
  stats={'error':type(e).__name__}
 now=dt.datetime.now(dt.timezone.utc)
 today=(now+dt.timedelta(hours=8)).date()
 floor=dt.datetime.combine(today-dt.timedelta(days=15),dt.time())-dt.timedelta(hours=8)
 p=root/'data/data_v4.db'
 if p.resolve()!=p:raise ValueError('unexpected data path')
 db=sqlite3.connect('file:'+str(p)+'?mode=ro',uri=True,timeout=12)
 db.execute('pragma query_only=ON')
 db.execute('pragma trusted_schema=OFF')
 db.execute('begin')
 sql="""SELECT strftime('%Y-%m-%d %H:%M',substr(created_at,1,19),'+8 hours') as minute,
 provider_model,status,COUNT(*),SUM(coalesce(token_input_other,0)),SUM(coalesce(token_input_cached,0)),
 SUM(coalesce(token_output,0)), SUM(CASE WHEN token_input_other IS NULL OR token_input_cached IS NULL OR token_output IS NULL THEN 1 ELSE 0 END)
 FROM chat_request_stats WHERE created_at>=? AND created_at<? GROUP BY 1,2,3 ORDER BY 1"""
 rows=[]
 for minute,model,status,*vals in db.execute(sql,(floor.isoformat(' '),now.replace(tzinfo=None).isoformat(' '))):
  if not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}',minute or ''):raise ValueError('timestamp')
  model=(model or '').removeprefix('models/').lower()
  if not re.fullmatch('(?:grok|gemini)-[a-z0-9.-]{1,40}',model):model='other'
  rows.append([minute,model,status if status in ('completed','aborted','error') else 'other',*map(int,vals)])
 db.commit()
 db.close()
 return dict(now=now.isoformat(),rows=rows,api=stats)

import tempfile
W=Path('/var/lib/hajimi-meter-mail')
TZ=dt.timezone(dt.timedelta(hours=8))
FROM_HASH=os.environ['METER_FROM_HASH']
TO_HASH=os.environ['METER_TO_HASH']

def save(path,obj):
 fd,t=tempfile.mkstemp(dir=path.parent,prefix='.pending-')
 with os.fdopen(fd,'w') as f:json.dump(obj,f,ensure_ascii=False,indent=1)
 os.replace(t,path)

import csv,datetime as dt,decimal as dc,hashlib,itertools,json,os,re,sys,statistics
from pathlib import Path

D=dc.Decimal
DAY=dt.timedelta(days=1)

RATES={k:tuple(map(D,s.split())) for k,s in {
 'gemini-helium':'1.50 0.075 7.50 7.50','gemini-4-hydrogen':'1.50 0.075 7.50 7.50',
 'gemini-4-neon':'3.00 0.15 15 15','gemini-nano-banana-3':'1.50 0 7.50 30',
 'gemini-2.5-flash-preview-tts':'0.50 0 10 10','grok-4.7':'2 0.50 6 6'}.items()}
def money(n):return format(D(n).quantize(D('0.01'),rounding=dc.ROUND_HALF_UP),'.2f')
def usd(n):return '$'+format(D(money(n)),',.2f')
def band(a):
 if not a['priced'] and a['calls']:return '未估'
 return usd(a['low'])+('–'+usd(a['high']) if money(a['high'])!=money(a['low']) else '')
def total(rows):
 low=high=D(0);unpriced=missing=calls=err=inp=cached=out=priced=ok=0
 for time,model,status,n,p,c,o,lost in rows:
  calls+=n;missing+=lost;err+=n*(status=='error');ok+=n*(status=='completed')
  inp+=p;cached+=c;out+=o
  if model not in RATES or (c and RATES[model][1]==0):
   unpriced+=n-lost;continue
  p0,c0,o0,o1=RATES[model]
  low+=(p*p0+c*c0+o*o0)/1000000;high+=(p*p0+c*c0+o*o1)/1000000
  priced+=n-lost
 return dict(calls=calls,ok=ok,err=err,missing=missing,unpriced=unpriced,priced=priced,inp=inp,cache=cached,out=out,tokens=inp+cached+out,low=low,high=high)
def byday(rows,day,platform=''):
 return [r for r in rows if r[0][:10]==day and r[1].startswith(platform)]
def window(now,preview=False):
 end=now.date() if preview else now.date()-dt.timedelta(days=(now.weekday()+1)%7+1)
 return [str(end-i*DAY) for i in reversed(range(7))]

def price_check(rows,day,p,a):
 if not a:return None
 subset=[r for r in byday(rows,day,p) if r[0][11:]<a['asof']]
 t=total(subset);n=a['tokens'];cost=D(a['usd']) if a['usd'] is not None else None
 more=cost-t['high'] if cost is not None and (t['priced'] or not t['calls']) else None
 diff=n-t['tokens'] if n is not None else None
 spike=(more is not None and more>=max(D('0.50'),t['high']*D('0.25'))) or (diff is not None and diff>=max(100000,t['tokens']*.30))
 return dict(local=t,usd=cost,tokens=n,asof=a['asof'],delta=more,diff=diff,spike=spike)
def usd_delta(x):return ('+' if x>0 else '−' if x<0 else '')+usd(abs(x)) if money(abs(x))!='0.00' else '$0.00'
def reconcile(snapshot,cache,account,days):
 rows=snapshot['rows'];result=[]
 for day in days:
  dr=byday(rows,day)
  hours=[day+' %02d'%i for i in range(24) if day+' %02d'%i in cache]
  api=sum(cache[k] for k in hours)
  local=sum(sum(r[4:7]) for r in dr if r[0][:13] in hours)
  diffs=sum(sum(sum(r[4:7]) for r in dr if r[0][:13]==k)!=cache[k] for k in hours)
  a=dict(day=day,stats=total(dr),hours=len(hours),api=api,db=local,disagreements=diffs)
  for k in ['gemini','grok']:
   a[k]=total(byday(rows,day,k))
   a[k+'_account']=price_check(rows,day,k,account.get(k+' '+day))
  result.append(a)
 return result
def rolling(rows,minutes=60):
 # Time-ordered rolling windows catch bursts across hour boundaries.
 accum=[0,0,D(0),0];left=0;peaks={}
 for right,(t,req,tok,money,err) in enumerate(rows):
  for i,v in enumerate([req,tok,money,err]):accum[i]+=v
  while (t-rows[left][0]).total_seconds()>=minutes*60:
   for i,v in enumerate(rows[left][1:]):accum[i]-=v
   left+=1
  yield t,tuple(accum)
def signal(s,data,since=None):
 now=dt.datetime.fromisoformat(s['now']).replace(tzinfo=None)
 alerts=[]
 # A one-minute overlap catches events arriving in the final partial minute.
 recent=now-DAY if not since else dt.datetime.fromtimestamp(float(since),TZ).replace(tzinfo=None,second=0,microsecond=0)-dt.timedelta(minutes=1)
 if recent<now-6*DAY:alerts.append(('gap-'+str(now.date()),'上次巡检已超过六天，部分历史时段无法完整重放。',True))
 ck=s['check']
 if ck.get('error'):alerts.append(('api-unavailable-'+str(now.date()),'未读到 AstrBot API，无法核对请求表。',True))
 elif ck['db_tokens']!=ck['api_tokens'] or ck['api_calls']!=ck['db_calls']:
  alerts.append(('api-drift-'+str(now.date()),'滚动窗口 API 与请求表不符，请复核采样时间。',True))
 mrows=[]
 for r in s['rows']:
  t=dt.datetime.strptime(r[0],'%Y-%m-%d %H:%M')
  if t<now-dt.timedelta(days=9) or r[0][:10]>data[-1]['day']:continue
  x=total([r]);mrows.append((t,x['calls'],x['tokens'],x['low'],x['err']))
  if r[0][:10]>=data[0]['day'] and r[1] not in RATES and r[1]!='gemini-flash-latest':
   key='unpriced-'+r[0][:10]+r[1]
   if not any(k==key and (fresh or t<recent) for k,_,fresh in alerts):
    alerts[:]=[a for a in alerts if a[0]!=key]
    alerts.append((key,r[0]+' 出现未定价模型 '+r[1],t>=recent))
 found={};live=set()
 for t,vals in rolling(sorted(mrows)):
  if str(t.date())<data[0]['day']:continue
  for i,(label,threshold,unit) in enumerate([('请求突增',100,'次'),('Token 突增',1000000,' Token'),('费用突增',D('2'),' 美元'),('错误集中',15,'次')]):
   if vals[i]<threshold:continue
   if i==3 and vals[i]<vals[0]*.3:continue
   key=str(t.date())+'/'+label
   if t>=recent:live.add(key)
   if key not in found or vals[i]>found[key][0]:found[key]=(vals[i],t,unit)
 for key,(v,t,unit) in found.items():
  alerts.append((key,t.strftime('%m/%d %H:%M')+' 前 60 分钟 · '+key.split('/')[1]+' '+(usd(v) if isinstance(v,D) else format(v,',')+unit)+'。',key in live))
 for day in data:
  d=day['day']
  if day['disagreements']:alerts.append(('drift-'+d,d+' 服务器 API 有 '+str(day['disagreements'])+' 个小时与请求表不符。',True))
  for k,brand in [('grok','xAI'),('gemini','Google')]:
   a=day[k+'_account']
   if not a or not a['spike']:continue
   msg=d+' '+brand+' 截至 '+a['asof']+'，'
   if a['usd']!=None:msg+='比同期已定价上限多 '+usd(a['delta'])+'。' if a['delta'] is not None and a['delta']>0 else '平台 '+usd(a['usd'])+'。'
   if a['tokens']!=None:msg+='平台比本机多 '+format(a['diff'],',')+' Token。' if a['diff']>=0 else '平台比本机少 '+format(-a['diff'],',')+' Token。'
   alerts.append((k+'-gap-'+d,msg,True))
 return alerts
def daily_tags(d,items):
 day=d['day'];tags=[]
 for k,name in [('grok','xAI'),('gemini','Google')]:
  a=d[k+'_account']
  if a and a['spike']:
   tags.append(name+' '+(usd_delta(a['delta']) if a['delta'] is not None and a['delta']>0 else '用量差异'))
 if d['disagreements']:tags.append('API 不符')
 for key,msg,active in items:
  if key.startswith('api-') and key.endswith(day) and 'API 不符' not in tags:tags.append('API 待查')
  if key.startswith(day+'/'):
   z=key.split('/')[1]
   if z not in tags:tags.append(z)
  if key.startswith('unpriced-'+day) and '模型待确认' not in tags:tags.append('模型待确认')
 return tags
def report_flags(days,items):
 diffs=[]
 for d in days:
  for k,name in [('grok','xAI'),('gemini','Google')]:
   a=d[k+'_account']
   if a and a['spike'] and a['delta'] is not None and a['delta']>0:
    diffs.append((a['delta'],name,d['day'],a))
 if diffs:
  value,p,day,a=max(diffs,key=lambda r:r[0])
  return ('需复核',usd_delta(value),p+' 账户高于同期估值',f"{day[5:].replace('-','/')} 截至 {a['asof']}  ·  账户 {usd(a['usd'])}  /  机器人上限 {usd(a['local']['high'])}")
 if items:return ('需复核',str(len(items))+' 项','检测到异常指标',items[0][1])
 return ('未触发','', '已取得的数据未触发告警','核验范围以明细为准')

import smtplib,ssl,stat,fcntl,tempfile,io,hashlib,html
from email.message import EmailMessage
from email.utils import formatdate,make_msgid
SMTP=Path('/etc/hajimi-napcat-guardian/smtp.json')
SMTP_HOST=os.environ['MONITOR_SMTP_HOST']
def config():
 with os.fdopen(os.open(SMTP,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)) as f:
  st=os.fstat(f.fileno())
  if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o077:raise RuntimeError('SMTP permissions')
  c=json.load(f)
 if not (c.get('enabled') and c['use_ssl'] and not c.get('use_starttls') and c['smtp_host']==SMTP_HOST and int(c['smtp_port'])==465 and (c.get('from_email') or c['username'])==c['username'] and hashlib.sha256(c['username'].encode()).hexdigest()==FROM_HASH and hashlib.sha256(c['to_email'].encode()).hexdigest()==TO_HASH):raise RuntimeError('Unexpected SMTP destination')
 return c
def backup(msg=None,test=False):
 c=config()
 if msg:
  msg['From']=c['username'];msg['To']=c['to_email']
  msg['Date']=formatdate(localtime=False);msg['Message-ID']=make_msgid()
 m=smtplib.SMTP_SSL(SMTP_HOST,465,timeout=25,context=ssl.create_default_context())
 try:
  m.login(c['username'],c['password'])
  if test:
   if m.noop()[0]!=250:raise RuntimeError('SMTP NOOP')
  elif msg is None or m.send_message(msg,from_addr=c['username'],to_addrs=[c['to_email']]):raise RuntimeError('delivery refused')
 finally:
  try:m.quit()
  except (OSError,smtplib.SMTPException):m.close()
def bar(v,peak,color):
 if not v:return '<td style="font-size:11px;color:#718096">—</td>'
 n=max(1,round(v*100/peak))
 return f'<td style="padding:7px 6px;width:21%"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#e8eef3"><tr><td bgcolor="{color}" height="13" width="{n}%" style="font-size:1px;width:{n}%;height:13px">&nbsp;</td>'+('<td></td>' if n<100 else '')+'</tr></table></td>'
def letter(s,days,notes,weekly):
 title='哈基米用量周报' if weekly else '哈基米用量告警'
 label=days[0]['day'][5:]+' – '+days[-1]['day'][5:]
 tot=total([r for r in s['rows'] if days[0]['day']<=r[0][:10]<=days[-1]['day']])
 items=signal(s,days)
 summary=band(tot)
 if not weekly:title='哈基米用量告警 · 近七日含今天'
 msg=EmailMessage()
 msg['Subject']='【哈基米bot】'+('需复核 · ' if notes else '周报 · ')+summary+' · '+title+' '+label
 top=f"估值 {summary}  ·  {tot['tokens']:,} Token  ·  {tot['calls']} 次请求"
 a=s['check']
 check='服务器 API 暂不可用，未核验。' if 'error' in a else f"滚动七天 API 与请求表分别为 {a['api_tokens']:,} 和 {a['db_tokens']:,} Token，覆盖时段与自然周不同。"
 disclaimer=f"缺少用量 {tot['missing']} 次，缺价 {tot['unpriced']} 次。估值只含可定价部分，区间来自图片输出，按上限绘图。图中日期为北京时间。"
 footer='只统计机器人，不含站外调用和独立 Git 审查。平台差额见 Codex 周报。'
 text=[title+' '+label,top,*notes,check]
 body='<html lang="zh-CN"><body style="font:15px/1.6 sans-serif;color:#152c45;background:#fff"><table role="presentation" align="center" style="width:100%;max-width:620px;border-spacing:0"><tr><td style="padding:10px">'
 body+='<b>'+title+'　'+label+'</b><div style="background:#eef5ff;border-radius:12px;padding:16px;margin:14px 0">机器人估值 · USD<div style="font:bold 29px/1.45 Arial;color:#174acf">'+summary+'</div>'+f"{tot['tokens']:,} Token　·　{tot['calls']} 次请求"+'</div>'
 if notes:body+='<div style="padding:12px 16px;background:#fff1ed;color:#a53224;border-left:4px solid #c54432"><b>需复核 · '+str(len(notes))+' 项</b>'+''.join('<div style="margin:6px 0;font-size:14px">'+html.escape(m)+'</div>' for m in notes)+'</div>'
 body+='<p><b>每日估值与用量</b></p><table width="100%" cellpadding="6" cellspacing="0" style="border-collapse:collapse;font-size:14px;text-align:right"><tr bgcolor="#f2f6fa">'+''.join('<th>'+t+'</th>' for t in ['日期','估值 USD','趋势','Token'])+'</tr>'
 peak=max(d['stats']['high'] for d in days) or D(1)
 file=io.StringIO();wr=csv.writer(file)
 wr.writerow(['date_utc8','provider','usd_low','usd_high','tokens','alerts','calls','errors','missing','unpriced','uncached_input','cached_input','output','api_all_covered_hours','api_all_tokens_covered','db_all_tokens_covered'])
 for d in days:
  t=d['stats'];tags=daily_tags(d,items)
  background='#fff5e6' if tags else '#ffffff'
  text.append(d['day']+'  '+band(t)+'   '+format(t['tokens'],',')+' Token  '+' / '.join(tags))
  body+='<tr bgcolor="'+background+'"><td style="white-space:nowrap">'+d['day'][5:].replace('-','/')+'</td><td style="color:#174acf"><b>'+band(t)+'</b></td>'+bar(t['high'],peak,'#4778ed')+'<td>'+format(t['tokens'],',')+'</td></tr>'
  if tags:body+='<tr bgcolor="'+background+'"><td colspan="4" style="text-align:left;color:#994107;padding:2px 8px 9px;font-weight:bold">!　'+html.escape(' · '.join(tags))+'</td></tr>'
  for key in ('stats','gemini','grok'):
   x=d[key]
   prices=[money(x['low']),money(x['high'])] if x['priced'] or not x['calls'] else ['','']
   wr.writerow([d['day'],key]+prices+[x['tokens'],' / '.join(tags) if key=='stats' else '',x['calls'],x['err'],x['missing'],x['unpriced'],x['inp'],x['cache'],x['out']]+([d['hours'],d['api'] if d['hours'] else '',d['db'] if d['hours'] else ''] if key=='stats' else ['','','']))
 body+='</table><div style="color:#53687b;font-size:13px"><p>'+check+'</p><p>'+disclaimer+'</p><p>'+footer+'</p>北京时间 '+s['now'][:16].replace('T',' ')+' 采集。CSV 中的 stats 是汇总行，请勿重复相加。</div></td></tr></table></body></html>'
 msg.set_content('\n'.join(text+[disclaimer,footer]))
 msg.add_alternative(body,subtype='html')
 msg.add_attachment(('\ufeff'+file.getvalue()).encode(),maintype='text',subtype='csv',filename='hajimi-'+days[-1]['day']+'.csv')
 return msg
def sunday(now):
 d=now.date()-dt.timedelta(days=(now.weekday()+1)%7)
 return dt.datetime.combine(d,dt.time(9,5),tzinfo=TZ)
def gather(cache):
 raw=emit()
 now=dt.datetime.fromisoformat(raw['now']).astimezone(TZ)
 rows=raw['rows'];api=raw['api']
 s={'now':now.isoformat(),'rows':rows,'check':{'error':'unavailable'}}
 if 'error' not in api:
  series={dt.datetime.fromtimestamp(ts/1000,TZ).strftime('%Y-%m-%d %H'):int(n) for ts,n in api['hourly']}
  if len(series)==169 and min(series.values())>=0 and max(series)==now.strftime('%Y-%m-%d %H') and sum(series.values())==api['tokens']:
   cutoff=(now-16*DAY).strftime('%Y-%m-%d')
   cache.update({h:n for h,n in series.items() if h!=max(series)})
   cache={h:n for h,n in cache.items() if h>=cutoff}
   actual=total([r for r in rows if r[0][:13] in series])
   s['check']={'api_tokens':api['tokens'],'db_tokens':actual['tokens'],'api_calls':api['calls'],'db_calls':actual['calls']}
 return now,s,cache
def token_spikes(s, since):
 # Only the real-time mail gate changes. The report still lists diagnostics.
 check=s['check']
 if check.get('error') or check['db_tokens']!=check['api_tokens'] or check['api_calls']!=check['db_calls']:return []
 now=dt.datetime.fromisoformat(s['now']).replace(tzinfo=None,second=0,microsecond=0)
 minute=dt.timedelta(minutes=1)
 start=now-dt.timedelta(minutes=32)
 if since is not None:
  previous=dt.datetime.fromtimestamp(float(since),TZ).replace(tzinfo=None,second=0,microsecond=0)
  start=max(start,previous-minute)
 counts={}
 for r in s['rows']:
  t=dt.datetime.strptime(r[0],'%Y-%m-%d %H:%M')
  if t<start-dt.timedelta(minutes=120) or t>=now:continue
  n,lost=counts.get(t,(0,0))
  counts[t]=(n+sum(r[4:7]),lost+r[7])
 peaks={}
 for t in sorted(counts):
  if t<start or not counts[t][0]:continue
  end=t+minute
  split=end-dt.timedelta(minutes=60)
  left=split-dt.timedelta(minutes=60)
  before=after=0
  for x,(n,lost) in counts.items():
   if not left<=x<end:continue
   if lost:break
   if x<split:before+=n
   else:after+=n
  else:
   if after<1000000 or 2*after<3*before:continue
   k=str(t.date())+'/Token 突增'
   if k not in peaks or peaks[k][0]<after:peaks[k]=(after,before,end)
 return [(k,end.strftime('%m/%d %H:%M')+' 前 60 分钟 · Token '+format(b,',')+' → '+format(n,','),True)
         for k,(n,b,end) in peaks.items()]

def main(mode):
 os.umask(0o077)
 if mode=='--smtp-check':
  backup(test=True);print('SMTP TLS and NOOP OK. No message sent.');return
 if mode not in ['--run','--test']:raise ValueError('mode')
 statefile=W/'run.json'
 if mode=='--run':
  fd=(W/'lock').open('a')
  fcntl.flock(fd,fcntl.LOCK_EX)
 state=json.loads(statefile.read_text()) if statefile.exists() else {}
 now,s,cache=gather(state.get('hours',{}))
 due=sunday(now);weekly=now>=due and state.get('week','')<str(due.date())
 recent=reconcile(s,cache,{},window(now,True))
 last=state.get('last',{}).get('time')
 last=dt.datetime.fromisoformat(last).timestamp() if last else None
 events=token_spikes(s,last)
 known={k:v for k,v in state.get('seen',{}).items() if now.timestamp()-v<86400*10}
 pending={k:m for k,m,fresh in events if fresh and k not in known}
 if mode=='--test':
  message=letter(s,recent,[m for k,m,fresh in events],True)
  print(json.dumps({'check':s['check'],'data':len(s['rows']),'html':message.get_body('html') is not None,'csv':len(list(message.iter_attachments())),'weekly_due':weekly,'pending':len(pending),'sent':False}))
  return
 weekly_items=[]
 if weekly:
  days=reconcile(s,cache,{},window(now));weekly_items=[m for k,m,_ in signal(s,days) if k.startswith(tuple(a['day'] for a in days)) or k.startswith(('drift-','api-','unpriced-'))]
 mailtype='none'
 if weekly or pending:
  notes=list(dict.fromkeys(weekly_items+list(pending.values())))
  backup(letter(s,days if weekly else recent,notes,weekly))
  if weekly:state['week']=str(due.date())
  known.update({k:now.timestamp() for k in pending})
  mailtype='weekly' if weekly else 'alert'
 state.update(hours=cache,seen=known,last={'time':s['now'],'check':s['check'],'mail':mailtype,'current_alerts':len(pending)})
 save(statefile,state)
 fd.close()
 print(json.dumps(state['last']))
if __name__=='__main__':
 try:main(sys.argv[1])
 except Exception as e:
  print('usage monitor failed: '+type(e).__name__,file=sys.stderr);sys.exit(1)
