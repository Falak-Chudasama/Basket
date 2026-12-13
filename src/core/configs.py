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
LLM_DEFAULT_CONTEXT_LENGTH = int(os.getenv("LLM_DEFAULT_CONTEXT_LENGTH", "16000"))
LLM_DEFAULT_ID = "quince-llm"
LLM_ROOT_SYSTEM_PROMPT = ""

# Authoritative execution budgets shared between Basket agent loop and Quince RTSI
AGENT_MAX_BROWSER_ACTIONS = int(os.getenv("AGENT_MAX_BROWSER_ACTIONS", "40"))
AGENT_MAX_MODEL_CALLS = int(os.getenv("AGENT_MAX_MODEL_CALLS", "66"))
AGENT_MAX_MODEL_CALLS_CEILING = int(os.getenv("AGENT_MAX_MODEL_CALLS_CEILING", "130"))
AGENT_MAX_DURATION_S = float(os.getenv("AGENT_MAX_DURATION_S", "300.0"))
AGENT_RESERVED_VERIFICATION_CALLS = int(os.getenv("AGENT_RESERVED_VERIFICATION_CALLS", "2"))
AGENT_CONTEXT_CHAR_BUDGET = int(
    os.getenv("AGENT_CONTEXT_CHAR_BUDGET", str(int(LLM_DEFAULT_CONTEXT_LENGTH * 2.2)))
)
AGENT_CLOUD_CONTEXT_CHAR_BUDGET = int(os.getenv("AGENT_CLOUD_CONTEXT_CHAR_BUDGET", "60000"))
AGENT_OBSERVATION_MAX_CHARS = int(os.getenv("AGENT_OBSERVATION_MAX_CHARS", "3800"))

# Vision & Tiered Model Allocation (local-first defaults; cloud escalation opt-in only)
LOCAL_VISION_ENABLED = os.getenv("BASKET_LOCAL_VISION", "true").lower() in ("true", "1", "yes")
LOCAL_MAX_IMAGE_BYTES = int(os.getenv("BASKET_LOCAL_MAX_IMAGE_BYTES", str(900 * 1024)))
ALLOW_CLOUD_ESCALATION = os.getenv("BASKET_ALLOW_CLOUD_ESCALATION", "false").lower() in ("true", "1", "yes")
PLANNER_THINKING_ENABLED = os.getenv("BASKET_PLANNER_THINKING", "true").lower() in ("true", "1", "yes")
PLANNER_MODEL_ID = os.getenv("BASKET_PLANNER_MODEL", "").strip() or None
EXECUTOR_MODEL_ID = os.getenv("BASKET_EXECUTOR_MODEL", "").strip() or None
VERIFIER_MODEL_ID = os.getenv("BASKET_VERIFIER_MODEL", "").strip() or None

GROQ_API_KEY=os.getenv("GROQ_API_KEY", "NONE")
GROQ_LLM_MODEL=os.getenv("GROQ_LLM_MODEL", "qwen/qwen3.8-27b")

STT_HOST = os.getenv("STT_HOST", "127.0.0.1")
STT_PORT = int(os.getenv("STT_PORT", "10040"))
# Smaller Model: "Qwen3-ASR-0.6B-Q8_0"
# Bigger Model: "Qwen3-ASR-1.7B-Q8_0"
DEFAULT_STT_MODEL = "Qwen3-ASR-0.6B-Q8_0"
DEFAULT_STT_PROMPT = os.getenv(
    "DEFAULT_STT_PROMPT",
    (
        "You are Quince, an intelligent, private, local-first personal AI assistant on Windows powered by Basket. "
        "The user speaks to you directly about daily tasks, reminders, notes, desktop applications, Google Workspace, "
        "web research, and browser automation. Accurately transcribe the user's English speech verbatim, "
        "recognizing 'Quince' whenever addressed. Return only the exact words spoken without translating, "
        "summarizing, replying, or inventing words."
    ),
)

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

MCP_TOOL_CALL_LIMIT = AGENT_MAX_MODEL_CALLS
AGENT_MAX_TOKENS = 768
AGENT_REPEAT_PENALTY = 1.2
AGENT_RETRY_MAX_TOKENS = 256
AGENT_RETRY_REPEAT_PENALTY = 1.25

QUINCE_MCP_HOST = os.getenv("QUINCE_MCP_HOST", "127.0.0.5")
QUINCE_MCP_PORT = int(os.getenv("QUINCE_MCP_PORT", "10010"))
QUINCE_MCP_URL = os.getenv("QUINCE_MCP_URL", f"http://{QUINCE_MCP_HOST}:{QUINCE_MCP_PORT}/mcp")
QUINCE_MCP_TRANSPORT = os.getenv("QUINCE_MCP_TRANSPORT", "streamable-http")
QUINCE_MCP_CALL_TIMEOUT = float(os.getenv("QUINCE_MCP_CALL_TIMEOUT", "30.0"))

# Central Google OAuth
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:10010/user/auth/callback")
