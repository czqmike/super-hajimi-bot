#!/usr/bin/python3
"""Daily successful root login audit for the Ubuntu host, read-only apart from its ledger."""
import argparse
import datetime as dt
import fcntl
import gzip
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

TZ = dt.timezone(dt.timedelta(hours=8))
STATE = Path("/var/lib/hajimi-root-audit")
SMTP = Path("/etc/hajimi-napcat-guardian/smtp.json")
TAT = Path("/usr/local/qcloud/tat_agent/log")
SENDER = os.environ["AUDIT_SENDER"]
TO = os.environ["AUDIT_TO"]
OVERLAP = 600
GRACE = 15
SSH = ("sshd", "sshd-session", "sshd-auth")
TAGS = SSH + ("login", "remote", "xrdp-sesman", "dropbear")
AUTH = re.compile(r"^(\S+)\s+\S+\s+([\w.-]+)(?:\[(\d+)\])?:\s+(.*)$")
ACCEPT = re.compile(r"^Accepted (\S+) for root from (\S+)(?: port (\d+))?(?:\s|$)")
PAM = re.compile(r"^pam_\w+\((sshd|login|remote|xrdp-sesman|dropbear):session\): session opened for user root(?:\(uid=0\))?(?:\s|$)")
WEB = re.compile(r"^([^|]+)\|src/tssh/pty/unix\.rs:\d+\|INFO\|=>call_utmpx\s+tty:/dev/(pts/\d+),\s*user:root,\s*pid:(\d+),\s*sid:\d+,\s*type:LOGIN\s*$")
FP = re.compile(r"SHA256:[a-zA-Z0-9/+]{43}=?")
DAY = 86400

def stamp(s):
    s = re.sub(r"([.,])\d+(?=[+-]\d\d:\d\d|Z|$)", "", s)
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return int((t if t.tzinfo else t.replace(tzinfo=TZ)).timestamp())

def display(seconds):
    return dt.datetime.fromtimestamp(seconds, TZ).isoformat(timespec="seconds")

def addr(s):
    try:
        return str(ipaddress.ip_address(s.split("%", 1)[0]))
    except ValueError:
        return "-"

def event(t, kind, pid, ip="-", port="-", method="-", fp="-", tty="-"):
    return dict(t=t, kind=kind, pid=int(pid or 0), ip=ip, port=port,
                method=method, fingerprint=fp, tty=tty)

def parse_login(t, tag, pid, message):
    if tag not in TAGS:
        return None
    if tag in SSH:
        m = ACCEPT.match(message)
        if m:
            fp = FP.search(message)
            method = m[1] if re.fullmatch(r"[a-zA-Z0-9@./_-]{1,48}", m[1]) else "other"
            return event(t, "ssh", pid, addr(m[2]), m[3] or "-", method, fp[0] if fp else "-")
        if re.match(r"^Accepted .* for root(?:\s|$)", message):
            return event(t, "ssh", pid)
    if tag == "dropbear" and re.search(r"auth succeeded for ['\"]?root['\"]? from ", message):
        return event(t, "ssh", pid, method="dropbear")
    if PAM.match(message):
        return event(t, "ssh-pam" if tag in SSH else "login-pam", pid)
    if tag == "login" and re.search(r"^ROOT LOGIN (?:ON|FROM)\b", message, re.I):
        return event(t, "login-pam", pid)
    return None

def auth_record(line):
    m = AUTH.match(line)
    if m and m[2] in TAGS:
        return parse_login(stamp(m[1]), m[2], m[3], m[4])
    return None

def terminal_record(line):
    # ip, session type, terminal, and pid are checked against the separate agent log.
    a = [v.strip() for v in re.findall(r"\[([^\]]*)\]", line)]
    if len(a) != 8 or a[0] != "7" or a[3] != "root":
        return None
    t = stamp(a[7])
    tty = a[4] if re.fullmatch(r"(?:pts/|ttyS?|hvc)\d+", a[4]) else "-"
    web = a[5] == "orcaterm" and a[6] in ("0.0.0.0", "::") and tty.startswith("pts/")
    ip = addr(a[6]) if a[6] not in ("0.0.0.0", "::") else addr(a[5])
    return event(t, "orcaterm" if web else "terminal", a[1], ip, tty=tty)

def cloud_record(line):
    m = WEB.match(line)
    if m:
        return event(stamp(m[1]), "tat", m[3], tty=m[2])
    return None

def group_events(events):
    ordered = sorted(events, key=lambda e: e["t"])
    alerts, web, claimed = [], [], set()
    # Prefer the authenticated sshd line to its PAM and terminal copies.
    for e in ordered:
        if e["kind"] != "ssh":
            continue
        if any(x["kind"] == "ssh" and x["pid"] == e["pid"] and
               x["ip"] == e["ip"] and x["port"] == e["port"] and
               abs(x["t"] - e["t"]) <= 2 for x in reversed(alerts[-40:])):
            continue
        alerts.append(e)
    for e in ordered:
        if e["kind"] not in ("ssh-pam", "login-pam"):
            continue
        if e["pid"] and any(x["kind"] in ("ssh", e["kind"]) and e["pid"] == x["pid"] and
                            abs(x["t"] - e["t"]) <= 10 for x in alerts):
            continue
        alerts.append(e)
    cloud = [e for e in ordered if e["kind"] == "tat"]
    for e in ordered:
        if e["kind"] not in ("terminal", "orcaterm"):
            continue
        if e["kind"] == "orcaterm":
            match = next((j for j, x in enumerate(cloud) if j not in claimed and
                          x["pid"] == e["pid"] and e["pid"] > 0 and x["tty"] == e["tty"]
                          and abs(x["t"] - e["t"]) <= 5), None)
            if match is not None:
                claimed.add(match)
                web.append(e)
                continue
        if e["pid"] and any(x["pid"] == e["pid"] and abs(x["t"]-e["t"]) <= 10
                            and x["kind"] in ("ssh", "ssh-pam", "login-pam") for x in alerts):
            continue
        alerts.append(e)
    alerts.extend(x for j, x in enumerate(cloud) if j not in claimed)
    return sorted(alerts, key=lambda e: e["t"]), web

def regular(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("unexpected log type")
    return st

def lines(path):
    regular(path)
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", errors="replace") as f:
        yield from f

def cmd(*args, raw=None):
    proc = subprocess.run(args, input=raw, capture_output=True, timeout=70, check=True,
                          env={"PATH":"/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL":"C","TZ":"UTC"})
    return proc.stdout.decode(errors="replace").splitlines()

def records(start, stop):
    entries = []
    stats = Counter()
    def add(e, key):
        if e and start-12 <= e["t"] <= stop+12:
            entries.append(e)
            stats[key] += 1
    # Read the journal and rsyslog separately, including the non-interactive sessions.
    args = ["/usr/bin/journalctl", "--no-pager", "-o", "json",
            "--output-fields=MESSAGE,SYSLOG_IDENTIFIER,_COMM,_PID,SYSLOG_PID",
            "--since=@"+str(start-12), "--until=@"+str(stop+13)]
    for tag in TAGS:
        args.extend(("-t", tag))
    issues = []
    try:
        for line in cmd(*args):
            if not line.startswith("{"):
                continue
            j = json.loads(line)
            msg = j.get("MESSAGE")
            if isinstance(msg, str):
                tag = j.get("SYSLOG_IDENTIFIER") or j.get("_COMM")
                pid = j.get("SYSLOG_PID") or j.get("_PID")
                pid = pid if str(pid).isdigit() else 0
                add(parse_login(int(j["__REALTIME_TIMESTAMP"])//1000000, tag, pid, msg),"journal")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        issues.append("journal")
    auth_files = sorted(Path("/var/log").glob("auth.log*"))
    for p in auth_files:
        if not re.fullmatch(r"auth\.log(?:\.\d+)?(?:\.gz)?", p.name):
            continue
        try:
            if regular(p).st_mtime < start-120:
                continue
            for line in lines(p):
                if "root" in line:
                    add(auth_record(line), "auth")
        except (OSError, ValueError, EOFError):
            issues.append("auth")
    if not Path("/var/log/auth.log").is_file():
        issues.append("auth")
    for p in sorted(Path("/var/log").glob("wtmp*")):
        if not re.fullmatch(r"wtmp(?:\.\d+)?(?:\.gz)?", p.name):
            continue
        try:
            if regular(p).st_mtime < start-120:
                continue
            if p.suffix == ".gz":
                raw = gzip.decompress(p.read_bytes())
                rows = cmd("/usr/bin/utmpdump",raw=raw)
            else:
                rows = cmd("/usr/bin/utmpdump",str(p))
            for line in rows:
                add(terminal_record(line),"wtmp")
        except (OSError, ValueError, EOFError, subprocess.SubprocessError):
            issues.append("wtmp")
    if not Path("/var/log/wtmp").is_file():
        issues.append("wtmp")
    for p in sorted(TAT.glob("tat_agent.log*")):
        if not re.fullmatch(r"tat_agent\.log(?:\.\d+)?(?:\.gz)?", p.name):
            continue
        try:
            st = regular(p)
            if st.st_uid or st.st_mode & 0o022:
                raise ValueError("untrusted agent log")
            if st.st_mtime < start-120:
                continue
            for line in lines(p):
                if "call_utmpx" in line:
                    add(cloud_record(line),"tat")
        except (OSError, ValueError, EOFError):
            issues.append("tat")
    if not (TAT/"tat_agent.log").is_file():
        issues.append("tat")
    alerts, web = group_events(entries)
    return ([e for e in alerts if start <= e["t"] <= stop],
            [e for e in web if start <= e["t"] <= stop], dict(stats), sorted(set(issues)))

SMTP_HOST = os.environ["MONITOR_SMTP_HOST"]
def smtp_config():
    fd = os.open(SMTP, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf8") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o077:
            raise PermissionError("unsafe mail settings")
        c = json.load(f)
    if not (SENDER and TO and SMTP_HOST and c.get("enabled") and c.get("smtp_host") == SMTP_HOST
            and int(c["smtp_port"]) == 465 and c.get("use_ssl")
            and not c.get("use_starttls") and c.get("username") == SENDER
            and (c.get("from_email") or SENDER) == SENDER and c.get("to_email") == TO):
        raise ValueError("mail settings changed")
    return c

def mail(pending=None):
    config = smtp_config()
    msg = None if pending is None else digest(pending)
    smtp = smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=30, context=ssl.create_default_context())
    try:
        smtp.login(SENDER, config["password"])
        if msg is None:
            if smtp.noop()[0] != 250:
                raise RuntimeError("SMTP health check")
        elif smtp.send_message(msg, from_addr=SENDER, to_addrs=[TO]):
            raise RuntimeError("SMTP refused")
    finally:
        # A failed QUIT after successful DATA does not invalidate SMTP acceptance.
        try:
            smtp.quit()
        except (OSError, smtplib.SMTPException):
            smtp.close()

def digest(pending):
    msg = EmailMessage()
    msg["From"], msg["To"] = SENDER, TO
    msg["Subject"] = f"【哈基米bot】登录告警 · 有 {len(pending)} 条 root 登录记录需核实"
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=SENDER.rsplit("@",1)[-1])
    body = ["服务器记录到需要核实的 root 登录。时间均为北京时间。",
            "请对照自己的登录操作。如果不认识，请通过可信的云控制台保全日志并检查 SSH 授权。", ""]
    kinds = {"ssh":"直接 SSH 登录", "ssh-pam":"SSH 会话开启", "login-pam":"系统登录会话",
             "terminal":"终端登录", "orcaterm":"网页终端记录缺少代理佐证", "tat":"云代理记录缺少系统佐证"}
    for e in pending[:100]:
        body.append(f"{display(e['t'])}  {kinds[e['kind']]}  PID {e['pid']}")
        body.append(f"来源 IP {e['ip']}  端口 {e['port']}  认证 {e['method']}  终端 {e['tty']}")
        if e["fingerprint"] != "-":
            body.append("公钥指纹 " + e["fingerprint"])
        body.append("")
    if len(pending) > 100:
        body.append(f"另有 {len(pending)-100} 条记录。请在服务器上按时间回放审计日志。")
    body.append("已匹配的腾讯云网页终端免报。直接 root SSH 登录始终告警。")
    msg.set_content("\n".join(body))
    return msg

def new_state(floor):
    return {"version":1, "floor":floor, "through":floor,
            "seen":{}, "pending":[], "sent_messages":0}

def save(state):
    fd, filename = tempfile.mkstemp(prefix=".new-", dir=STATE)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(filename, STATE/"state.json")
        d = os.open(STATE, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        Path(filename).unlink(missing_ok=True)

def identity(e):
    return hashlib.sha256(json.dumps(e, sort_keys=True).encode()).hexdigest()

def report(start, stop, alerts, web, stats, issues):
    return {"start":display(start), "end":display(stop), "review":len(alerts),
            "matched_web_terminals":len(web), "sources_with_margin":stats,
            "problems":issues, "review_by_kind":dict(Counter(e["kind"] for e in alerts)),
            "review_by_day":dict(Counter(display(e["t"])[:10] for e in alerts)),
            "web_by_day":dict(Counter(display(e["t"])[:10] for e in web))}

def scan(state, stop):
    if state["version"] != 1 or not state["floor"] <= state["through"] <= stop:
        raise ValueError("invalid checkpoint or clock skew")
    start = max(state["floor"], state["through"] - OVERLAP)
    alerts, web, stats, issues = records(start, stop)
    summary = report(start, stop, alerts, web, stats, issues)
    seen = state["seen"]
    new = 0
    for e in alerts:
        key = identity(e)
        if key not in seen:
            state["pending"].append(e)
            seen[key] = e["t"]
            new += 1
    if not issues:
        state["through"] = stop
    state["seen"] = {k:v for k,v in seen.items() if v >= state["through"] - OVERLAP - 15}
    state["last"] = summary
    summary.update(new=new, sent=0, pending=len(state["pending"]))
    save(state)
    if state["pending"]:
        mail(state["pending"])
        summary.update(sent=len(state["pending"]), pending=0)
        state["pending"] = []
        state["sent_messages"] += 1
        state["last_accepted"] = int(time.time())
        save(state)
    print(json.dumps(summary, sort_keys=True))
    return 1 if issues else 0

def main():
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    for flag in ("run", "preview", "smtp-check"):
        g.add_argument("--" + flag, action="store_true")
    p.add_argument("--since", type=stamp)
    args = p.parse_args()
    if args.since is not None and not args.preview:
        p.error("--since requires --preview")
    if args.smtp_check:
        mail()
        print(json.dumps({"smtp_tls":True, "auth_noop":True, "message_sent":False}))
        return 0
    stop = int(time.time()) - GRACE
    if args.preview:
        start = args.since if args.since is not None else stop - DAY
        if start > stop:
            p.error("empty time window")
        summary = report(start, stop, *records(start, stop))
        print(json.dumps(summary, sort_keys=True))
        return 1 if summary["problems"] else 0
    st = STATE.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_mode & 0o077:
        raise PermissionError("unsafe ledger")
    with (STATE/"lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checkpoint = STATE/"state.json"
        if checkpoint.exists():
            st = regular(checkpoint)
            if st.st_uid or st.st_mode & 0o077:
                raise PermissionError("unsafe checkpoint")
            state = json.loads(checkpoint.read_bytes())
        else:
            state = new_state(stop-DAY)
        return scan(state, stop)

if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except Exception as exc:
        print("root-audit failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
