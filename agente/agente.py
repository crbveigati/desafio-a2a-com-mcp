"""Agente Central de Salas: host MCP por dentro, servidor A2A v1.0 por fora.

Sem LLM: o pedido chega em formato fixo e o agente decide por regra. Ele nao
conhece regra de sala: conflito, politica e alternativas sao do servidor MCP.
O agente so traduz protocolo, e a ponte entre os dois mora em Ponte.processar().

Rode a partir da raiz do repositorio:  uv run python agente/agente.py
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL_PUBLICA", f"http://{HOST}:{PORTA}")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")

PROTOCOLO_MCP = "2026-07-28"
CLIENT_INFO = {"name": "agente-central-de-salas", "version": "1.0.0"}
# O agente declara elicitation em form mode em TODO request (nada de sessao).
CAPABILITIES = {"elicitation": {"form": {}}}
TOOL_RESERVA = "reservar_sala"
RECURSO_POLITICA = "politica://uso"

ESTADOS_TERMINAIS = {"TASK_STATE_COMPLETED", "TASK_STATE_CANCELED", "TASK_STATE_FAILED", "TASK_STATE_REJECTED"}

# Codigos de erro A2A v1.0 (binding JSON-RPC)
TASK_NOT_FOUND = -32001
UNSUPPORTED_OPERATION = -32004

PEDIDO = re.compile(r"^\s*reservar\s+sala=(\S+)\s+inicio=(\S+)\s+fim=(\S+)\s+responsavel=(.+?)\s*$")
ESCOLHA = re.compile(r"^\s*escolha=(\S+)\s*$")
TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def log(texto: str) -> None:
    print(f"[agente] {texto}", file=sys.stderr, flush=True)


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


# ---------------------------------------------------------------- trace context


def trace_id_de(cabecalho: str | None) -> str | None:
    if not cabecalho:
        return None
    m = TRACEPARENT.match(cabecalho.strip().lower())
    return m.group(2) if m else None


def traceparent_filho(trace_id: str | None) -> str | None:
    """Mesmo trace-id do cliente A2A, span-id novo para cada request MCP."""
    if not trace_id:
        return None
    return f"00-{trace_id}-{secrets.token_hex(8)}-01"


# ---------------------------------------------------------------- cliente MCP (cru)


class ErroMCP(Exception):
    def __init__(self, codigo: int | None, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem


class ClienteMCP:
    """Cliente MCP minimo sobre Streamable HTTP.

    E cru de proposito: nao tem callback de elicitation, entao um resultado
    input_required volta inteiro para quem chamou (a ponte), em vez de ser
    respondido aqui dentro. Cada request leva o _meta completo e os headers que o
    transporte espelha do corpo, e cada request tem um id JSON-RPC novo.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.http = httpx.AsyncClient(timeout=30.0)

    async def request(self, metodo: str, params: dict[str, Any], *, trace_id: str | None, nome: str | None = None) -> dict:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOLO_MCP,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": CAPABILITIES,
        }
        tp = traceparent_filho(trace_id)
        if tp:
            meta["traceparent"] = tp
        id_rpc = novo_id("req")
        corpo = {"jsonrpc": "2.0", "id": id_rpc, "method": metodo, "params": {**params, "_meta": meta}}
        cabecalhos = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO_MCP,
            "Mcp-Method": metodo,
        }
        if nome is not None:
            cabecalhos["Mcp-Name"] = nome
        log(f"mcp -> {metodo} id={id_rpc} nome={nome or '-'} traceparent={tp or '-'} retry={'sim' if 'requestState' in params else 'nao'}")
        resp = await self.http.post(self.url, json=corpo, headers=cabecalhos)
        dados = self._decodificar(resp)
        if "error" in dados:
            erro = dados["error"] or {}
            raise ErroMCP(erro.get("code"), erro.get("message") or "erro MCP")
        return dados.get("result") or {}

    @staticmethod
    def _decodificar(resp: httpx.Response) -> dict:
        tipo = resp.headers.get("content-type", "")
        if "text/event-stream" in tipo:
            for linha in resp.text.splitlines():
                if linha.startswith("data:"):
                    return json.loads(linha[5:].strip())
            raise ErroMCP(None, "resposta SSE vazia do servidor MCP")
        try:
            return resp.json()
        except ValueError as exc:
            raise ErroMCP(None, f"resposta invalida do servidor MCP (HTTP {resp.status_code})") from exc


# ---------------------------------------------------------------- Task A2A


@dataclass
class Pendencia:
    """O que a Task pausada guarda para retomar o tools/call original.

    request_state fica so aqui, fora do objeto Task: nunca e serializado para o
    cliente A2A, nunca e aberto nem interpretado. E guardado e ecoado.
    """

    chave: str
    campo: str
    opcoes: list[str]
    request_state: str
    nome_tool: str
    argumentos: dict[str, Any]


@dataclass
class Tarefa:
    id: str
    context_id: str
    estado: str = "TASK_STATE_SUBMITTED"
    mensagem_status: dict | None = None
    historico: list[dict] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    trace_id: str | None = None
    politica: str | None = None  # versao lida do resource politica://uso
    trava: asyncio.Lock = field(default_factory=asyncio.Lock)

    def para_wire(self, limite_historico: int | None = None) -> dict:
        status: dict[str, Any] = {"state": self.estado}
        if self.mensagem_status:
            status["message"] = self.mensagem_status
        historico = self.historico if limite_historico is None else self.historico[-limite_historico:] if limite_historico > 0 else []
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": historico,
            "artifacts": self.artifacts,
        }


class ErroA2A(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem


class Ponte:
    """Costura MCP <-> A2A. Estado das Tasks e das pendencias em memoria do processo."""

    def __init__(self, mcp: ClienteMCP) -> None:
        self.mcp = mcp
        self.tarefas: dict[str, Tarefa] = {}
        self.pendencias: dict[str, Pendencia] = {}

    # -- transicoes

    def _transitar(self, t: Tarefa, estado: str, texto: str | None = None) -> None:
        if t.estado in ESTADOS_TERMINAIS:
            raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {t.id} ja esta em estado terminal ({t.estado})")
        log(f"task {t.id}: {t.estado} -> {estado}")
        t.estado = estado
        if texto is not None:
            msg = {
                "messageId": novo_id("msg"),
                "role": "ROLE_AGENT",
                "parts": [{"text": texto}],
                "taskId": t.id,
                "contextId": t.context_id,
            }
            t.mensagem_status = msg
            t.historico.append(msg)

    # -- entrada A2A

    async def send_message(self, params: dict, traceparent: str | None) -> dict:
        mensagem = params.get("message")
        if not isinstance(mensagem, dict) or not isinstance(mensagem.get("parts"), list):
            raise ErroA2A(-32602, "params.message com parts e obrigatorio")
        texto = " ".join(p.get("text", "") for p in mensagem["parts"] if isinstance(p, dict)).strip()
        trace_id = trace_id_de(traceparent)
        task_id = mensagem.get("taskId")

        if task_id:
            t = self.tarefas.get(task_id)
            if t is None:
                raise ErroA2A(TASK_NOT_FOUND, f"Task nao encontrada: {task_id}")
            async with t.trava:
                if t.estado in ESTADOS_TERMINAIS:
                    raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {t.id} ja esta em estado terminal ({t.estado})")
                if t.estado != "TASK_STATE_INPUT_REQUIRED":
                    raise ErroA2A(UNSUPPORTED_OPERATION, f"Task {t.id} nao esta aguardando resposta ({t.estado})")
                t.historico.append({**mensagem, "contextId": mensagem.get("contextId", t.context_id)})
                await self._continuar(t, texto, trace_id or t.trace_id)
                return {"task": t.para_wire()}

        t = Tarefa(id=novo_id("task"), context_id=mensagem.get("contextId") or novo_id("ctx"), trace_id=trace_id)
        self.tarefas[t.id] = t
        t.historico.append(mensagem)
        log(f"task {t.id}: criada em TASK_STATE_SUBMITTED trace_id={trace_id or '-'}")
        async with t.trava:
            await self._iniciar(t, texto)
        return {"task": t.para_wire()}

    def get_task(self, params: dict) -> dict:
        task_id = params.get("id")
        t = self.tarefas.get(task_id) if isinstance(task_id, str) else None
        if t is None:
            raise ErroA2A(TASK_NOT_FOUND, f"Task nao encontrada: {task_id}")
        limite = params.get("historyLength")
        return {"task": t.para_wire(limite if isinstance(limite, int) else None)}

    # -- fluxo

    async def _iniciar(self, t: Tarefa, texto: str) -> None:
        self._transitar(t, "TASK_STATE_WORKING")
        m = PEDIDO.match(texto)
        if not m:
            self._transitar(
                t,
                "TASK_STATE_FAILED",
                "Pedido invalido. Formato: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>",
            )
            return
        pedido = dict(zip(("sala", "inicio", "fim", "responsavel"), m.groups()))
        try:
            # Descoberta em runtime: nada de lista fixa de tools no codigo.
            tools = (await self.mcp.request("tools/list", {}, trace_id=t.trace_id)).get("tools", [])
            tool = next((x for x in tools if x.get("name") == TOOL_RESERVA), None)
            if tool is None:
                raise ErroMCP(None, f"o servidor MCP nao oferece a tool {TOOL_RESERVA}")
            propriedades = (tool.get("inputSchema") or {}).get("properties") or {}
            argumentos = {k: v for k, v in pedido.items() if k in propriedades}
            faltando = [k for k in (tool.get("inputSchema") or {}).get("required", []) if k not in argumentos]
            if faltando:
                raise ErroMCP(None, f"o pedido nao preenche os campos {faltando} da tool {TOOL_RESERVA}")
            # O resource e escolha da aplicacao: o agente le a politica e guarda a versao.
            t.politica = await self._versao_politica(t.trace_id)
            resultado = await self.mcp.request(
                "tools/call", {"name": TOOL_RESERVA, "arguments": argumentos}, trace_id=t.trace_id, nome=TOOL_RESERVA
            )
        except ErroMCP as exc:
            self._transitar(t, "TASK_STATE_FAILED", exc.mensagem)
            return
        self._tratar_resultado(t, resultado, TOOL_RESERVA, argumentos)

    async def _versao_politica(self, trace_id: str | None) -> str | None:
        r = await self.mcp.request("resources/read", {"uri": RECURSO_POLITICA}, trace_id=trace_id, nome=RECURSO_POLITICA)
        for conteudo in r.get("contents", []):
            primeira = (conteudo.get("text") or "").splitlines()[:1]
            if primeira and primeira[0].lower().startswith("versao:"):
                return primeira[0].split(":", 1)[1].strip()
        return None

    def _tratar_resultado(self, t: Tarefa, resultado: dict, nome_tool: str, argumentos: dict) -> None:
        """Traduz o resultado MCP em estado de Task. E AQUI que a ponte acontece."""
        if resultado.get("resultType") == "input_required":
            pedidos = resultado.get("inputRequests") or {}
            if len(pedidos) != 1 or not resultado.get("requestState"):
                self._transitar(t, "TASK_STATE_FAILED", "input_required inesperado do servidor MCP")
                return
            chave, pedido = next(iter(pedidos.items()))
            esquema = (pedido.get("params") or {}).get("requestedSchema") or {}
            campo, opcoes = None, []
            for nome, prop in (esquema.get("properties") or {}).items():
                if "enum" in prop or "const" in prop:
                    campo, opcoes = nome, list(prop.get("enum") or [prop["const"]])
                    break
            if pedido.get("method") != "elicitation/create" or campo is None:
                self._transitar(t, "TASK_STATE_FAILED", "elicitation sem lista de opcoes")
                return
            # Guarda o requestState ligado a ESTA Task, opaco, e pausa.
            self.pendencias[t.id] = Pendencia(chave, campo, opcoes, resultado["requestState"], nome_tool, argumentos)
            self._transitar(t, "TASK_STATE_INPUT_REQUIRED", "alternativas: " + ", ".join(opcoes))
            return

        self.pendencias.pop(t.id, None)
        texto = " ".join(p.get("text", "") for p in resultado.get("content", []) if p.get("type") == "text")
        if resultado.get("isError"):
            self._transitar(t, "TASK_STATE_FAILED", texto or "erro na tool")
            return
        dados = resultado.get("structuredContent") or {}
        if not dados.get("reservado"):
            self._transitar(t, "TASK_STATE_CANCELED", f"Reserva nao realizada: {dados.get('motivo') or 'recusado'}.")
            return
        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": t.politica,
        }
        t.artifacts.append({"artifactId": novo_id("art"), "name": "reserva", "parts": [{"text": json.dumps(reserva)}]})
        self._transitar(t, "TASK_STATE_COMPLETED", f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")

    async def _continuar(self, t: Tarefa, texto: str, trace_id: str | None) -> None:
        p = self.pendencias[t.id]
        m = ESCOLHA.match(texto)
        valor = m.group(1) if m else None
        if valor == "recusar":
            resposta: dict[str, Any] = {"action": "decline"}
        elif valor in p.opcoes:
            resposta = {"action": "accept", "content": {p.campo: valor}}
        else:
            # Escolha fora do enum: a Task continua pausada e repete as alternativas.
            log(f"task {t.id}: escolha invalida {texto!r}, mantendo INPUT_REQUIRED")
            msg = {
                "messageId": novo_id("msg"),
                "role": "ROLE_AGENT",
                "parts": [{"text": "alternativas: " + ", ".join(p.opcoes)}],
                "taskId": t.id,
                "contextId": t.context_id,
            }
            t.mensagem_status = msg
            t.historico.append(msg)
            return

        self._transitar(t, "TASK_STATE_WORKING")
        # Retry do tools/call original: id JSON-RPC novo (gerado no cliente), a mesma
        # chave do inputRequests e o requestState ecoado byte a byte.
        params = {
            "name": p.nome_tool,
            "arguments": p.argumentos,
            "inputResponses": {p.chave: resposta},
            "requestState": p.request_state,
        }
        try:
            resultado = await self.mcp.request("tools/call", params, trace_id=trace_id, nome=p.nome_tool)
        except ErroMCP as exc:
            self.pendencias.pop(t.id, None)
            self._transitar(t, "TASK_STATE_FAILED", exc.mensagem)
            return
        self._tratar_resultado(t, resultado, p.nome_tool, p.argumentos)


# ---------------------------------------------------------------- HTTP

CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [{"url": f"{URL_PUBLICA}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}

ponte = Ponte(ClienteMCP(MCP_URL))


async def agent_card(_: Request) -> JSONResponse:
    return JSONResponse(CARD)


def erro_rpc(id_rpc: Any, codigo: int, mensagem: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_rpc, "error": {"code": codigo, "message": mensagem}})


async def a2a(request: Request) -> JSONResponse:
    try:
        corpo = await request.json()
    except Exception:
        return erro_rpc(None, -32700, "Parse error")
    if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0" or not isinstance(corpo.get("method"), str):
        return erro_rpc(corpo.get("id") if isinstance(corpo, dict) else None, -32600, "Invalid Request")
    id_rpc, metodo = corpo.get("id"), corpo["method"]
    params = corpo.get("params") or {}
    traceparent = request.headers.get("traceparent")
    log(f"a2a <- {metodo} id={id_rpc} traceparent={traceparent or '-'}")
    try:
        if metodo == "SendMessage":
            resultado = await ponte.send_message(params, traceparent)
        elif metodo == "GetTask":
            resultado = ponte.get_task(params)
        else:
            return erro_rpc(id_rpc, -32601, f"Method not found: {metodo}")
    except ErroA2A as exc:
        return erro_rpc(id_rpc, exc.codigo, exc.mensagem)
    return JSONResponse({"jsonrpc": "2.0", "id": id_rpc, "result": resultado})


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
        Route("/a2a", a2a, methods=["POST"]),
    ]
)


def main() -> None:
    log(f"Central de Salas em {URL_PUBLICA} (A2A em /a2a, card em /.well-known/agent-card.json), MCP em {MCP_URL}")
    uvicorn.run(app, host=HOST, port=PORTA, log_level="warning")


if __name__ == "__main__":
    main()
