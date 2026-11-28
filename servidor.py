"""
Servidor online do Volei de Praia (FastAPI + WebSocket).

Local:
    pip install -r requirements.txt
    python -m uvicorn servidor:app --host 0.0.0.0 --port 8000

Render (ou similar): veja o LEIA-ME.txt.
As salas ficam em memoria; reiniciar o servidor apaga todas.
"""
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from salas import PROTO, Client, Hub

hub = Hub()


@asynccontextmanager
async def lifespan(app: FastAPI):
    hub.start_reaper()          # derruba conexoes mortas e vagas expiradas
    try:
        yield
    finally:
        hub.stop_reaper()


app = FastAPI(title="Volei de Praia - Servidor Online", version="3.0.0", lifespan=lifespan)


@app.get("/")
async def root():
    return {"game": "Volei de Praia", "proto": PROTO, "websocket": "/ws", **hub.stats()}


@app.get("/health")
async def health():
    return {"status": "ok", **hub.stats()}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    client = Client(ws.send_text, ws.close)
    await hub.on_connect(client)
    try:
        while True:
            raw = await ws.receive_text()
            await hub.on_message(client, raw)
    except WebSocketDisconnect:
        pass
    except Exception:
        # mensagem binaria, conexao caindo etc.: a limpeza fica no finally
        pass
    finally:
        await hub.on_disconnect(client)
