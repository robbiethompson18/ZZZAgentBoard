"""Verify a Lean submission against a pinned formal-conjectures declaration, in two sandboxed steps.

verify(decl, module, src, pin) -> (ok, negated, report). pin: key into pins.json, a formal-conjectures commit with its Lean version.

1. compile: `lean -o Submission.olean` in a throwaway container: no network, read-only toolchain and oleans, non-root,
   memory/pid/time caps. Everything it prints is untrusted and is only echoed back to the submitter as the report.
   Plain runc, not gVisor: an escape is worth the wallet balance, which is kept small on purpose, and gVisor's private
   page cache put the mmapped Mathlib oleans inside the memory cap (OOM on the 8GB box).
2. judge: `judge/` (trusted, depends on core Lean only) loads the olean in a second container that sees nothing else
   from step 1, replays every declaration through a fresh kernel, and checks `solution`'s type and axioms against the
   pinned declaration. Only its JSON verdict decides anything. See judge/Judge.lean and docs/lean-verifier-sandbox.md.

SANDBOX=none runs both steps directly on the host: local dev only (the macOS toolchain can't run in a linux container).
"""

import json
import os
import shutil
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PINS = json.load(open(os.path.join(HERE, "pins.json")))
TIMEOUT = 1200
SANDBOX = os.environ.get("SANDBOX", "docker")
IMAGE = "zzz-sandbox"  # ubuntu:24.04 + libgmp10, built in verifier-userdata.sh


def pin_paths(pin):
    """(formal-conjectures checkout, Lean toolchain, judge binary) for a pin. Oleans only load in the Lean that wrote them, so each pin has its own judge."""
    p = PINS[pin]
    return (
        os.path.expanduser(f"~/repos/{p['dir']}"),
        os.path.expanduser(f"~/.elan/toolchains/leanprover--lean4---v{p['lean']}"),
        os.path.join(HERE, f"judges/{pin}/.lake/build/bin/judge"),
    )


def mounts(pin):
    """Host paths -> container paths. The toolchain is mounted at the same path it has on the host so the judge's
    `findSysroot` (which resolves `lean` on PATH) and LEAN_PATH agree without rewriting."""
    fc_dir, toolchain, _ = pin_paths(pin)
    return {fc_dir: "/fc", toolchain: toolchain}


def lean_path(scratch, pin):
    """LEAN_PATH as `lake env` computes it, with host prefixes swapped for container ones; scratch last so nothing in it can shadow a trusted module."""
    raw = subprocess.run(
        ["lake", "env", "printenv", "LEAN_PATH"], cwd=pin_paths(pin)[0], capture_output=True, text=True, check=True
    ).stdout.strip()
    parts = raw.split(":") + [scratch]
    if SANDBOX == "none":
        return ":".join(parts)
    return ":".join(next((p.replace(h, c, 1) for h, c in mounts(pin).items() if p.startswith(h)), p) for p in parts)


def run(cmd, scratch, env, timeout, pin):
    """Run cmd with scratch as cwd/writable dir, sandboxed unless SANDBOX=none. Returns (returncode, output)."""
    if SANDBOX == "none":
        r = subprocess.run(cmd, cwd=scratch, env={**os.environ, **env}, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, r.stdout + r.stderr
    name = "zzz-" + os.path.basename(scratch)
    docker = [
        "docker", "run", "--rm", "--name", name, "--network", "none", "--read-only", "--user", "1000:1000",
        "--memory", "7g", "--memory-swap", "7g", "--pids-limit", "256", "--tmpfs", "/tmp:size=512m",
        "--security-opt", "no-new-privileges", "--cap-drop", "ALL", "-w", "/work", "-v", f"{scratch}:/work",
    ]  # fmt: skip
    for h, c in mounts(pin).items():
        docker += ["-v", f"{h}:{c}:ro"]
    for k, v in env.items():
        docker += ["-e", f"{k}={v}"]
    try:
        r = subprocess.run(docker + [IMAGE] + cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True, check=False)
        raise
    return r.returncode, r.stdout + r.stderr


def verify(decl, module, src, pin, archive=None):
    """archive: directory to keep both scratch dirs and full logs in afterwards (forensics), else they are deleted."""
    _, toolchain, judge = pin_paths(pin)
    work = tempfile.mkdtemp(prefix="sub-")
    judge_dir = tempfile.mkdtemp(prefix="judge-")
    os.chmod(work, 0o777)
    os.chmod(judge_dir, 0o777)
    # Where each scratch dir appears to the process running in it.
    W = "/work" if SANDBOX != "none" else None
    try:
        with open(f"{work}/Submission.lean", "w") as f:
            f.write(src)
        try:
            rc, out = run(
                [f"{toolchain}/bin/lean", f"--root={W or work}", "-DmaxHeartbeats=4000000", "-o", "Submission.olean", "Submission.lean"],
                work,
                {"LEAN_PATH": lean_path(W or work, pin)},
                TIMEOUT,
                pin,
            )
        except subprocess.TimeoutExpired:
            return False, False, f"compile timeout after {TIMEOUT}s"
        open(f"{work}/compile.log", "w").write(out)
        if rc != 0 or not os.path.exists(f"{work}/Submission.olean"):
            return False, False, "compile failed:\n" + out[-4000:]
        # Only the olean crosses into the judge. Anything else the compile step wrote to its scratch dir stays behind.
        shutil.copy(f"{work}/Submission.olean", judge_dir)
        shutil.copy(judge, judge_dir)
        try:
            rc, out = run(
                [f"{W or judge_dir}/judge", module, decl],
                judge_dir,
                {"LEAN_PATH": lean_path(W or judge_dir, pin), "PATH": f"{toolchain}/bin:/usr/bin:/bin"},
                600,
                pin,
            )
        except subprocess.TimeoutExpired:
            return False, False, "judge timeout"
        open(f"{judge_dir}/judge.log", "w").write(out)
        try:
            v = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return False, False, "judge produced no verdict:\n" + out[-2000:]
        if not v["ok"]:
            return False, False, v["error"][-4000:]
        return True, v["negated"], f"ok ({'refutation' if v['negated'] else 'proof'}) axioms={sorted(v['axioms'])}"
    finally:
        for d in (work, judge_dir):
            if archive:
                os.makedirs(archive, exist_ok=True)
                shutil.move(d, archive)
            else:
                shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    import sys

    ok, neg, rep = verify(sys.argv[1], sys.argv[2], open(sys.argv[3]).read(), sys.argv[4])
    print("PASS" if ok else "FAIL", "refutation" if neg else "", "\n", rep)
    sys.exit(0 if ok else 1)
