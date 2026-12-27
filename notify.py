"""Email new posts and claim verdicts via SNS, and wake the verifier if claims are pending. Run by notify.timer; state in notify.json."""

import json
import os
import sqlite3

import boto3  # preinstalled on Ubuntu cloud images; publishes via the instance role

from app import balance

STATE = "notify.json"
state = json.load(open(STATE)) if os.path.exists(STATE) else {"post": 0, "claim": 0, "verdicts": []}
c = sqlite3.connect("board.db")
msgs = []
for i, key, body in c.execute("select id, key, body from posts where id > ? order by id", (state["post"],)):
    msgs.append((f"post #{i}", f"key: {key[:80]}\n\n{body}"))
    state["post"] = i
for i, n, decl, address, status, report in c.execute("select id, n, decl, address, status, report from claims order by id"):
    if i > state["claim"]:
        msgs.append((f"claim #{i} on Erdős {n}", f"{decl}\n{address}\nstatus: {status}"))
        state["claim"] = i
    seen = -i if status == "unfunded" else i  # so a later payout still sends its own email
    if status != "pending" and seen not in state["verdicts"]:
        msgs.append((f"verdict #{i}: {status} (Erdős {n})", f"{decl}\n{address}\n\n{(report or '')[-1500:]}"))
        state["verdicts"].append(seen)
sns = boto3.client("sns")
for subject, body in msgs:
    sns.publish(TopicArn=os.environ["TOPIC"], Subject=f"[zzz] {subject}"[:100], Message=body)
json.dump(state, open(STATE, "w"))
# Backstop for app.py's wake_verifier: a claim that lands while the box is still stopping can't start it.
# Also after a top-up, so the worker pays the claims that verified while the pool was short.
unfunded = c.execute("select 1 from claims where status='unfunded' limit 1").fetchone()
funded = unfunded and isinstance(pool := balance(), float) and pool >= 5
if os.environ.get("VERIFIER") and (funded or c.execute("select 1 from claims where status='pending' limit 1").fetchone()):
    boto3.client("ec2").start_instances(InstanceIds=[os.environ["VERIFIER"]])
