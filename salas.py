"""
Logica das salas online do Volei de Praia (independente de FastAPI).

- O SERVIDOR roda a fisica (fisica.Match) a 120 Hz e manda uma "foto" do
  estado para os dois jogadores 60 vezes por segundo.
- Os CLIENTES so mandam os controles (esquerda/direita/pulo/baixo/bater).
- Conexao caiu no meio da partida? A vaga fica guardada por alguns segundos
  e o jogo pausa; o jogador volta com {"a":"resume"} usando o "tok" da sala.
- Conexao muda ha muito tempo (sem nem o ping) e derrubada pelo servidor.

Protocolo (JSON, uma mensagem por frame de WebSocket)
  cliente -> servidor:
    {"a":"create","name":"ANA","pts":15}   cria sala (pts opcional: 7/11/15/21)
    {"a":"quick","name":"ANA"}             partida rapida (entra numa sala publica
                                           ou cria uma e espera alguem)
    {"a":"join","code":"K7M2Q","name":"BIA"}
    {"a":"resume","code":"K7M2Q","tok":"..."}   volta apos queda
    {"a":"leave"}
    {"a":"in","l":0,"r":1,"j":0,"d":0}     controles atuais
    {"a":"hit"}                            clique de bater LEVE (pingo/manchete)
    {"a":"hit","s":1}                      clique de bater FORTE (corte/batida) - v20
    {"a":"rematch"}                        quer revanche
    {"a":"ping","ts":123.4}
  servidor -> cliente:
    {"t":"hello","proto":3}
    {"t":"room","code":"K7M2Q","slot":0,"names":["ANA",""],"players":1,"tok":"..."}
    {"t":"start","slot":0,"names":["ANA","BIA"],"pts":15}
    {"t":"s", ...}                         foto do jogo (ver Match.snapshot)
    {"t":"rematch","votes":[1,0]}
    {"t":"opp_wait","secs":12}             oponente caiu, aguardando ele voltar
    {"t":"opp_back"}
    {"t":"resumed","slot":0,"names":[..],"pts":15}
    {"t":"opp_left"}
    {"t":"left"}
    {"t":"error","message":"..."}
    {"t":"pong","ts":123.4}
"""
from __future__ import annotations

import asyncio
import collections
import json
import secrets
import time
from typing import Awaitable, Callable, Optional

from fisica import Input, Match, OVER, POINTS_OPTIONS, POINTS_TO_WIN

PROTO = 3
# sem 0/O e 1/I para ninguem confundir ao ditar o codigo por voz
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LEN = 5
MAX_ROOMS = 300
MAX_MSG_BYTES = 1024
MAX_MSGS_PER_SEC = 240
NAME_MAX = 12
TICK = 1.0 / 60.0          # frequencia de envio das fotos
OVER_TICK = 0.5            # com a partida encerrada/pausada manda so de vez em quando
IDLE_TIMEOUT = 15.0        # sem nenhuma mensagem por tanto tempo = conexao morta
GRACE_SECONDS = 12.0       # tempo para o jogador que caiu voltar para a partida
SEND_BACKLOG_DROP = 4      # cliente lento: fotos alem disso na fila sao descartadas
SEND_BACKLOG_KILL = 600    # fila absurda: derruba o cliente


def clean_name(value, fallback: str) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isprintable()).strip()
    return text[:NAME_MAX].strip() or fallback


class Client:
    """Uma conexao. 'send_text' escreve no WebSocket; 'close' (opcional) fecha ele.

    As mensagens saem por uma fila propria: um cliente lento nao atrasa o jogo
    do outro jogador.
    """

    def __init__(self, send_text: Callable[[str], Awaitable[None]],
                 close: Optional[Callable[[], Awaitable[None]]] = None):
        self._send_text = send_text
        self._close = close
        self.name = "JOGADOR"
        self.room: Optional["Room"] = None
        self.slot = -1
        self.alive = True
        self.gone = False
        self.leaving = False
        self.last_seen = time.monotonic()
        self._window_start = time.monotonic()
        self._window_count = 0
        self._out: collections.deque = collections.deque()
        self._wake: Optional[asyncio.Event] = None
        self._writer: Optional[asyncio.Task] = None

    # ---------- fila de saida ----------
    def start(self) -> None:
        if self._writer is None:
            self._wake = asyncio.Event()
            self._writer = asyncio.get_running_loop().create_task(self._write_loop())

    async def _write_loop(self) -> None:
        try:
            while self.alive:
                if not self._out:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                text = self._out.popleft()
                try:
                    await self._send_text(text)
                except Exception:
                    self.alive = False
                    break
        except asyncio.CancelledError:
            pass

    def stop(self) -> None:
        self.alive = False
        if self._writer is not None:
            self._writer.cancel()
            self._writer = None

    def enqueue(self, text: str, droppable: bool = False) -> None:
        if not self.alive:
            return
        if droppable and len(self._out) >= SEND_BACKLOG_DROP:
            return
        if len(self._out) > SEND_BACKLOG_KILL:
            self.alive = False
            return
        self._out.append(text)
        if self._wake is not None:
            self._wake.set()

    async def send_raw(self, text: str, droppable: bool = False) -> None:
        if self._writer is None:           # sem fila (uso direto / testes)
            if not self.alive:
                return
            try:
                await self._send_text(text)
            except Exception:
                self.alive = False
            return
        self.enqueue(text, droppable)

    async def send(self, payload: dict) -> None:
        await self.send_raw(json.dumps(payload, separators=(",", ":")))

    async def close(self) -> None:
        if self._close is not None:
            try:
                await self._close()
            except Exception:
                pass

    def allow_message(self) -> bool:
        now = time.monotonic()
        if now - self._window_start >= 1.0:
            self._window_start = now
            self._window_count = 0
        self._window_count += 1
        return self._window_count <= MAX_MSGS_PER_SEC


class Room:
    def __init__(self, code: str, points: int = POINTS_TO_WIN, public: bool = False):
        self.code = code
        self.points = points
        self.public = public
        self.slots: list[Optional[Client]] = [None, None]
        self.tokens: list[Optional[str]] = [None, None]
        self.grace: list[Optional[float]] = [None, None]   # prazo de quem caiu
        self.match: Optional[Match] = None
        self.inputs = [Input(), Input()]
        self.rematch = [False, False]
        self.task: Optional[asyncio.Task] = None

    def count(self) -> int:
        return sum(1 for c in self.slots if c is not None)

    def names(self) -> list[str]:
        return [c.name if c else "" for c in self.slots]

    def paused(self) -> bool:
        return any(g is not None for g in self.grace)

    def stop_match(self) -> None:
        if self.task is not None:
            self.task.cancel()
            self.task = None
        self.match = None
        self.inputs = [Input(), Input()]
        self.rematch = [False, False]


class Hub:
    def __init__(self):
        self.rooms: dict[str, Room] = {}
        self.clients: set[Client] = set()
        self._reaper: Optional[asyncio.Task] = None

    # ---------- ciclo de vida ----------
    def start_reaper(self) -> None:
        if self._reaper is None:
            self._reaper = asyncio.get_running_loop().create_task(self._reaper_loop())

    def stop_reaper(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            self._reaper = None

    async def _reaper_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(1.0)
                await self.reap()
        except asyncio.CancelledError:
            pass

    async def reap(self, now: Optional[float] = None) -> None:
        """Derruba conexoes mudas e encerra vagas cujo prazo de volta acabou."""
        now = time.monotonic() if now is None else now
        for c in list(self.clients):
            if now - c.last_seen > IDLE_TIMEOUT:
                await c.close()
                await self.on_disconnect(c)
        for room in list(self.rooms.values()):
            for slot in (0, 1):
                g = room.grace[slot]
                if g is not None and now >= g:
                    await self._drop_slot(room, slot)

    async def on_connect(self, client: Client) -> None:
        client.start()
        self.clients.add(client)
        await client.send({"t": "hello", "proto": PROTO})

    async def on_disconnect(self, client: Client) -> None:
        if client.gone:
            return
        client.gone = True
        client.stop()
        self.clients.discard(client)
        room, slot = client.room, client.slot
        if room is None or slot not in (0, 1):
            return
        in_match = room.match is not None and room.match.state != OVER and room.count() == 2
        if in_match and not client.leaving and room.slots[slot] is client:
            # queda no meio da partida: guarda a vaga e pausa
            room.grace[slot] = time.monotonic() + GRACE_SECONDS
            other = room.slots[1 - slot]
            if other is not None:
                await other.send({"t": "opp_wait", "secs": int(GRACE_SECONDS)})
            return
        await self._remove(client)

    async def on_message(self, client: Client, raw) -> None:
        client.last_seen = time.monotonic()
        if not client.allow_message():
            return
        if isinstance(raw, (bytes, bytearray)):
            return
        if len(raw) > MAX_MSG_BYTES:
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        action = data.get("a")

        if action == "in":
            self._set_input(client, data)
        elif action == "hit":
            room = client.room
            if room and room.match and client.slot in (0, 1):
                if data.get("s"):
                    room.inputs[client.slot].strong = True      # ataque FORTE (v20)
                else:
                    room.inputs[client.slot].hit = True         # ataque LEVE (e clientes antigos)
        elif action == "ping":
            ts = data.get("ts")
            await client.send({"t": "pong", "ts": ts if isinstance(ts, (int, float)) else 0})
        elif action == "create":
            await self._create(client, data)
        elif action == "quick":
            await self._quick(client, data)
        elif action == "join":
            await self._join(client, data)
        elif action == "resume":
            await self._resume(client, data)
        elif action == "leave":
            if client.room is not None:
                client.leaving = True
                await self._remove(client)
                client.leaving = False
            await client.send({"t": "left"})
        elif action == "rematch":
            await self._rematch(client)
        else:
            await client.send({"t": "error", "message": "Comando desconhecido."})

    # ---------- acoes ----------
    def _set_input(self, client: Client, data: dict) -> None:
        room = client.room
        if not room or not room.match or client.slot not in (0, 1):
            return
        inp = room.inputs[client.slot]
        inp.left = bool(data.get("l"))
        inp.right = bool(data.get("r"))
        inp.jump = bool(data.get("j"))
        inp.down = bool(data.get("d"))

    def _new_code(self) -> str:
        while True:
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
            if code not in self.rooms:
                return code

    @staticmethod
    def _points(data: dict) -> int:
        try:
            pts = int(data.get("pts", POINTS_TO_WIN))
        except (TypeError, ValueError):
            return POINTS_TO_WIN
        return pts if pts in POINTS_OPTIONS else POINTS_TO_WIN

    async def _create(self, client: Client, data: dict, public: bool = False) -> None:
        if client.room is not None:
            await client.send({"t": "error", "message": "Você já está em uma sala."})
            return
        if len(self.rooms) >= MAX_ROOMS:
            await client.send({"t": "error", "message": "Servidor cheio. Tente de novo em instantes."})
            return
        client.name = clean_name(data.get("name"), "JOGADOR 1")
        room = Room(self._new_code(), self._points(data), public)
        self.rooms[room.code] = room
        room.slots[0] = client
        room.tokens[0] = secrets.token_urlsafe(9)
        client.room, client.slot = room, 0
        await self._send_room(room)

    async def _quick(self, client: Client, data: dict) -> None:
        if client.room is not None:
            await client.send({"t": "error", "message": "Você já está em uma sala."})
            return
        for room in self.rooms.values():
            if room.public and room.count() == 1 and room.match is None and not room.paused():
                await self._enter(client, room, data)
                return
        await self._create(client, data, public=True)

    async def _join(self, client: Client, data: dict) -> None:
        if client.room is not None:
            await client.send({"t": "error", "message": "Você já está em uma sala."})
            return
        code = str(data.get("code", "")).strip().upper()
        room = self.rooms.get(code)
        if room is None:
            await client.send({"t": "error", "message": "Sala não encontrada. Confira o código."})
            return
        await self._enter(client, room, data)

    async def _enter(self, client: Client, room: Room, data: dict) -> None:
        free = [i for i, c in enumerate(room.slots) if c is None]
        if not free:
            await client.send({"t": "error", "message": "Esta sala já está cheia."})
            return
        # tudo abaixo ate o proximo 'await' e atomico (asyncio e single-thread)
        client.name = clean_name(data.get("name"), "JOGADOR 2")
        slot = free[0]
        room.slots[slot] = client
        room.tokens[slot] = secrets.token_urlsafe(9)
        room.public = False
        client.room, client.slot = room, slot
        await self._send_room(room)
        if room.count() == 2 and room.match is None:
            await self._start_match(room)

    async def _resume(self, client: Client, data: dict) -> None:
        fail = {"t": "resume_failed", "message": "Não foi possível voltar para a partida."}
        if client.room is not None:
            await client.send(fail)
            return
        room = self.rooms.get(str(data.get("code", "")).strip().upper())
        tok = data.get("tok")
        if room is None or not isinstance(tok, str):
            await client.send(fail)
            return
        slot = next((i for i in (0, 1)
                     if room.tokens[i] == tok and room.grace[i] is not None), None)
        if slot is None:
            await client.send(fail)
            return
        old = room.slots[slot]
        client.name = old.name if old else client.name
        room.slots[slot] = client
        room.grace[slot] = None
        client.room, client.slot = room, slot
        await client.send({"t": "resumed", "slot": slot, "names": room.names(), "pts": room.points})
        other = room.slots[1 - slot]
        if other is not None:
            await other.send({"t": "opp_back"})

    async def _rematch(self, client: Client) -> None:
        room = client.room
        if not room or not room.match or room.match.state != OVER or client.slot not in (0, 1):
            return
        room.rematch[client.slot] = True
        await self._broadcast(room, {"t": "rematch", "votes": [int(v) for v in room.rematch]})
        if all(room.rematch):
            room.rematch = [False, False]
            room.match.start()
            await self._broadcast(room, {"t": "rematch", "votes": [0, 0]})

    async def _remove(self, client: Client) -> None:
        room = client.room
        if room is None:
            return
        slot = client.slot
        client.room, client.slot = None, -1
        if 0 <= slot < 2 and room.slots[slot] is client:
            await self._drop_slot(room, slot, client_done=True)

    async def _drop_slot(self, room: Room, slot: int, client_done: bool = False) -> None:
        c = room.slots[slot]
        if c is not None and not client_done:
            c.room, c.slot = None, -1
        room.slots[slot] = None
        room.tokens[slot] = None
        room.grace[slot] = None
        room.stop_match()
        if room.count() == 0:
            self.rooms.pop(room.code, None)
            return
        await self._broadcast(room, {"t": "opp_left"})
        await self._send_room(room)

    # ---------- envio ----------
    async def _broadcast(self, room: Room, payload: dict, droppable: bool = False) -> None:
        text = json.dumps(payload, separators=(",", ":"))
        for c in room.slots:
            if c is not None and c.alive:
                await c.send_raw(text, droppable)

    async def _send_room(self, room: Room) -> None:
        names = room.names()
        for slot, c in enumerate(room.slots):
            if c is not None:
                await c.send({"t": "room", "code": room.code, "slot": slot, "names": names,
                              "players": room.count(), "tok": room.tokens[slot]})

    # ---------- partida ----------
    async def _start_match(self, room: Room) -> None:
        room.stop_match()
        room.match = Match(mode=2, points=room.points)
        room.match.start()
        names = room.names()
        for slot, c in enumerate(room.slots):
            if c is not None:
                await c.send({"t": "start", "slot": slot, "names": names, "pts": room.points})
        room.task = asyncio.get_running_loop().create_task(self._game_loop(room))

    async def _game_loop(self, room: Room) -> None:
        match = room.match
        last = time.perf_counter()
        next_tick = last
        last_slow_send = 0.0
        try:
            while room.match is match and match is not None:
                now = time.perf_counter()
                dt = now - last
                last = now
                if match.state != OVER and not room.paused():
                    match.advance(dt, room.inputs[0], room.inputs[1])
                    await self._broadcast(room, match.snapshot(), droppable=True)
                    next_tick += TICK
                else:
                    # partida acabada ou pausada (alguem caiu): so um sinal de vida
                    if now - last_slow_send >= OVER_TICK:
                        last_slow_send = now
                        await self._broadcast(room, match.snapshot())
                    next_tick = now + 0.05
                delay = next_tick - time.perf_counter()
                if delay < -0.25:           # ficou muito atrasado: nao acumula
                    next_tick = time.perf_counter()
                    delay = 0.0
                await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            pass

    # ---------- info ----------
    def stats(self) -> dict:
        return {"rooms": len(self.rooms), "players": len(self.clients)}
