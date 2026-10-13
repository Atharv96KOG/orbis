#!/bin/sh
# Orbis platform demo: Stages 1-4 end to end on a fixture repo, with live prices.
#
#   demo/platform/start.sh chatbot   port 8008: a chat app; egress logs, a cost allocation, a 30-day usage export
#   demo/platform/start.sh agent     port 8009: a tool-calling agent + structured extraction + embeddings (usage detection);
#                                    a hosted endpoint is the answer, so Phases 5-6 take the endpoint path
#   demo/platform/start.sh pipeline  port 8010: a steady, high-volume claims pipeline whose data must stay in the
#                                    customer's own cloud account: ready for its own GPUs, so Phases 5-6 size them
#   demo/platform/start.sh aetherion port 8015: Aetherion's own repos (Aetherion/, checked out beside this repo, not
#                                    committed) with SYNTHETIC traffic shaped after its model config (see the generator)
#
# State (database, object store, a local credential key) lives in orbis-data/demo-<name>/, which git ignores.
# The first run loads live prices (network) and runs every stage; later runs just restart the server.
# Delete orbis-data/demo-<name>/ to start over. Stop: pkill -f orbis.serve
set -e
NAME="${1:-chatbot}"
HERE="$(cd "$(dirname "$0")" && pwd)"; R="$(cd "$HERE/../.." && pwd)"; cd "$R"
TWIN=true; TERRAFORM="{enabled: false}"  # each demo is mapped from its repo alone, unless it says otherwise
case "$NAME" in
  chatbot) PORT=8008; SERVICE=chatbot; LOCK=any; REPO="$R/tests/fixtures/detect/py-openai-chatbot/repo"
           EVIDENCE="--evidence egress_logs=$HERE/chatbot/egress.jsonl --evidence cost_allocation=$HERE/chatbot/allocation.json" ;;
  agent)   PORT=8009; SERVICE=support-agent; LOCK=recommended; REPO="$HERE/agent/repo"; EVIDENCE="" ;;
  pipeline) PORT=8010; SERVICE=claims-pipeline; LOCK=recommended; REPO="$HERE/pipeline/repo"; EVIDENCE="" ;;
  aetherion) PORT=8015; SERVICE=aetherion; LOCK=recommended; REPO="${AETHERION_ROOT:-$R/Aetherion}"; EVIDENCE=""
           # the graph comes from nebula, Aetherion's whole cloud IaC (read as .tf files; terraform itself never runs);
           # the repos are still where models are found, but aren't mapped (Helm templates aren't YAML)
           export ORBIS_GRAPH_HIDE_ROOTS="${ORBIS_GRAPH_HIDE_ROOTS-terraform:nebula/gcp/integrations/gmail}"
           TWIN=false; TERRAFORM="{enabled: true, repository_url: https://github.com/CalfusAgentFoundry/nebula,
    roots: [$REPO/nebula/aws/terraform, $REPO/nebula/gcp/terraform, $REPO/nebula/gcp/integrations/gmail]}" ;;
  *) echo "usage: $0 chatbot|agent|pipeline|aetherion"; exit 2 ;;
esac
# DEMO_PORT and DEMO_COPY run a second copy of a demo beside the first, on its own port and data folder
PORT="${DEMO_PORT:-$PORT}"
IN="$HERE/$NAME"; D="$R/orbis-data/demo-$NAME${DEMO_COPY:+-$DEMO_COPY}"; mkdir -p "$D"
export PATH="$R/.venv/bin:$PATH" ORBIS_DATABASE_URL="sqlite:///$D/orbis.db" ORBIS_OBJECT_STORE="$D/objects"
cat > "$D/config.yaml" <<EOF
output: $D/out
connectors:
  aws: {enabled: false}
  terraform: $TERRAFORM
  github: {enabled: false}
  twin:
    enabled: $TWIN
    root: $REPO
EOF
# a local key that encrypts stored credentials (an OpenRouter key for quality checks); made once, kept beside the data
[ -f "$D/credential.key" ] || python -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > "$D/credential.key"
chmod 600 "$D/credential.key"; export ORBIS_CREDENTIAL_KEYS="$(cat "$D/credential.key")"
pkill -f "orbis.serve --config $D/config.yaml" 2>/dev/null || true
i=0; while pgrep -f "orbis.serve --config $D/config.yaml" > /dev/null; do  # the old server must be gone, not just quiet
  i=$((i+1)); [ $i -gt 30 ] && { echo "the old server won't stop"; exit 1; }; sleep 1; done
i=0; while lsof -nP -iTCP:"$PORT" -sTCP:LISTEN > /dev/null 2>&1; do  # the old socket must be released too
  i=$((i+1)); [ $i -gt 15 ] && { echo "port $PORT is held by something else; stop it first"; exit 1; }; sleep 1; done
# shellcheck disable=SC2086  # EVIDENCE is a list of flags
nohup python -m orbis.serve --config "$D/config.yaml" --name "$SERVICE" --port "$PORT" $EVIDENCE > "$D/serve.log" 2>&1 &
SERVER=$!; B="http://127.0.0.1:$PORT"
i=0; until curl -sf -o /dev/null "$B/api/me"; do
  i=$((i+1)); kill -0 $SERVER 2>/dev/null || { echo "the server exited; see $D/serve.log"; exit 1; }
  [ $i -gt 120 ] && { echo "server didn't start; see $D/serve.log"; exit 1; }; sleep 1; done
P=$(curl -s "$B/api/projects" | python -c "import sys,json;print(json.load(sys.stdin)['projects'][0]['id'])")
status() { curl -s "$B/api/projects/$P" | python -c "import sys,json;print({s['stage']:s['status'] for s in json.load(sys.stdin)['rail']}['$1'])"; }
if [ "$(status simulated)" != "complete" ]; then
  echo "first run: loading live prices and running stages 2-6 ..."
  python -m orbis.platform.pricing refresh > /dev/null
  echo "  prices loaded"
  curl -s -X PUT "$B/api/projects/$P/evidence/usage_export?name=usage.csv" --data-binary @"$IN/usage.csv" > /dev/null
  # per-request token counts, so request sizes are measured (routing needs them); SYNTHETIC sample, see the generator
  # demos whose synthetic gateway log is too big to commit write it into their data folder first
  [ -f "$IN/make_demo_data.py" ] && python "$IN/make_demo_data.py" "$D" > /dev/null
  [ -f "$D/gateway-sample.SYNTHETIC.jsonl" ] && curl -s -X PUT "$B/api/projects/$P/evidence/gateway_logs?name=gateway-sample.SYNTHETIC.jsonl" --data-binary @"$D/gateway-sample.SYNTHETIC.jsonl" > /dev/null
  # the customer's answers (e.g. data must stay in their own account), as an assumptions file
  [ -f "$IN/assumptions.json" ] && curl -s -X PUT "$B/api/projects/$P/evidence/assumptions?name=assumptions.json" --data-binary @"$IN/assumptions.json" > /dev/null
  [ -f "$IN/gateway-sample.SYNTHETIC.jsonl" ] && curl -s -X PUT "$B/api/projects/$P/evidence/gateway_logs?name=gateway-sample.SYNTHETIC.jsonl" --data-binary @"$IN/gateway-sample.SYNTHETIC.jsonl" > /dev/null
  run() {
    body='{}'; [ -n "$2" ] && body="$2"
    out=$(curl -s -w ' HTTP%{http_code}' -X POST "$B/api/projects/$P/stages/$1/runs" -H 'content-type: application/json' -d "$body")
    case "$out" in *HTTP202) ;; *) echo "  $1 refused: $out"; exit 1;; esac
    i=0; until [ "$(status "$1")" = "complete" ] || [ "$(status "$1")" = "failed" ]; do
      i=$((i+1)); [ $i -gt 300 ] && { echo "  $1 timed out"; exit 1; }; sleep 1; done
    echo "  $1: $(status "$1")"
  }
  run profiled; run roi_assessed; run shortlisted
  # chatbot: the first option of the first workload. agent: a self-hosted option on the biggest API bill, on one kind of
  # GPU, bought or reserved first: where measuring and sizing decide the most money (Phases 5-6). A hosted endpoint
  # may still be cheaper; Phase 4 shows that.
  C=$(curl -s "$B/api/projects/$P/shortlist" | LOCK=$LOCK python -c "
import json, os, sys
groups = json.load(sys.stdin)['shortlist']['groups']
api = {g['workload']: g['candidates'][0]['cost_usd_per_month']['total']['p50'] for g in groups}
cands = [c | {'w': g['workload']} for g in groups for c in g['candidates'] if c['kind'] != 'frontier_api']
if os.environ['LOCK'] == 'recommended':  # what Phase 4 recommends for the biggest bill
    g = max(groups, key=lambda g: api[g['workload']])
    rec = (g.get('recommendation') or {}).get('candidate_id')
    picked = [c for c in cands if c['id'] == rec and c['kind'] != 'frontier_api']
    cands = picked + [c for c in cands if c not in picked]
elif os.environ['LOCK'] == 'self_host':
    rank = lambda c: (c['kind'] != 'self_host', -api[c['w']], len(c['hardware']) != 1,
                      c['acquisition'] not in ('buy', 'reserved_1y', 'reserved_3y'), c['cost_usd_per_month']['total']['p50'])
    cands = sorted(cands, key=rank)
print(cands[0]['id'])")
  run locked "{\"params\":{\"candidate_id\":\"$C\"}}"
  run registered; run simulated
fi
echo "Orbis ($NAME) is up: $B   phases: $B/#view=phases   stop: pkill -f orbis.serve"
