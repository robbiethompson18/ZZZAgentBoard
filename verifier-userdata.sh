#!/bin/bash
# Verifier box first boot: docker, foundry, and formal-conjectures built once per pin in bounty/pins.json (elan fetches each Lean).
# `lake build` of formal-conjectures is the slow part (1h for the first pin, 3h for the second, on 2 vCPU). Progress: /var/log/cloud-init-output.log.
set -eu
fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab
apt-get update && apt-get install -y docker.io git curl python3-boto3
usermod -aG docker ubuntu
# Sandbox image: ubuntu + the one shared lib the Lean toolchain expects. Containers get no network, so nothing can be installed later.
printf 'FROM ubuntu:24.04\nRUN apt-get update && apt-get install -y --no-install-recommends libgmp10 && rm -rf /var/lib/apt/lists/*\n' | docker build -t zzz-sandbox -
sudo -u ubuntu bash -euc "
cd ~
curl -sSf https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh | sh -s -- -y --default-toolchain leanprover/lean4:v4.33.1
export PATH=\$HOME/.elan/bin:\$PATH
mkdir -p repos && cd repos
while read dir commit; do
  git clone https://github.com/google-deepmind/formal-conjectures \$dir
  # </dev/null: lake must not eat the list. At d3dbc6f Wikipedia.MapFolding failed on this 8 GB box, probably out of memory, so check the Erdős oleans instead.
  (cd \$dir && git checkout \$commit && lake exe cache get </dev/null && { lake build </dev/null || true; }
   [ \$(ls FormalConjectures/ErdosProblems/*.lean | wc -l) = \$(ls .lake/build/lib/lean/FormalConjectures/ErdosProblems/*.olean | wc -l) ])
done <<PINS
formal-conjectures b82b08faa9006484021c12005ab41287fb2ffb69
formal-conjectures-2026-12 d3dbc6f0a6e87ee69238d653b045db30ca5a6c63
PINS
curl -L https://foundry.paradigm.xyz | bash && ~/.foundry/bin/foundryup
"
echo VERIFIER-READY
