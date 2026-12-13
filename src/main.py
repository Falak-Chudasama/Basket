import sys
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager

from src.apis.llm import llmRouter, completion_endpoint
from src.apis.stt import sttRouter
from src.apis.tts import ttsRouter
from src.apis.context import context_router
from src.apis.chat import chatRouter
from src.apis.auth import authRouter
from src.apis.integrations import integrations_router
from src.socket.ws import router as wsRouter
from src.jobs.jobs import run_jobs
from src.clients.gemini_llm import close_gemini_clients


@asynccontextmanager
async def lifespan(app: FastAPI):
    await run_jobs()
    try:
        yield
    finally:
        await close_gemini_clients()

app = FastAPI(
    title="Basket",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:10020",
        "http://localhost:10020",
        "http://127.0.0.1:10010",
        "http://localhost:10010",
        "http://basket.jam",
        "https://basket.jam",
        "http://api.basket.jam",
        "https://api.basket.jam",
        "http://plum.jam",
        "https://plum.jam",
        "http://api.plum.jam",
        "https://api.plum.jam",
        "http://kiwi.jam",
        "https://kiwi.jam",
        "http://api.kiwi.jam",
        "https://api.kiwi.jam",
        "http://banana.jam",
        "https://banana.jam",
        "http://api.banana.jam",
        "https://api.banana.jam",
        "http://quince.jam",
        "https://quince.jam",
        "http://api.quince.jam",
        "https://api.quince.jam",
        "http://lemon.jam",
        "https://lemon.jam",
        "http://api.lemon.jam",
        "https://api.lemon.jam",
        "http://cherry.jam",
        "https://cherry.jam",
        "http://api.cherry.jam",
        "https://api.cherry.jam",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(llmRouter)
app.include_router(sttRouter)
app.include_router(ttsRouter)
app.include_router(context_router)
app.include_router(chatRouter)
app.include_router(authRouter)
app.include_router(integrations_router)
app.include_router(wsRouter)

# Direct root-level completion alias
app.post("/completion", tags=["LLM"])(completion_endpoint)

# TODO: Remove this and keep "Serving Fruits!"
from src.clients.quince_mcp import quince_mcp

@app.get("/")
async def hello():
    tools = await quince_mcp.tool_call("root")
    return {"tools": tools}


@app.get("/rtsi/status")
async def rtsi_status():
    status = await quince_mcp.get_bridge_status()
    return {
        "bridge_connected": bool(status.get("connected", False)),
        "state": status.get("state", "unknown"),
    }