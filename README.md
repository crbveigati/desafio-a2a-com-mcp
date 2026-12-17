# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio **A Ponte** (MBA Engenharia de Software com IA, curso de MCP e A2A), feita sobre o starter
[devfullcycle/desafio-a2a-com-mcp](https://github.com/devfullcycle/desafio-a2a-com-mcp).

São dois processos separados, em Python, que conversam só por HTTP:

| Processo | Pasta | Porta / endpoint | Papel |
|---|---|---|---|
| Servidor MCP `central-de-salas` | [`servidor-mcp/servidor.py`](servidor-mcp/servidor.py) | `7301`, Streamable HTTP em `/mcp` | 3 tools (`listar_salas`, `consultar_disponibilidade`, `reservar_sala`), o resource `politica://uso` e o ciclo de MRTR na reserva |
| Agente `Central de Salas` | [`agente/agente.py`](agente/agente.py) | `7300`, A2A JSON-RPC em `/a2a`, card em `/.well-known/agent-card.json` | host MCP por dentro, servidor A2A v1.0 por fora, sem LLM |

**Stack e versões travadas** ([`pyproject.toml`](pyproject.toml) com `==` e [`uv.lock`](uv.lock) para as transitivas):
Python ≥ 3.11 (testado em 3.12), `mcp==2.3.0` (SDK oficial do MCP na v2, revisão `2026-07-28` da spec),
`starlette==1.10.0`, `uvicorn==0.58.0`, `httpx==0.29.0`, `pydantic==2.14.4`. Nenhum SDK de provedor de LLM.
O validador continua rodando com o `python3` do sistema, sem dependência.

`dados/`, `validador/` e `exemplos/` estão intactos em relação ao starter.

## Como rodar

Pré-requisitos: Python 3.11+ e [uv](https://docs.astral.sh/uv/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`).

```bash
git clone https://github.com/crbveigati/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
uv sync --frozen                      # cria .venv com as versões do uv.lock
```

O servidor MCP exige a chave de integridade do `requestState` em `REQUEST_STATE_SECRET`
(mínimo 32 bytes; sem ela, ou com menos, o processo se recusa a subir). **Gere a sua, não existe valor no repositório:**

```bash
export REQUEST_STATE_SECRET="$(python3 -c "import secrets; print(secrets.token_hex(32))")"
```

Para que um `requestState` continue válido depois de reiniciar o servidor, reinicie no **mesmo terminal**
(ou exporte o mesmo valor): a chave é o que permite verificar o estado, e ela não fica em disco.

Terminal 1, servidor MCP (o stderr dele é o instrumento de depuração: cada request aparece com método, id e `traceparent`):

```bash
uv run python servidor-mcp/servidor.py
```

Terminal 2, agente:

```bash
uv run python agente/agente.py
```

Terminal 3, validador (com os dois processos recém-iniciados):

```bash
curl -s http://localhost:7300/.well-known/agent-card.json
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Variáveis opcionais (os padrões são os do enunciado): `MCP_HOST`/`MCP_PORT`/`MCP_PATH` (`127.0.0.1`/`7301`/`/mcp`),
`AGENTE_HOST`/`AGENTE_PORT` (`127.0.0.1`/`7300`), `AGENTE_URL_PUBLICA` (URL anunciada no card) e `MCP_URL`
(onde o agente encontra o servidor, `http://127.0.0.1:7301/mcp`).

**Fluxo do avaliador inteiro num comando.** [`verificar-fluxo.sh`](verificar-fluxo.sh) sobe os dois processos, roda o validador,
mostra no stderr do servidor o `tools/list` antes do `tools/call` com o trace-id do validador e o par inicial/retry com ids diferentes.
Depois **reinicia os dois processos** e percorre os passos 7 a 13: pausa com `sala-fusca, sala-mirante`, escolha, recusa, `FAILED`,
`requestState` adulterado, retry depois de reiniciar o servidor MCP e `-32021`:

```bash
bash verificar-fluxo.sh
```

> Por que reiniciar entre o passo 4 e o 7: as reservas vivem em memória, e o próprio validador ocupa `sala-fusca` e
> `sala-mirante` das 14h às 15h de 03/11 (verificações 30 e 33). Nos mesmos processos, o pedido do passo 7 não teria
> alternativa e terminaria em `Sem alternativas disponiveis no intervalo`, que é o comportamento correto da regra.

## Onde a ponte acontece

A ponte está em [`agente/agente.py`](agente/agente.py), na classe `Ponte`. O agente fala MCP com um cliente cru
(`ClienteMCP.request`, linha 99), **sem callback de elicitation**, de modo que o resultado `input_required` volta inteiro para
a ponte em vez de ser respondido sozinho. Em `Ponte._tratar_resultado` (linha 299), quando o `resultType` é `input_required`,
o agente pega a única entrada de `inputRequests`, guarda chave, enum, nome da tool, argumentos e o `requestState` numa
`Pendencia` ligada ao id daquela Task (`self.pendencias[t.id] = ...`, linha 317) e passa a Task para `TASK_STATE_INPUT_REQUIRED`
com a mensagem exata `alternativas: <ids na ordem do enum>`. O caminho de volta está em `Ponte._continuar` (linha 341):
o `SendMessage` com `taskId` e `escolha=<id>` vira `{"action": "accept", "content": {"sala": <id>}}` (ou `{"action": "decline"}`
para `escolha=recusar`; escolha fora do enum mantém a pausa e repete a lista), e o agente repete o `tools/call` original com
**id JSON-RPC novo** (todo request do `ClienteMCP` gera o seu), `inputResponses` com a mesma chave e o `requestState` ecoado byte a byte (linha 370).
Do lado do servidor, [`servidor-mcp/servidor.py`](servidor-mcp/servidor.py), `reservar_sala` (linha 266) termina a primeira
rodada com um `InputRequiredResult` montado por `pedir_escolha` (linha 217), e o retry entra em `retomar_reserva` (linha 281),
que reconstrói o pedido a partir do próprio `requestState`.

Detalhes do lado host MCP: a cada Task o agente faz `tools/list` (descoberta em runtime, os argumentos saem do `inputSchema`
anunciado), lê `politica://uso` e extrai a versão da primeira linha (vai no campo `politica` do artifact), e só então chama a tool.
Todo request leva no `_meta` `protocolVersion`, `clientInfo`, `clientCapabilities: {"elicitation": {"form": {}}}` e, quando o
cliente A2A mandou o header `traceparent`, um `traceparent` com **o mesmo trace-id e span-id novo**; e leva os headers espelhados
`MCP-Protocol-Version`, `Mcp-Method` e, em `tools/call`/`resources/read`, `Mcp-Name`.

## Decisões técnicas

**Proteção do `requestState`.** Uso o utilitário do próprio SDK: `MCPServer(request_state_security=RequestStateSecurity(keys=[segredo], ttl=900, bind_principal=None))`
(`servidor.py`, linha 179). O `RequestStateBoundary` do SDK sela todo `requestState` que sai e verifica todo que volta, antes de qualquer handler:
- **AEAD AES-256-GCM** com chave derivada por HKDF-SHA256 do `REQUEST_STATE_SECRET` (o enunciado aceita HMAC ou AEAD; aqui o conteúdo além de íntegro é cifrado). O token tem prefixo de versão `v1.` e fingerprint da chave amarrados como dado associado.
- O envelope selado carrega `iat`/`exp`, método, nome da tool, **digest dos argumentos** e audiência (nome do servidor). Adulterar um caractere, apresentar o estado expirado, em outra tool ou com argumentos diferentes dá `-32602 Invalid or expired requestState` com HTTP 400 (o motivo real vai só para o log do servidor). Ou seja, no item "argumentos adulterados no retry" o servidor segue o caminho de **rejeitar o estado**; e, por defesa em profundidade, `retomar_reserva` usa os valores selados (`pedido` dentro do estado), nunca os argumentos reenviados.
- O texto claro que eu selo é `{"v":1,"pedido":{sala,inicio,fim,responsavel},"opcoes":[...]}`: tudo que é preciso para concluir. O servidor **não guarda nada** entre o `input_required` e o retry, então um retry depois de reiniciar o processo funciona (passo 12 do `verificar-fluxo.sh`). Na retomada, a escolha precisa estar entre as `opcoes` seladas e a sala ainda precisa estar livre; se foi ocupada entre as rodadas, o servidor pergunta de novo com as alternativas atuais.
- Chave: só de `REQUEST_STATE_SECRET` (`carregar_segredo`, linha 55), em hex (64 caracteres = 32 bytes) ou texto com pelo menos 32 bytes. Nenhum segredo no código ou no repositório; `.env` está no `.gitignore`.
- `bind_principal=None` porque não há autenticação (fora de escopo); o handle não é autenticação.

**Validade:** 15 minutos (`REQUEST_STATE_TTL_SEGUNDOS = 15 * 60`, linha 44), dentro da faixa de 5 a 30 exigida.

**Por que `InputRequiredResult` explícito e não `Resolve(...)`/`Elicit`.** O SDK oferece dois caminhos de MRTR. Comecei pelos resolvers
(`Annotated[ElicitationResult[...], Resolve(fn)]`), que geram exatamente o wire dos exemplos, mas a docstring de
`mcp/server/mcpserver/resolve.py` diz: *"Resolver bodies may re-run on every round; a recorded outcome is consulted only when the body asks its
question again"*. Como o enum das alternativas depende das reservas em memória, depois de um restart do servidor (reservas zeradas) o resolver
renderizava outra pergunta e respondia `input_required` de novo em vez de concluir, quebrando o passo 12. Com `InputRequiredResult` +
`ctx.input_responses`/`ctx.request_state` (também de primeira classe no SDK, e selado pelo mesmo `RequestStateBoundary`), o pedido e as
opções viajam no estado e a conclusão não depende do processo. A checagem de capability é feita na hora de pedir a elicitation: sem
`elicitation.form` no `_meta` daquele request, o servidor responde `-32021` com `data.requiredCapabilities = {"elicitation": {"form": {}}}` e HTTP 400.

**O que vem do SDK sem código meu:** `-32602` + HTTP 400 quando falta `protocolVersion` ou `clientCapabilities` no `_meta` (o SDK não infere nada
de request anterior: o transporte 2026-07-28 é um POST autocontido, sem `initialize` nem `Mcp-Session-Id`), `-32020` quando um header espelhado não
bate com o corpo, `-32602` para tool e resource inexistentes, `inputSchema`/`outputSchema` gerados dos type hints, `structuredContent` + bloco de texto
com o mesmo JSON. Os erros de execução usam `ToolError` com as mensagens exatas (o SDK prefixa `Error executing tool <nome>:`, aceito pelo enunciado).
O log de cada request no stderr (método, id, alvo, `traceparent` do `_meta` e se é retry) é um middleware ASGI de leitura (`LogDeRequests`, linha 333).

**Estado das Tasks.** Em memória, no processo do agente: `Ponte.tarefas` (id → `Tarefa` com `contextId`, estado, mensagem de status, histórico e
artifacts) e, separado, `Ponte.pendencias` (id da Task → `Pendencia`). O `requestState` só existe na `Pendencia`, que nunca é serializada:
não aparece no card, no artifact, no histórico nem em mensagem alguma (verificação 34), e o agente nunca o abre ou interpreta. Cada Task tem um
`asyncio.Lock`, e como a pendência é chaveada pelo id da Task, duas Tasks pausadas ao mesmo tempo retomam cada uma com o seu estado (verificação 33).
A Task passa por `TASK_STATE_SUBMITTED` → `TASK_STATE_WORKING` → (`INPUT_REQUIRED` →`WORKING`)* → `COMPLETED`/`CANCELED`/`FAILED` (transições no stderr do
agente). Estado terminal é definitivo: `SendMessage` com `taskId` de Task terminal recebe erro JSON-RPC `-32004` (UnsupportedOperationError do A2A v1.0);
Task inexistente recebe `-32001` (TaskNotFoundError). `isError` da tool vira `TASK_STATE_FAILED` com a mensagem da tool no histórico.

**A2A sem SDK.** O lado A2A é JSON-RPC 2.0 sobre HTTP escrito à mão em Starlette, seguindo a forma v1.0 dos exemplos de `exemplos/wire/`
(`supportedInterfaces[].protocolBinding = "JSONRPC"`, `protocolVersion = "1.0"`, `ROLE_USER`/`ROLE_AGENT`, `TASK_STATE_*`, resultado `{"task": ...}`).
Com ~100 linhas o contrato fica inteiro à vista, e streaming/push estão fora de escopo (`capabilities` declara `false`).

**Sem LLM.** O pedido é casado por regex (`reservar sala=... inicio=... fim=... responsavel=...`) e a continuação por `escolha=<valor>`. O agente não
tem regra de sala: conflito, política e alternativas são decisão do servidor MCP. O mesmo pedido produz sempre o mesmo resultado (verificação 36).

## Saída do validador

Última execução, com os dois processos recém-iniciados, em 16/12/2026 às 22:23 (horário de Brasília, UTC-3); código de saída 0:

```text
trace-id desta execucao: 9d4b46e849c1e9c33e71130d48bfbb5e
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

No stderr do servidor MCP dessa mesma execução, o primeiro request do agente (ids `req-*`) é o `tools/list`, com o trace-id que o validador imprimiu:

```text
[mcp] metodo=tools/list id=req-1430a9b0f34f alvo=- traceparent=00-9d4b46e849c1e9c33e71130d48bfbb5e-0a0cb49ac56a6a27-01 retry=nao
[mcp] metodo=resources/read id=req-f3a20a1d7fc4 alvo=politica://uso traceparent=00-9d4b46e849c1e9c33e71130d48bfbb5e-954c5ea4e8bd5843-01 retry=nao
[mcp] metodo=tools/call id=req-8268698f4ba5 alvo=reservar_sala traceparent=00-9d4b46e849c1e9c33e71130d48bfbb5e-e7115c41ba4cf26c-01 retry=nao
```
