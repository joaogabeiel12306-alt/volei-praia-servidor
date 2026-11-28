"""
Logica das salas online do Volei de Praia (independente de FastAPI).

- O SERVIDOR roda a fisica (fisica.Match) a 120 Hz e manda uma "foto" do
  estado para os dois jogadores 60 vezes por segundo.
- Os CLIENTES so mandam os controles (esquerda/direita/pulo/bater).

Protocolo (JSON, uma mensagem por frame de WebSocket)
  cliente -> servidor:
    {"a":"create","name":"ANA"}      cria sala
    {"a":"join","code":"K7M2Q","name":"BIA"}
    {"a":"leave"}
    {"a":"in","l":0,"r":1,"j":0}     controles atuais
    {"a":"hit"}                      clique de bater
    {"a":"rematch"}                  quer revanche
    {"a":"ping","ts":123.4}
  servidor -> cliente:
    {"t":"hello","proto":2}
    {"t":"room","code":"K7M2Q","slot":0,"names":["ANA",""],"players":1}
    {"t":"start","slot":0,"names":["ANA","BIA"]}
    {"t":"s", ...}                   foto do jogo (ver Match.snapshot)
    {"t":"rematch","votes":[1,0]}
    {"t":"opp_left"}
    {"t":"left"}
    {"t":"error","message":"..."}
    {"t":"pong","ts":123.4}
"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from typing import Awaitable, Callable, Optional

from fisica import Input, Match, OVER, STEP

PROTO = 2
# sem 0/O e 1/I para ninguem confundir ao ditar o codigo por voz
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LEN = 5
MAX_ROOMS = 300
MAX_MSG_BYTES = 1024
MAX_MSGS_PER_SEC = 240
NAME_MAX = 12
TICK = 1.0 / 60.0          # frequencia de envio das fotos
OVER_TICK = 0.5            # com a partida encerrada manda so de vez em quando


def clean_name(value, fallback: str) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isprintable()).strip()
    return text[:NAME_MAX].strip() or fallback


class Client:
    """Uma conexao. 'send_text' e a funcao que escreve no WebSocket."""

    def __init__(self, send_text: Callable[[str], Awaitable[None]]):
        self._send_text = send_text
        self.name = "JOGADOR"
        self.room: Optional["Room"] = None
        self.slot = -1
        self.alive = True
        self._window_start = time.monotonic()
        self._window_count = 0

    async def send_raw(self, text: str) -> None:
        if not self.alive:
            return
        try:
            await self._send_text(text)
        except Exception:
            self.alive = False

    async def send(self, payload: dict) -> None:
        await self.send_raw(json.dumps(payload, separators=(",", ":")))

    def allow_message(self) -> bool:
        now = time.monotonic()
        if now - self._window_start >= 1.0:
            self._window_start = now
            self._window_count = 0
        self._window_count += 1
        return self._window_count <= MAX_MSGS_PER_SEC


class Room:
    def __init__(self, code: str):
        self.code = code
        self.slots: list[Optional[Client]] = [None, None]
        self.match: Optional[Match] = None
        self.inputs = [Input(), Input()]
        self.rematch = [False, False]
        self.task: Optional[asyncio.Task] = None

    def count(self) -> int:
        return sum(1 for c in self.slots if c is not None)

    def names(self) -> list[str]:
        return [c.name if c else "" for c in self.slots]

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

    # ---------- ciclo de vida da conexao ----------
    async def on_connect(self, client: Client) -> None:
        self.clients.add(client)
        await client.send({"t": "hello", "proto": PROTO})

    async def on_disconnect(self, client: Client) -> None:
        client.alive = False
        self.clients.discard(client)
        await self._remove(client)

    async def on_message(self, client: Client, raw) -> None:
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
                room.inputs[client.slot].hit = True
        elif action == "ping":
            ts = data.get("ts")
            await client.send({"t": "pong", "ts": ts if isinstance(ts, (int, float)) else 0})
        elif action == "create":
            await self._create(client, data)
        elif action == "join":
            await self._join(client, data)
        elif action == "leave":
            if client.room is not None:
                await self._remove(client)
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

    def _new_code(self) -> str:
        while True:
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
            if code not in self.rooms:
                return code

    async def _create(self, client: Client, data: dict) -> None:
        if client.room is not None:
            await client.send({"t": "error", "message": "Você já está em uma sala."})
            return
        if len(self.rooms) >= MAX_ROOMS:
            await client.send({"t": "error", "message": "Servidor cheio. Tente de novo em instantes."})
            return
        client.name = clean_name(data.get("name"), "JOGADOR 1")
        room = Room(self._new_code())
        self.rooms[room.code] = room
        room.slots[0] = client
        client.room, client.slot = room, 0
        await self._send_room(room)

    async def _join(self, client: Client, data: dict) -> None:
        if client.room is not None:
            await client.send({"t": "error", "message": "Você já está em uma sala."})
            return
        code = str(data.get("code", "")).strip().upper()
        room = self.rooms.get(code)
        if room is None:
            await client.send({"t": "error", "message": "Sala não encontrada. Confira o código."})
            return
        free = [i for i, c in enumerate(room.slots) if c is None]
        if not free:
            await client.send({"t": "error", "message": "Esta sala já está cheia."})
            return
        # tudo abaixo ate o proximo 'await' e atomico (asyncio e single-thread)
        client.name = clean_name(data.get("name"), "JOGADOR 2")
        slot = free[0]
        room.slots[slot] = client
        client.room, client.slot = room, slot
        await self._send_room(room)
        if room.count() == 2 and room.match is None:
            await self._start_match(room)

    async def _rematch(self, client: Client) -> None:
        room = client.room
        if not room or not room.match or room.match.state != OVER:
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
            room.slots[slot] = None
        room.stop_match()
        if room.count() == 0:
            self.rooms.pop(room.code, None)
            return
        await self._broadcast(room, {"t": "opp_left"})
        await self._send_room(room)

    # ---------- envio ----------
    async def _broadcast(self, room: Room, payload: dict) -> None:
        text = json.dumps(payload, separators=(",", ":"))
        await asyncio.gather(*(c.send_raw(text) for c in room.slots if c is not None))

    async def _send_room(self, room: Room) -> None:
        names = room.names()
        for slot, c in enumerate(room.slots):
            if c is not None:
                await c.send({"t": "room", "code": room.code, "slot": slot,
                              "names": names, "players": room.count()})

    # ---------- partida ----------
    async def _start_match(self, room: Room) -> None:
        room.stop_match()
        room.match = Match(mode=2)
        room.match.start()
        names = room.names()
        for slot, c in enumerate(room.slots):
            if c is not None:
                await c.send({"t": "start", "slot": slot, "names": names})
        room.task = asyncio.get_running_loop().create_task(self._game_loop(room))

    async def _game_loop(self, room: Room) -> None:
        match = room.match
        last = time.perf_counter()
        next_tick = last
        last_over_send = 0.0
        try:
            while room.match is match and match is not None:
                now = time.perf_counter()
                dt = now - last
                last = now
                if match.state != OVER:
                    match.advance(dt, room.inputs[0], room.inputs[1])
                    await self._broadcast(room, match.snapshot())
                    next_tick += TICK
                else:
                    if now - last_over_send >= OVER_TICK:
                        last_over_send = now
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
