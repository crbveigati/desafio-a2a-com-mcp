"""Servidor MCP da Central de Salas (Hill Valley Tech).

SDK oficial mcp v2 (revisao 2026-07-28 da spec), transporte Streamable HTTP em
http://127.0.0.1:7301/mcp. Tres tools, um resource e o ciclo de MRTR na reserva.

Rode a partir da raiz do repositorio:  uv run python servidor-mcp/servidor.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ClientCapabilities,
    ElicitationCapability,
    ElicitRequest,
    ElicitRequestFormParams,
    FormElicitationCapability,
    InputRequiredResult,
    MissingRequiredClientCapabilityErrorData,
)
from pydantic import BaseModel

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORTA = int(os.environ.get("MCP_PORT", "7301"))
CAMINHO = os.environ.get("MCP_PATH", "/mcp")

# Validade do requestState: 15 minutos (o enunciado exige entre 5 e 30).
REQUEST_STATE_TTL_SEGUNDOS = 15 * 60

FUSO_SP = timezone(timedelta(hours=-3))

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("servidor-mcp")


# ---------------------------------------------------------------- segredo


def carregar_segredo() -> bytes:
    """Le a chave de integridade do requestState de REQUEST_STATE_SECRET.

    Nao existe valor padrao no codigo: sem a variavel, ou com menos de 32 bytes
    (64 caracteres hex), o processo se recusa a subir.
    """
    bruto = os.environ.get("REQUEST_STATE_SECRET", "").strip()
    if not bruto:
        sys.exit('REQUEST_STATE_SECRET nao definido. Gere com: python3 -c "import secrets; print(secrets.token_hex(32))"')
    try:
        chave = bytes.fromhex(bruto)
    except ValueError:
        chave = bruto.encode()
    if len(chave) < 32:
        sys.exit("REQUEST_STATE_SECRET precisa ter no minimo 32 bytes (64 caracteres hex).")
    return chave


# ---------------------------------------------------------------- dominio

SALAS: list[dict] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
RESERVAS: list[dict] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


def _instante(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"Data/hora invalida: {valor}") from exc
    if dt.tzinfo is None:
        raise ToolError(f"Data/hora sem fuso: {valor}")
    return dt


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Validacoes comuns a consulta e a reserva: sala, intervalo, janela e duracao."""
    if sala not in SALAS_POR_ID:
        raise ToolError(f"Sala inexistente: {sala}")
    ini, fi = _instante(inicio), _instante(fim)
    if fi <= ini:
        raise ToolError(ERRO_INTERVALO)
    # A janela de uso vale no horario de Sao Paulo (-03:00).
    ini_sp, fi_sp = ini.astimezone(FUSO_SP), fi.astimezone(FUSO_SP)
    abre = ini_sp.replace(hour=8, minute=0, second=0, microsecond=0)
    fecha = ini_sp.replace(hour=20, minute=0, second=0, microsecond=0)
    if not (abre <= ini_sp <= fecha and abre <= fi_sp <= fecha):
        raise ToolError(ERRO_JANELA)
    if fi - ini > timedelta(hours=2):
        raise ToolError(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict]:
    return [r for r in RESERVAS if r["sala"] == sala and _instante(r["inicio"]) < fi and ini < _instante(r["fim"])]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    """Salas livres no intervalo, capacidade >= a da pedida, ate 3, por capacidade e id."""
    minima = SALAS_POR_ID[sala]["capacidade"]
    candidatas = [s for s in SALAS if s["id"] != sala and s["capacidade"] >= minima and not conflitos(s["id"], ini, fi)]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:3]]


def criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> dict:
    reserva = {"id": f"res-{len(RESERVAS) + 1:04d}", "sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    log.info("reserva criada %s", json.dumps(reserva, ensure_ascii=False))
    return reserva


# ---------------------------------------------------------------- schemas de saida


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    inicio: str
    fim: str
    livre: bool
    conflitos: list[ConflitoOut]


class ResultadoReserva(BaseModel):
    reserva: str | None = None
    reservado: bool
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# ---------------------------------------------------------------- servidor

servidor = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(
        keys=[carregar_segredo()],
        ttl=REQUEST_STATE_TTL_SEGUNDOS,
        # Sem autenticacao (fora de escopo): o estado nao e ligado a um principal.
        bind_principal=None,
    ),
)


@servidor.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@servidor.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar(sala, inicio, fim)
    em_conflito = conflitos(sala, ini, fi)
    return Disponibilidade(
        sala=sala,
        inicio=inicio,
        fim=fim,
        livre=not em_conflito,
        conflitos=[ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in em_conflito],
    )


CHAVE_ESCOLHA = "escolha_de_sala"
VERSAO_ESTADO = 1


def capacidade_form(ctx: Context) -> bool:
    """O cliente declarou elicitation em form mode NESTE request (_meta)?"""
    caps = ctx.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def pedir_escolha(ctx: Context, pedido: dict, opcoes: list[str]) -> InputRequiredResult:
    """Termina a resposta pedindo informacao (MRTR): input_required + requestState.

    O requestState sai daqui em texto claro (JSON com o pedido inteiro e as opcoes
    oferecidas); o RequestStateBoundary do SDK o sela com AES-256-GCM, expiracao
    e amarracao ao metodo, a tool e aos argumentos antes de ir para o fio.
    """
    if not capacidade_form(ctx):
        dados = MissingRequiredClientCapabilityErrorData(
            required_capabilities=ClientCapabilities(elicitation=ElicitationCapability(form=FormElicitationCapability()))
        )
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message="Client did not declare the form elicitation capability required by reservar_sala",
            data=dados.model_dump(by_alias=True, mode="json", exclude_none=True),
        )
    esquema = {
        "type": "object",
        "properties": {"sala": {"type": "string", "title": "Sala", "description": "Sala alternativa escolhida", "enum": opcoes}},
        "required": ["sala"],
    }
    estado = {"v": VERSAO_ESTADO, "pedido": pedido, "opcoes": opcoes}
    return InputRequiredResult(
        input_requests={
            CHAVE_ESCOLHA: ElicitRequest(
                params=ElicitRequestFormParams(
                    message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
                    requested_schema=esquema,
                )
            )
        },
        request_state=json.dumps(estado, separators=(",", ":")),
    )


def reservar(pedido: dict, destino: str) -> ResultadoReserva:
    reserva = criar_reserva(destino, pedido["inicio"], pedido["fim"], pedido["responsavel"])
    return ResultadoReserva(
        reserva=reserva["id"],
        reservado=True,
        sala=destino,
        inicio=pedido["inicio"],
        fim=pedido["fim"],
        responsavel=pedido["responsavel"],
        politica=POLITICA_VERSAO,
    )


@servidor.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pede ao cliente que escolha uma alternativa.")
def reservar_sala(sala: str, inicio: str, fim: str, responsavel: str, ctx: Context) -> ResultadoReserva | InputRequiredResult:
    if ctx.request_state is not None:
        return retomar_reserva(ctx)

    # Primeira rodada.
    ini, fi = validar(sala, inicio, fim)
    pedido = {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    if not conflitos(sala, ini, fi):
        return reservar(pedido, sala)
    opcoes = alternativas(sala, ini, fi)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    return pedir_escolha(ctx, pedido, opcoes)


def retomar_reserva(ctx: Context) -> ResultadoReserva | InputRequiredResult:
    """Retry: reconstroi o pedido a partir do requestState, nunca dos argumentos.

    Quando este codigo roda, o SDK ja verificou a integridade e a validade do
    requestState (adulterado ou expirado -> -32602 antes de chegar aqui) e ja
    conferiu que os argumentos reenviados batem com os selados. Ainda assim, por
    defesa em profundidade, os valores usados sao os do estado, nao os do cliente.
    Nada disso depende de memoria do processo: funciona depois de um restart.
    """
    try:
        estado = json.loads(ctx.request_state or "")
        pedido = estado["pedido"]
        opcoes = list(estado["opcoes"])
        if estado.get("v") != VERSAO_ESTADO:
            raise ValueError("versao")
    except (ValueError, KeyError, TypeError) as exc:
        raise MCPError(code=INVALID_PARAMS, message="Invalid or expired requestState") from exc

    resposta = (ctx.input_responses or {}).get(CHAVE_ESCOLHA)
    if resposta is None:
        raise MCPError(code=INVALID_PARAMS, message=f"inputResponses sem a chave {CHAVE_ESCOLHA}")
    acao = getattr(resposta, "action", None)
    if acao != "accept":
        # decline ou cancel: conclui sem reservar e sem isError.
        return ResultadoReserva(reservado=False, motivo="recusado")

    escolhida = (getattr(resposta, "content", None) or {}).get("sala")
    if escolhida not in opcoes:
        raise ToolError(f"Escolha fora das alternativas oferecidas: {escolhida}")
    ini, fi = validar(escolhida, pedido["inicio"], pedido["fim"])
    if not conflitos(escolhida, ini, fi):
        return reservar(pedido, escolhida)
    # A alternativa escolhida foi ocupada entre as rodadas: pergunta de novo.
    novas = alternativas(pedido["sala"], ini, fi)
    if not novas:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    return pedir_escolha(ctx, pedido, novas)


@servidor.resource(
    "politica://uso",
    name="politica-de-uso",
    mime_type="text/markdown",
    description="Politica de uso das salas. A primeira linha declara a versao.",
)
def politica_de_uso() -> str:
    return POLITICA_TEXTO


# ---------------------------------------------------------------- log de cada request no stderr


class LogDeRequests:
    """ASGI: registra no stderr metodo, id e traceparent (do _meta) de cada POST."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST":
            return await self.app(scope, receive, send)
        corpo = b""
        mensagens = []
        while True:
            msg = await receive()
            mensagens.append(msg)
            if msg["type"] != "http.request":
                break
            corpo += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        try:
            dados = json.loads(corpo or b"{}")
            for item in dados if isinstance(dados, list) else [dados]:
                params = item.get("params") or {}
                meta = params.get("_meta") or {}
                alvo = params.get("name") or params.get("uri") or "-"
                print(
                    f"[mcp] metodo={item.get('method')} id={item.get('id')} alvo={alvo} "
                    f"traceparent={meta.get('traceparent', '-')} "
                    f"retry={'sim' if params.get('requestState') else 'nao'}",
                    file=sys.stderr,
                    flush=True,
                )
        except Exception:
            print(f"[mcp] corpo nao-JSON ({len(corpo)} bytes)", file=sys.stderr, flush=True)

        async def reenviar():
            if mensagens:
                return mensagens.pop(0)
            return await receive()

        return await self.app(scope, reenviar, send)


def main() -> None:
    app = servidor.streamable_http_app(streamable_http_path=CAMINHO, json_response=True, stateless_http=True, host=HOST)
    print(f"[mcp] central-de-salas em http://{HOST}:{PORTA}{CAMINHO} (politica {POLITICA_VERSAO})", file=sys.stderr, flush=True)
    uvicorn.run(LogDeRequests(app), host=HOST, port=PORTA, log_level="warning")


if __name__ == "__main__":
    main()
