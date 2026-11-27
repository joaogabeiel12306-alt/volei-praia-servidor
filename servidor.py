"""
Servidor inicial do Volei de Praia Online.
Etapa 1: criacao de salas e entrada de um segundo jogador.

Execute:
    pip install -r requirements.txt
    python -m uvicorn servidor:app --host 0.0.0.0 --port 8000

O servidor guarda as salas em memoria. Reiniciar o processo apaga as salas.
"""
from __future__ import annotations

import asyncio
import secrets
import string
from dataclasses import dataclass, field

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

app = FastAPI(title="Volei de Praia - Servidor Online", version="0.1.0")

CODE_ALPHABET = string.ascii_uppercase + string.digits
ROOM_CODE_LENGTH = 5


@dataclass
class Room:
    code: str
    players: dict[str, WebSocket] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


rooms: dict[str, Room] = {}


def make_code() -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(ROOM_CODE_LENGTH))
        if code not in rooms:
            return code


async def send_json(ws: WebSocket, payload: dict) -> None:
    await ws.send_json(payload)


async def room_status(room: Room) -> None:
    payload = {
        "type": "room_status",
        "code": room.code,
        "players": len(room.players),
        "max_players": 2,
        "ready": len(room.players) == 2,
        "names": [room.names.get(pid, "Jogador") for pid in room.players.keys()],
    }
    stale = []
    for player_id, ws in room.players.items():
        try:
            await send_json(ws, payload)
        except Exception:
            stale.append(player_id)
    for player_id in stale:
        room.players.pop(player_id, None)
        room.names.pop(player_id, None)


@app.get("/")
async def root():
    return {
        "game": "Volei de Praia",
        "server": "online",
        "stage": "lobby",
        "websocket": "/ws",
    }


@app.get("/health")
async def health():
    return {"status": "ok", "rooms": len(rooms)}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    room: Room | None = None
    player_id: str | None = None

    try:
        await send_json(ws, {
            "type": "connected",
            "message": "Conectado ao servidor do Volei de Praia.",
            "actions": ["create_room", "join_room"],
        })

        while True:
            data = await ws.receive_json()
            action = data.get("action")

            if action == "create_room":
                if room is not None:
                    await send_json(ws, {"type": "error", "message": "Voce ja esta em uma sala."})
                    continue

                code = make_code()
                room = Room(code=code)
                player_id = secrets.token_hex(8)
                room.players[player_id] = ws
                room.names[player_id] = str(data.get("name", "Jogador 1"))[:14] or "Jogador 1"
                rooms[code] = room

                await send_json(ws, {
                    "type": "room_created",
                    "code": code,
                    "player": 1,
                    "max_players": 2,
                    "message": "Sala criada. Aguarde seu amigo.",
                })
                await room_status(room)

            elif action == "join_room":
                if room is not None:
                    await send_json(ws, {"type": "error", "message": "Voce ja esta em uma sala."})
                    continue

                code = str(data.get("code", "")).strip().upper()
                target = rooms.get(code)
                if target is None:
                    await send_json(ws, {"type": "error", "message": "Sala nao encontrada. Confira o codigo."})
                    continue

                async with target.lock:
                    if len(target.players) >= 2:
                        await send_json(ws, {"type": "error", "message": "Esta sala ja esta cheia."})
                        continue

                    room = target
                    player_id = secrets.token_hex(8)
                    room.players[player_id] = ws
                    room.names[player_id] = str(data.get("name", "Jogador 2"))[:14] or "Jogador 2"
                    await send_json(ws, {
                        "type": "room_joined",
                        "code": code,
                        "player": 2,
                        "max_players": 2,
                        "message": "Voce entrou na sala.",
                    })
                    await room_status(room)

            elif action == "leave_room":
                if room is not None and player_id is not None:
                    room.players.pop(player_id, None)
                    room.names.pop(player_id, None)
                    if not room.players:
                        rooms.pop(room.code, None)
                    else:
                        await room_status(room)
                    room = None
                    player_id = None
                    await send_json(ws, {"type": "left_room"})

            elif action == "ping":
                await send_json(ws, {"type": "pong"})

            else:
                await send_json(ws, {
                    "type": "error",
                    "message": "Acao desconhecida. Use create_room, join_room, leave_room ou ping.",
                })

    except WebSocketDisconnect:
        pass
    except Exception:
        # A conexao pode cair durante o envio; a limpeza abaixo remove o jogador.
        pass
    finally:
        if room is not None and player_id is not None:
            room.players.pop(player_id, None)
            room.names.pop(player_id, None)
            if not room.players:
                rooms.pop(room.code, None)
            else:
                await room_status(room)
