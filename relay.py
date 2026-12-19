#!/usr/bin/env python3
"""Watch relay: polls Slack and Linear every N minutes and posts a content-free
hint to a PR in a private repo. The public log never shows message content,
channel names, people or ids."""
import json, os, sys, time, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

CFG = json.loads(os.environ["RELAY_CONFIG"])
SLACK = os.environ["SLACK_USER_TOKEN"]
LINEAR = os.environ["LINEAR_API_KEY"]
GH = os.environ["INBOX_TOKEN"]
REPO, PR = CFG["inbox_repo"], int(CFG["inbox_pr"])
ME = CFG["slack_user_id"]
TZ = ZoneInfo(CFG.get("timezone", "Europe/Berlin"))
INTERVAL = int(CFG.get("interval_minutes", 15)) * 60
RUN_LIMIT = int(CFG.get("run_minutes", 340)) * 60
ACTIVE_FROM, ACTIVE_UNTIL = int(CFG.get("active_from", 9)), int(CFG.get("active_until", 24))
MAX_LOOKBACK = timedelta(days=3)
MARK = "relay-ts:"
GH_HEADERS = {"Authorization": f"Bearer {GH}", "Accept": "application/vnd.github+json",
              "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "watch-relay"}


def log(msg):
    print(f"{datetime.now(timezone.utc):%H:%M:%S} {msg}", flush=True)


def http(method, url, headers, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def slack(method, **params):
    url = f"https://slack.com/api/{method}?" + urllib.parse.urlencode(params)
    for _ in range(3):
        try:
            res = http("GET", url, {"Authorization": f"Bearer {SLACK}"})
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After", "5")))
                continue
            raise RuntimeError(f"slack {method} http {e.code}")
        if not res.get("ok"):
            raise RuntimeError(f"slack {method} {res.get('error')}")
        return res
    raise RuntimeError(f"slack {method} rate limited")


def linear(query, variables):
    headers = {"Authorization": LINEAR, "Content-Type": "application/json", "User-Agent": "watch-relay"}
    try:
        res = http("POST", "https://api.linear.app/graphql", headers, {"query": query, "variables": variables})
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"linear http {e.code}")
    if res.get("errors"):
        raise RuntimeError("linear " + str(res["errors"][0].get("message", "error"))[:120])
    return res["data"]


def github(method, path, data=None):
    try:
        return http(method, f"https://api.github.com{path}", GH_HEADERS, data)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"github http {e.code}")


def counts(m, mode):
    if not m.get("user") or m.get("user") == ME or m.get("bot_id"):
        return False
    if m.get("subtype") not in (None, "thread_broadcast", "file_share"):
        return False
    return mode == "all" or f"<@{ME}>" in (m.get("text") or "")


def count_channel(ch, wm_ts, oldest):
    n = 0
    for m in slack("conversations.history", channel=ch["id"], limit=100).get("messages", []):
        if float(m.get("ts", 0)) > wm_ts and counts(m, ch["mode"]):
            n += 1
        if float(m.get("latest_reply", 0) or 0) > wm_ts:
            rep = slack("conversations.replies", channel=ch["id"], ts=m["ts"], oldest=oldest, limit=200)
            for r in rep.get("messages", []):
                if r.get("ts") != m.get("ts") and float(r.get("ts", 0)) > wm_ts and counts(r, ch["mode"]):
                    n += 1
    return n


def slack_identity():
    res = slack("auth.test")
    return f"Slack token: workspace {res.get('team')}, user {res.get('user')} ({res.get('user_id')})"


def collect_slack(wm, hits, errors):
    wm_ts, oldest, watched = wm.timestamp(), f"{wm.timestamp():.6f}", set()
    for ch in CFG["slack_channels"]:
        watched.add(ch["id"])
        try:
            n = count_channel(ch, wm_ts, oldest)
        except RuntimeError as e:
            errors.append(f"{ch['label']}: {str(e).split()[-1]}")
            continue
        if n:
            hits[f"Slack - {ch['label']}"] = n
    query = CFG.get("mention_query", f"<@{ME}>")
    try:
        res = slack("search.messages", query=query, sort="timestamp", sort_dir="desc", count=20)
        n = sum(1 for m in res.get("messages", {}).get("matches", [])
                if float(m.get("ts", 0)) > wm_ts and m.get("user") != ME
                and (m.get("channel") or {}).get("id") not in watched)
        if n:
            hits["Slack - mention in another channel"] = n
    except RuntimeError as e:
        errors.append(f"mention search: {str(e).split()[-1]}")


Q_NOTIF = """query($ts: DateTimeOrDuration!) {
  notifications(first: 50, filter: {createdAt: {gt: $ts}}) {
    nodes { actor { isMe } ... on IssueNotification { issue { identifier } } } } }"""
Q_COMMENTS = """query($ts: DateTimeOrDuration!, $team: String!) {
  comments(first: 50, filter: {createdAt: {gt: $ts}, user: {isMe: {eq: false}},
                               issue: {team: {key: {eq: $team}}}}) {
    nodes { issue { identifier } } } }"""
Q_NEW_ISSUES = """query($ts: DateTimeOrDuration!, $team: String!) {
  issues(first: 50, filter: {createdAt: {gt: $ts}, team: {key: {eq: $team}}}) {
    nodes { identifier creator { isMe } } } }"""


def collect_linear(wm, hits):
    ts = wm.strftime("%Y-%m-%dT%H:%M:%SZ")

    def add(key):
        hits[key] = hits.get(key, 0) + 1

    for n in linear(Q_NOTIF, {"ts": ts})["notifications"]["nodes"]:
        if (n.get("actor") or {}).get("isMe"):
            continue
        add(f"Linear - {(n.get('issue') or {}).get('identifier', 'notification')}")
    for team in CFG.get("linear_teams", []):
        for c in linear(Q_COMMENTS, {"ts": ts, "team": team})["comments"]["nodes"]:
            add(f"Linear - {(c.get('issue') or {}).get('identifier', team)} (comment)")
        for i in linear(Q_NEW_ISSUES, {"ts": ts, "team": team})["issues"]["nodes"]:
            if not (i.get("creator") or {}).get("isMe"):
                add(f"Linear - {i['identifier']} (new)")


def collect(wm):
    hits, errors = {}, []
    for part in (collect_slack, collect_linear):
        try:
            part(wm, hits, errors) if part is collect_slack else part(wm, hits)
        except RuntimeError as e:
            errors.append(str(e))
        except Exception as e:
            errors.append(type(e).__name__)
    return hits, errors


def last_mark():
    comments = github("GET", f"/repos/{REPO}/issues/comments?sort=created&direction=desc&per_page=50")
    for c in comments or []:
        if c.get("issue_url", "").endswith(f"/issues/{PR}") and MARK in (c.get("body") or ""):
            stamp = c["body"].split(MARK, 1)[1].split("-->", 1)[0].strip()
            return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return None


def post(hits, errors, since, now, test):
    lines = [f"- {k}: {v}" for k, v in sorted(hits.items())] or ["- nothing new"]
    if errors:
        lines.append(f"- relay errors (check the relay log): {', '.join(errors)}")
    head = "TEST round" if test else "New activity"
    body = (f"**{head}** since {since.astimezone(TZ):%d.%m %H:%M}, checked {now.astimezone(TZ):%H:%M} (Berlin)\n\n"
            + "\n".join(lines))
    if test:
        try:
            body += "\n\n" + slack_identity()
        except RuntimeError as e:
            body += f"\n\nSlack token check failed: {str(e).split()[-1]}"
    if not test:
        body += f"\n\n<!-- {MARK} {now:%Y-%m-%dT%H:%M:%SZ} -->"
    github("POST", f"/repos/{REPO}/issues/{PR}/comments", {"body": body})


def is_active(now):
    h = now.astimezone(TZ).hour
    if ACTIVE_FROM < ACTIVE_UNTIL:
        return ACTIVE_FROM <= h < ACTIVE_UNTIL
    return h >= ACTIVE_FROM or h < ACTIVE_UNTIL  # window crosses midnight, e.g. 6 to 2


def main():
    test = "--test" in sys.argv
    started = time.monotonic()
    try:
        wm = last_mark()
    except RuntimeError as e:
        log(f"start: {e}")
        wm = None
    while True:
        now = datetime.now(timezone.utc)
        if test or is_active(now):
            since = now - timedelta(hours=24) if test else max(wm or now - timedelta(minutes=15), now - MAX_LOOKBACK)
            hits, errors = collect(since)
            log(f"round ok, hits={sum(hits.values())}, errors={len(errors)}")
            try:
                if test or hits:
                    post(hits, errors, since, now, test)
                    if not test:
                        wm = now
            except RuntimeError as e:
                log(f"post failed: {e}")
        else:
            log("quiet hours")
        if test or time.monotonic() - started + INTERVAL > RUN_LIMIT:
            return
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()