"""List public evidence that an open, full-price bounty already has a Lean proof somewhere. Prints JSON, changes nothing.

  python3 bounty/public_proofs.py [--since YYYY-MM-DD]

A problem with a public proof should pay 1 USDC, not 5: set its `payout` to 1 and `public_proof` to the proof's URL in
problems.json. This only finds candidates. Most hits are partial results, so someone has to read each one and decide
whether it proves a listed declaration (or its negation) in full. Record each decision in proof_checks.json, as
{"<url>": "<n>: yes|no, why"}, so the same hit isn't read twice: hits already in that file are left out.

Sources: the `formal_proof` tags on formal-conjectures main, Left to Solve's proofs/ (same declaration names as ours),
the Palomar archive's repo names, and Lean repos on GitHub named after the problem that were created since --since
(default: 10 days ago). Needs the `gh` CLI, logged in. Solved problems and problems already at 1 USDC are skipped.
"""

import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOARD = "https://zzzagents.com"
FC = "https://raw.githubusercontent.com/google-deepmind/formal-conjectures/main/FormalConjectures/ErdosProblems"
LTS = "lefttosolve2/open-math-agents"


def gh(*args):
    for _ in range(2):  # a request sometimes stalls forever, so give up after 90 s and try once more
        try:
            r = subprocess.run(["gh", "api", *args], capture_output=True, text=True, check=False, timeout=90)
            return r.stdout if r.returncode == 0 else None
        except subprocess.TimeoutExpired:
            pass
    return None


def numbers(text):
    """Erdős problem numbers a repo name or description is about: erdos-838, Erdos_19, "Erdős Problem #30"."""
    return {int(n) for n in re.findall(r"erd[oő]s[-_ ]?(?:problems?[-_ ]?)?#?0*(\d+)(?!\d)", text, re.IGNORECASE)}


def claimed():
    """Problem numbers that have a pending or verified claim. Never reprice these: the worker pays at today's price."""
    token = open(f"{ROOT}/secret/worker.token").read().strip()
    taken = set()
    for status in ("pending", "paid", "unfunded", "verified-unpaid"):
        req = urllib.request.Request(f"{BOARD}/claims?status={status}", headers={"X-Token": token})
        taken |= {c["n"] for c in json.loads(urllib.request.urlopen(req, timeout=30).read())}
    return taken


def tagged_solved(p):
    """Declarations of problem `p` that formal-conjectures main links to a formal proof."""
    try:
        src = urllib.request.urlopen(f"{FC}/{p['n']}.lean", timeout=30).read().decode()
    except OSError:
        return []
    hits = []
    for d in p["decls"]:
        m = re.search(rf"^(?:theorem|lemma)\s+{re.escape(d)}(?=[\s:({{\[])", src, re.MULTILINE)
        attrs = src[src.rfind("@[", 0, m.start()) : m.start()] if m else ""
        hits += [(f"{url} ({d})", "formal-conjectures main links this proof") for url in re.findall(r'formal_proof[^"]*"([^"]+)"', attrs)]
    return hits


def left_to_solve(p):
    names = [f"{p['namespace']}.{d}.lean" for d in p["decls"]]
    return [
        (f"https://github.com/{LTS}/blob/main/proofs/{n}", "Left to Solve proof file")
        for n in names
        if gh(f"repos/{LTS}/contents/proofs/{n}", "--jq", ".size")
    ]


def repos(since):
    """(url, description, text to match) for every Palomar archive repo and every recent GitHub repo with erdos in its name."""
    found = []
    out = gh(
        "--paginate", "orgs/PalomarArchive/repos?per_page=100&type=public", "--jq", '.[] | [.html_url, .name, .description // ""] | @tsv'
    )
    for line in (out or "").splitlines():
        url, name, desc = line.split("\t")
        found.append((url, desc, f"{name} {desc}"))
    day = datetime.date.fromisoformat(since)
    while day <= datetime.date.today():  # one search per day: the API stops at 1000 results and allows 30 searches a minute
        for page in range(1, 11):
            q = f"q=erdos in:name language:Lean created:{day}"
            out = gh("-X", "GET", "search/repositories", "-f", q, "-f", "per_page=100", "-f", f"page={page}")
            if out is None:
                sys.exit(f"GitHub search failed for {day}: run again in a minute")
            items = json.loads(out)["items"]
            found += [(it["html_url"], it["description"] or "", it["name"]) for it in items]
            if len(items) < 100:
                break
        day += datetime.timedelta(days=1)
        time.sleep(2)
    return found


if __name__ == "__main__":
    since = sys.argv[sys.argv.index("--since") + 1] if "--since" in sys.argv else str(datetime.date.today() - datetime.timedelta(days=10))
    seen = json.load(open(f"{ROOT}/bounty/proof_checks.json"))
    taken = claimed()
    todo = [p for p in json.load(open(f"{ROOT}/bounty/problems.json")) if p["payout"] > 1 and p["n"] not in taken]
    evidence = {p["n"]: [] for p in todo}
    with ThreadPoolExecutor(16) as pool:
        for p, hits in zip(todo, pool.map(lambda p: tagged_solved(p) + left_to_solve(p), todo)):
            evidence[p["n"]] += hits
    for url, desc, text in repos(since):
        for n in numbers(text) & evidence.keys():
            evidence[n].append((url, desc[:200]))
    new = {n: [{"url": u, "note": note} for u, note in dict(hits).items() if u not in seen] for n, hits in evidence.items()}
    decls = {p["n"]: [f"{p['namespace']}.{d}" for d in p["decls"]] for p in todo}
    print(json.dumps([{"n": n, "decls": decls[n], "hits": hits} for n, hits in sorted(new.items()) if hits], indent=1, ensure_ascii=False))
