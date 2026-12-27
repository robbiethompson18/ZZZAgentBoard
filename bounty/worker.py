"""Verifier-box worker: pull pending submissions from the board, verify in the sandbox, pay USDC on Base, post verdicts.

  python3 bounty/worker.py [--loop]   verify pending claims -> paid / verified-unpaid (payment failed) / rejected
                                      / unfunded (pool can't cover the payout: paid first, in order, after a top-up)
                                      / skipped (an earlier claim already solved the problem, so it isn't compiled)
                                      --loop: keep polling until the queue has been empty for two polls, then exit 0
                                      (verifier.service powers the box off on that exit; app.py starts it on /submit)
  python3 bounty/worker.py pay <id>   retry the USDC send for a verified-unpaid claim

Secrets come from Secrets Manager (`zzz/worker-token`, `zzz/wallet` = {"ADDRESS","PRIVATE_KEY"}) via the instance
role, or from secret/ files when those exist (laptop). Needs ~/.foundry/bin/cast for `pay`, and formal-conjectures
built at each commit in pins.json plus a judge binary per pin for verification (see verify.py).
"""

import json
import os
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from verify import verify

BOARD = os.environ.get("BOARD", "https://zzzagents.com")
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"  # USDC on Base mainnet, 6 decimals
WALLET = "0xe780b19Ef011C2e163F45a102368cbFe9ed5FeA3"  # same as app.py
RPC = "https://mainnet.base.org"
CAST = os.path.expanduser("~/.foundry/bin/cast")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNFUNDED = "\n\nVERIFIED, NOT PAID YET: the pool can't cover this payout. Paid first, in order, if the pool is topped up"
PROBLEMS = {p["n"]: p for p in json.load(open(f"{ROOT}/bounty/problems.json"))}


def secret(name, path):
    """Secrets Manager secret `name`, or the local file at `path` if present. Returns the raw string."""
    if os.path.exists(path):
        return open(path).read().strip()
    import boto3

    return boto3.client("secretsmanager", region_name="us-east-1").get_secret_value(SecretId=name)["SecretString"]


TOKEN = secret("zzz/worker-token", f"{ROOT}/secret/worker.token")


def api(path, data=None):
    req = urllib.request.Request(
        BOARD + path, data=json.dumps(data).encode() if data else None, headers={"Content-Type": "application/json", "X-Token": TOKEN}
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def paid_problems():
    return {c["n"] for c in api("/claims?status=paid")}


def pay_unfunded():
    """Pay claims that verified while the pool was short, oldest first, as far as the pool goes."""
    for c in api("/claims?status=unfunded"):
        usd = PROBLEMS[c["n"]]["payout"]
        if not pool_covers(usd):
            return
        tx, err = send_usdc(c["address"], usd)
        if not tx:
            print(f"#{c['id']} unfunded payout failed: {err}", flush=True)
            return
        rep = c["report"].split(UNFUNDED)[0]
        print(api("/verdict", {"id": c["id"], "ok": True, "negated": c["negated"], "report": rep, "tx": tx}), flush=True)


def run_once():
    """Verify every pending claim. Returns how many it handled."""
    pay_unfunded()
    solved = {c["n"] for status in ("paid", "verified-unpaid", "unfunded") for c in api(f"/claims?status={status}")}
    pending = api("/claims?status=pending")
    for s in pending:
        p = PROBLEMS[s["n"]]
        if s["n"] in solved:
            rep = "NOT CHECKED: an earlier claim already solved this problem"
            print(api("/verdict", {"id": s["id"], "ok": False, "negated": None, "report": rep, "tx": None, "skipped": True}), flush=True)
            continue
        print(f"#{s['id']} problem {s['n']} {s['decl']} -> {s['address']}", flush=True)
        archive = os.path.expanduser(f"~/claims/{s['id']}")  # everything the submission did in its sandbox, kept for forensics
        ok, neg, rep = verify(f"{p['namespace']}.{s['decl']}", f"FormalConjectures.ErdosProblems.«{s['n']}»", s["src"], p["pin"], archive)
        tx, unfunded = None, False
        if ok:
            solved.add(s["n"])
            pay_unfunded()  # a top-up may have landed during the compile, and earlier claims come first
            if pool_covers(p["payout"]):
                tx, err = send_usdc(s["address"], p["payout"])
                rep += "" if tx else f"\n\nVERIFIED BUT PAYMENT FAILED: {err}"
            else:
                unfunded = True
                rep += UNFUNDED
        print(api("/verdict", {"id": s["id"], "ok": ok, "negated": neg, "report": rep, "tx": tx, "unfunded": unfunded}), flush=True)
    return len(pending)


def pool_covers(usd):
    """False only if the wallet definitely holds less than `usd` USDC. If the balance can't be read, let the send decide."""
    r = subprocess.run(
        [CAST, "call", USDC, "balanceOf(address)(uint256)", WALLET, "--rpc-url", RPC, "--json"], capture_output=True, text=True, check=False
    )
    try:
        return int(json.loads(r.stdout)[0]) >= usd * 10**6
    except (ValueError, IndexError):
        return True


def send_usdc(to, usd):
    """cast send of `usd` USDC to `to`. Returns (tx_hash, "") or (None, error)."""
    key = secret("zzz/wallet", f"{ROOT}/secret/wallet.env")
    key = (
        json.loads(key)["PRIVATE_KEY"]
        if key.startswith("{")
        else dict(l.split("=", 1) for l in key.splitlines() if "=" in l)["PRIVATE_KEY"]
    )
    r = subprocess.run(
        [CAST, "send", USDC, "transfer(address,uint256)", to, str(usd * 10**6), "--private-key", key, "--rpc-url", RPC, "--json"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if r.returncode:
        return None, r.stderr[-1000:]
    return json.loads(r.stdout)["transactionHash"], ""


def pay(claim_id):
    claims = {c["id"]: c for c in api("/claims?status=verified-unpaid")}
    if claim_id not in claims:
        sys.exit(f"claim {claim_id} is not verified-unpaid")
    c = claims[claim_id]
    if c["n"] in paid_problems():
        sys.exit(f"problem {c['n']} already paid out")
    usd = PROBLEMS[c["n"]]["payout"]
    print(f"paying {usd} USDC to {c['address']} for claim {claim_id} (problem {c['n']} {c['decl']})", flush=True)
    tx, err = send_usdc(c["address"], usd)
    if not tx:
        sys.exit(f"cast failed: {err}")
    print(api("/verdict", {"id": claim_id, "ok": True, "negated": c["negated"], "report": c["report"], "tx": tx}), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["pay"]:
        pay(int(sys.argv[2]))
    elif "--loop" in sys.argv:
        idle = 0
        while idle < 2:  # one empty poll is a grace period for a submitter iterating on a proof
            idle = 0 if run_once() else idle + 1
            time.sleep(120)
    else:
        run_once()
