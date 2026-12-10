import json
import os
import re
from pathlib import Path
from typing import Any
from dotenv import load_dotenv

load_dotenv()


def parse_api_keys(raw: Any) -> list[str]:
    """Parse API keys from JSON arrays, bracketed lists, or comma/newline strings."""
    if isinstance(raw, (list, tuple, set)):
        items = [str(k).strip() for k in raw if str(k).strip()]
    elif not raw:
        items = []
    else:
        s = str(raw).strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    items = [str(k).strip() for k in parsed if str(k).strip()]
                else:
                    items = []
            except Exception:
                found = re.findall(r"['\"]([^'\"]+)['\"]", s)
                if found:
                    items = [k.strip() for k in found if k.strip()]
                else:
                    s = s[1:-1]
                    tokens = re.split(r"[,;\n]", s)
                    items = [t.strip().strip("'\"[]") for t in tokens if t.strip().strip("'\"[]")]
        else:
            tokens = re.split(r"[,;\n]", s)
            items = [t.strip().strip("'\"[]") for t in tokens if t.strip().strip("'\"[]")]

    seen: set[str] = set()
    unique: list[str] = []
    for k in items:
        if k and k not in seen:
            seen.add(k)
            unique.append(k)
    return unique


def get_gemini_api_keys() -> list[str]:
    """Return configured Gemini API keys while preserving Google Cloud OAuth credentials separately."""
    combined = (
        parse_api_keys(os.getenv("GEMINI_API_KEYS", ""))
        + parse_api_keys(os.getenv("GEMINI_API_KEY", ""))
        + parse_api_keys(os.getenv("GOOGLE_API_KEYS", ""))
        + parse_api_keys(os.getenv("GOOGLE_API_KEY", ""))
    )
    return parse_api_keys(combined)


GEMINI_API_KEYS: list[str] = get_gemini_api_keys()
GEMINI_MODEL_NAME: str = os.getenv("GEMINI_MODEL_NAME", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://127.0.0.1:10000/")
BASKET_DB = os.getenv("BASKET_DB", "basket")
VECTOR_DB_PATH = "./chromadb"
PATH_TO_QUINCE = Path(r"C:\Users\ADMIN\OneDrive\CODES\Projects\Projects\Basket\fruits\quince")

EMBEDDING_MODEL_NAME = "jinaai/jina-embeddings-v5-text-nano"  # Secondary: Qwen/Qwen3-Embedding-0.6B
RERANKER_MODEL_NAME = "cross-encoder/ettin-reranker-32m-v1"   # Secondary: jinaai/jina-reranker-v3.5

BASKET_HOST = os.getenv("BASKET_HOST", "127.0.0.1")
BASKET_PORT = int(os.getenv("BASKET_PORT", "10010"))
PRODUCTION = os.getenv("PRODUCTION", "true").lower() == "true"
WS_PATH = "/ws"

LLM_HOST = os.getenv("LLM_HOST", "127.0.0.1")
LLM_PORT = int(os.getenv("LLM_PORT", "10030"))
LLM_DEFAULT_CONTEXT_LENGTH = 12000
LLM_DEFAULT_ID = "quince-llm"
LLM_ROOT_SYSTEM_PROMPT = ""

GROQ_API_KEY=os.getenv("GROQ_API_KEY", "NONE")
GROQ_LLM_MODEL=os.getenv("GROQ_LLM_MODEL", "qwen/qwen3.8-27b")

STT_HOST = os.getenv("STT_HOST", "127.0.0.1")
STT_PORT = int(os.getenv("STT_PORT", "10040"))
# Smaller Model: "Qwen3-ASR-0.6B-Q8_0"
# Bigger Model: "Qwen3-ASR-1.7B-Q8_0"
DEFAULT_STT_MODEL = "Qwen3-ASR-0.6B-Q8_0"

TTS_HOST = os.getenv("TTS_HOST", "127.0.0.1")
TTS_PORT = int(os.getenv("TTS_PORT", "10050"))
DEFAULT_TTS_VOICE = "jane"
DEFAULT_TTS_TEMP = 0.75

DEFAULT_VECTORDB_N = 20
DEFAULT_BM25_N = 20
DEFAULT_CANDIDATES_FOR_RERANKING = 10
TOP_K = 10
CHAT_CHUNK_SIZE = 600
CHAT_CHUNK_OVERLAP = 80

MCP_TOOL_CALL_LIMIT = 20
AGENT_MAX_TOKENS = 512
AGENT_REPEAT_PENALTY = 1.2
AGENT_RETRY_MAX_TOKENS = 60
AGENT_RETRY_REPEAT_PENALTY = 1.3

QUINCE_MCP_HOST = os.getenv("QUINCE_MCP_HOST", "127.0.0.5")
QUINCE_MCP_PORT = int(os.getenv("QUINCE_MCP_PORT", "10010"))
QUINCE_MCP_URL = os.getenv("QUINCE_MCP_URL", f"http://{QUINCE_MCP_HOST}:{QUINCE_MCP_PORT}/mcp")
QUINCE_MCP_TRANSPORT = os.getenv("QUINCE_MCP_TRANSPORT", "streamable-http")
QUINCE_MCP_CALL_TIMEOUT = float(os.getenv("QUINCE_MCP_CALL_TIMEOUT", "30.0"))

# Central Google OAuth
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:10010/user/auth/callback")
