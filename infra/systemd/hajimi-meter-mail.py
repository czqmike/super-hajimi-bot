#!/usr/bin/python3
"""Check AstrBot usage and send deduplicated Token spike alerts only."""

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

import smtplib,ssl,stat,fcntl,hashlib,html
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
def send_alert(msg=None,test=False):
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


def alert_message(notes):
    if not notes:
        raise ValueError('missing token spike')
    msg = EmailMessage()
    msg['Subject'] = '【哈基米bot】机器人 Token 用量突增'
    title = '机器人 Token 用量突增（北京时间）'
    msg.set_content('\n'.join([title, *notes]))
    details = ''.join('<li>' + html.escape(note) + '</li>' for note in notes)
    msg.add_alternative('<html lang="zh-CN"><body><strong>' + title +
                        '</strong><ul>' + details + '</ul></body></html>', subtype='html')
    return msg


def gather(cache):
 raw=emit()
 now=dt.datetime.fromisoformat(raw['now']).astimezone(TZ)
 rows=raw['rows'];api=raw['api']
 s={'now':now.isoformat(),'rows':rows,'check':{'error':'unavailable'}}
 if 'error' not in api:
  series={dt.datetime.fromtimestamp(ts/1000,TZ).strftime('%Y-%m-%d %H'):int(n) for ts,n in api['hourly']}
  if len(series)==169 and min(series.values())>=0 and max(series)==now.strftime('%Y-%m-%d %H') and sum(series.values())==api['tokens']:
   cutoff=(now-dt.timedelta(days=16)).strftime('%Y-%m-%d')
   cache.update({h:n for h,n in series.items() if h!=max(series)})
   cache={h:n for h,n in cache.items() if h>=cutoff}
   covered=[r for r in rows if r[0][:13] in series]
   s['check']={'api_tokens':api['tokens'],'db_tokens':sum(sum(r[4:7]) for r in covered),
               'api_calls':api['calls'],'db_calls':sum(r[3] for r in covered)}
 return now,s,cache

def token_spikes(s, since):
 # Two adjacent rolling hours. Incomplete observations stay silent.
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

def check_usage(dry_run):
    statefile = W / 'run.json'
    state = json.loads(statefile.read_text()) if statefile.exists() else {}
    now, snapshot, cache = gather(state.get('hours', {}))
    last = state.get('last', {}).get('time')
    since = dt.datetime.fromisoformat(last).timestamp() if last else None
    known = {k: v for k, v in state.get('seen', {}).items() if now.timestamp() - v < 86400 * 10}
    pending = {k: note for k, note, fresh in token_spikes(snapshot, since)
               if fresh and k not in known}
    if dry_run:
        return dict(check=snapshot['check'], data=len(snapshot['rows']),
                    pending=len(pending), sent=False)
    if pending:
        send_alert(alert_message(list(pending.values())))
        known.update({k: now.timestamp() for k in pending})
    result = dict(time=snapshot['now'], check=snapshot['check'],
                  mail='alert' if pending else 'none', current_alerts=len(pending))
    state.update(hours=cache, seen=known, last=result)
    save(statefile, state)
    return result


def main(mode):
    os.umask(0o077)
    if mode == '--smtp-check':
        send_alert(test=True)
        print('SMTP TLS and NOOP OK. No message sent.')
        return
    if mode == '--test':
        result = check_usage(dry_run=True)
    elif mode == '--run':
        with (W / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = check_usage(dry_run=False)
    else:
        raise ValueError('mode')
    print(json.dumps(result))


if __name__=='__main__':
 try:main(sys.argv[1])
 except Exception as e:
  print('usage monitor failed: '+type(e).__name__,file=sys.stderr);sys.exit(1)
