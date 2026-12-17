#!/usr/bin/env bash
# Percorre o Fluxo do avaliador de ponta a ponta com processos recem-iniciados:
# validador (36 verificacoes) + passos manuais 5 a 13 (log, pausa, retomada,
# recusa, FAILED, requestState adulterado, restart do servidor MCP, -32021).
#
# Uso, a partir da raiz do repo, com REQUEST_STATE_SECRET exportado:
#   bash verificar-fluxo.sh
set -euo pipefail
cd "$(dirname "$0")"
: "${REQUEST_STATE_SECRET:?exporte REQUEST_STATE_SECRET antes (veja o README)}"

LOGS=$(mktemp -d)
MCP=http://localhost:7301/mcp
A2A=http://localhost:7300/a2a
TP="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

subir_mcp() { uv run python servidor-mcp/servidor.py >>"$LOGS/mcp.log" 2>&1 & echo $! >"$LOGS/mcp.pid"; }
subir_agente() { uv run python agente/agente.py >>"$LOGS/agente.log" 2>&1 & echo $! >"$LOGS/agente.pid"; }
esperar() { for _ in $(seq 1 50); do curl -s -m 2 -o /dev/null -X POST "$1" && return 0; sleep 0.2; done; echo "nao subiu: $1"; exit 1; }
parar() { pkill -P "$(cat "$LOGS/mcp.pid")" 2>/dev/null; pkill -P "$(cat "$LOGS/agente.pid")" 2>/dev/null; kill "$(cat "$LOGS/mcp.pid")" "$(cat "$LOGS/agente.pid")" 2>/dev/null || true; }
trap parar EXIT

subir_mcp; subir_agente
esperar http://localhost:7300/.well-known/agent-card.json
esperar http://localhost:7301/mcp

echo "== validador"
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301 | tee "$LOGS/validador.txt"
TRACE=$(head -1 "$LOGS/validador.txt" | awk '{print $NF}')

echo "== passo 5: no stderr do servidor MCP, tools/list antes do primeiro tools/call do agente, com o trace-id do validador"
grep "\[mcp\] metodo=" "$LOGS/mcp.log" | grep "$TRACE" | head -4

echo "== passo 6: par de tools/call (inicial e retry) de uma reserva pausada, ids diferentes"
grep "\[mcp\] metodo=tools/call" "$LOGS/mcp.log" | grep "$TRACE" | grep "id=req-" | sed -n 2,3p

echo "== reiniciando os dois processos: o validador ocupou fusca e mirante das 14h as 15h"
parar; sleep 1
for _ in $(seq 1 50); do curl -s -m 1 -o /dev/null -X POST "$MCP" || break; sleep 0.2; done
subir_mcp; subir_agente
esperar http://localhost:7300/.well-known/agent-card.json
esperar "$MCP"

rpc() { curl -s "$A2A" -H "Content-Type: application/json" -H "traceparent: $TP" -d "$1"; }
send() { # texto [taskId]
  local extra=""; [ -n "${2:-}" ] && extra=",\"taskId\":\"$2\""
  rpc "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"SendMessage\",\"params\":{\"message\":{\"messageId\":\"msg-$RANDOM\",\"role\":\"ROLE_USER\",\"parts\":[{\"text\":\"$1\"}]$extra}}}"
}
campo() { python3 -c "import json,sys; d=json.load(sys.stdin); t=(d.get('result') or {}).get('task') or {}; print($1)"; }

echo "== passo 7: sala-garagem 14h-15h (corpo do exemplo 08) pausa com alternativas"
R=$(curl -s "$A2A" -H "Content-Type: application/json" -H "traceparent: $TP" \
  -d "$(python3 -c "import json; print(json.dumps(json.load(open('exemplos/wire/08-a2a-send-message.json'))['request']['body']))")")
TASK=$(echo "$R" | campo "t['id']"); echo "$R" | campo "t['status']['state'], t['status']['message']['parts'][0]['text']"

echo "== passo 8: escolha=sala-mirante e GetTask"
send "escolha=sala-mirante" "$TASK" >/dev/null
rpc "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"GetTask\",\"params\":{\"id\":\"$TASK\"}}" | campo "t['status']['state'], t['artifacts'][0]['name'], t['artifacts'][0]['parts'][0]['text']"

echo "== passo 9: de novo, e escolha=recusar"
R=$(send "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty")
TASK=$(echo "$R" | campo "t['id']"); echo "$R" | campo "t['status']['state'], t['status']['message']['parts'][0]['text']"
send "escolha=recusar" "$TASK" | campo "t['status']['state']"

echo "== passo 10: sala inexistente"
send "reservar sala=sala-inexistente inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Doc" | campo "t['status']['state'], [p['text'] for m in t['history'] for p in m['parts']]"

mcp_call() { # corpo-json
  curl -s -w " http=%{http_code}" "$MCP" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
    -H "MCP-Protocol-Version: 2026-07-28" -H "Mcp-Method: tools/call" -H "Mcp-Name: reservar_sala" -d "$1"
}
CORPO03=$(python3 -c "import json; print(json.dumps(json.load(open('exemplos/wire/03-tools-call-conflito-input-required.json'))['request']['body']))")

echo "== passo 11: requestState adulterado"
R=$(mcp_call "$CORPO03"); R=${R% http=*}
python3 - "$R" >"$LOGS/retry.json" <<'PY'
import json, sys
r = json.loads(sys.argv[1])["result"]
chave = next(iter(r["inputRequests"]))
enum = r["inputRequests"][chave]["params"]["requestedSchema"]["properties"]["sala"]["enum"]
corpo = json.load(open("exemplos/wire/04-tools-call-retry.json"))["request"]["body"]
corpo["id"] = 41
corpo["params"]["inputResponses"] = {chave: {"action": "accept", "content": {"sala": enum[0]}}}
corpo["params"]["requestState"] = r["requestState"]
print(json.dumps(corpo))
PY
python3 - "$LOGS/retry.json" >"$LOGS/retry-adulterado.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1])); s = c["params"]["requestState"]
i = len(s) // 2
c["params"]["requestState"] = s[:i] + ("A" if s[i] != "A" else "B") + s[i + 1:]
c["id"] = 42
print(json.dumps(c))
PY
mcp_call "$(cat "$LOGS/retry-adulterado.json")"; echo

echo "== passo 12: retry valido depois de reiniciar o servidor MCP"
pkill -P "$(cat "$LOGS/mcp.pid")" 2>/dev/null || true; kill "$(cat "$LOGS/mcp.pid")" 2>/dev/null || true
for _ in $(seq 1 50); do curl -s -m 1 -o /dev/null -X POST "$MCP" || break; sleep 0.2; done
subir_mcp; esperar "$MCP"
mcp_call "$(cat "$LOGS/retry.json")"; echo

echo "== passo 13: o mesmo conflito sem elicitation nas capabilities"
mcp_call "$(echo "$CORPO03" | python3 -c "import json,sys; c=json.load(sys.stdin); c['params']['_meta']['io.modelcontextprotocol/clientCapabilities']={}; print(json.dumps(c))")"; echo

echo "== logs em $LOGS"
