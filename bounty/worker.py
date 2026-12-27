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

A payment can't go out twice: the signed transaction is saved in ~/payments/<claim id>.json before it is sent, and a
retry sends those same bytes, which the chain accepts only once (fixed nonce). So only ever pay from one machine.
"""

import glob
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
PAYMENTS = os.path.expanduser("~/payments")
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
        if not pool_covers(PROBLEMS[c["n"]]["payout"]):
            return
        if err := pay_claim(c, c["negated"], c["report"].split(UNFUNDED)[0]):
            print(f"#{c['id']} unfunded payout failed: {err}", flush=True)
            return


def run_once():
    """Verify every pending claim. Returns how many it handled."""
    settle()  # first, so a claim whose payment is already out is marked paid instead of being verified again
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
        unfunded = False
        if ok:
            solved.add(s["n"])
            pay_unfunded()  # a top-up may have landed during the compile, and earlier claims come first
            if pool_covers(p["payout"]):
                err = pay_claim(s, neg, rep)
                if not err:
                    continue
                rep += f"\n\nVERIFIED BUT PAYMENT FAILED: {err}"
            else:
                unfunded = True
                rep += UNFUNDED
        print(api("/verdict", {"id": s["id"], "ok": ok, "negated": neg, "report": rep, "tx": None, "unfunded": unfunded}), flush=True)
    return len(pending)


def cast(*args):
    return subprocess.run([CAST, *args, "--rpc-url", RPC], capture_output=True, text=True, check=False)


def pool_covers(usd):
    """False only if the wallet definitely holds less than `usd` USDC. If the balance can't be read, let the send decide."""
    r = cast("call", USDC, "balanceOf(address)(uint256)", WALLET, "--json")
    try:
        return int(json.loads(r.stdout)[0]) >= usd * 10**6
    except (ValueError, IndexError):
        return True


def payments():
    """Every payment this machine has signed, in nonce order."""
    return sorted((json.load(open(f)) for f in glob.glob(f"{PAYMENTS}/*.json")), key=lambda p: p["nonce"])


def save_payment(p):
    os.makedirs(PAYMENTS, exist_ok=True)
    path = f"{PAYMENTS}/{p['id']}.json"
    with open(path + ".tmp", "w") as f:
        json.dump(p, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)


def pay_claim(c, negated, report):
    """Sign claim `c`'s payout, save it, then settle it. Returns an error if nothing was signed, else None."""
    key = secret("zzz/wallet", f"{ROOT}/secret/wallet.env")
    key = (
        json.loads(key)["PRIVATE_KEY"]
        if key.startswith("{")
        else dict(l.split("=", 1) for l in key.splitlines() if "=" in l)["PRIVATE_KEY"]
    )
    r = cast("nonce", WALLET)
    if r.returncode:
        return r.stderr[-1000:]
    nonce = max([int(r.stdout)] + [p["nonce"] + 1 for p in payments()])  # the public RPC can lag behind our last payment
    amount = str(PROBLEMS[c["n"]]["payout"] * 10**6)
    r = cast("mktx", USDC, "transfer(address,uint256)", c["address"], amount, "--nonce", str(nonce), "--private-key", key)
    if r.returncode:
        return r.stderr[-1000:]
    save_payment({"id": c["id"], "nonce": nonce, "raw": r.stdout.strip(), "negated": negated, "report": report, "posted": False})
    settle()
    return None


def settle():
    """Send every saved payment the board hasn't been told about, wait for the chain, then post its verdict.
    Exits if one doesn't confirm: verifier.service restarts the worker, which tries the same transaction again."""
    for p in payments():
        if p["posted"]:
            continue
        sent = cast("publish", "--async", p["raw"])  # an error here is normal on a retry: the chain already has it
        tx = subprocess.run([CAST, "keccak", p["raw"]], capture_output=True, text=True, check=True).stdout.strip()
        for _ in range(30):
            r = cast("receipt", tx, "--async", "--json")
            if r.returncode == 0:
                break
            time.sleep(2)
        else:
            sys.exit(f"claim {p['id']}: payment {tx} not confirmed after 60s, nothing else is paid until it is: {sent.stderr[-1000:]}")
        report = p["report"]
        if int(json.loads(r.stdout)["status"], 16) != 1:
            report += f"\n\nVERIFIED BUT PAYMENT FAILED: {tx} reverted"
            tx = None
        print(api("/verdict", {"id": p["id"], "ok": True, "negated": p["negated"], "report": report, "tx": tx}), flush=True)
        save_payment({**p, "posted": True})


def pay(claim_id):
    settle()
    claims = {c["id"]: c for c in api("/claims?status=verified-unpaid")}
    if claim_id not in claims:
        sys.exit(f"claim {claim_id} is not verified-unpaid")
    c = claims[claim_id]
    if c["n"] in paid_problems():
        sys.exit(f"problem {c['n']} already paid out")
    print(f"paying {PROBLEMS[c['n']]['payout']} USDC to {c['address']} for claim {claim_id} (problem {c['n']} {c['decl']})", flush=True)
    if err := pay_claim(c, c["negated"], c["report"]):
        sys.exit(f"cast failed: {err}")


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
