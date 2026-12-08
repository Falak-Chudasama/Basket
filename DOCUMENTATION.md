# Basket — Complete Technical & Architectural Documentation

> **Authoritative Developer Reference** covering every macro architecture and micro implementation detail across the Basket Core AI Gateway (`127.0.0.1:10010`), the Basket Operations Control Plane (`127.0.0.1:10020`), the React Operations Dashboard (`client/`), the 3-Tier Context & Hybrid RAG Engine, the Streaming Voice & Agentic RTSI Pipeline, the Windows Process Manager, the BAT Orchestration Suite, and the Fruits Ecosystem integration contracts.

---

## Table of Contents

1. [Executive Overview & Ecosystem Philosophy](#1-executive-overview--ecosystem-philosophy)
2. [Repository & Directory Topology](#2-repository--directory-topology)
3. [Configuration, Environment Variables & Hardcoded Paths](#3-configuration-environment-variables--hardcoded-paths)
4. [Core Architectures (Macro to Micro)](#4-core-architectures-macro-to-micro)
   - [4.1 Dual-Server FastAPI Topology & Startup Lifecycle](#41-dual-server-fastapi-topology--startup-lifecycle)
   - [4.2 3-Tier Context & Knowledge Engine](#42-3-tier-context--knowledge-engine)
   - [4.3 Hybrid RAG, Chunking, Embeddings & Reciprocal Rank Fusion (RRF)](#43-hybrid-rag-chunking-embeddings--reciprocal-rank-fusion-rrf)
   - [4.4 Unified Conversational, Agentic & Streaming Voice Pipeline](#44-unified-conversational-agentic--streaming-voice-pipeline)
   - [4.5 Quince Hierarchical MCP & RTSI (Real-Time Stateful Interaction)](#45-quince-hierarchical-mcp--rtsi-real-time-stateful-interaction)
   - [4.6 WebSocket Full-Duplex Voice & Text Protocol (`basket-voice-v1`)](#46-websocket-full-duplex-voice--text-protocol-basket-voice-v1)
   - [4.7 LLM, STT & TTS Client Integrations + GBNF Grammar Engine](#47-llm-stt--tts-client-integrations--gbnf-grammar-engine)
   - [4.8 Central Google OAuth & Single-Use Ticket Handoff](#48-central-google-oauth--single-use-ticket-handoff)
   - [4.9 Operations Control Plane & Process Manager](#49-operations-control-plane--process-manager)
   - [4.10 Fruit Family Design System ("Quiet Utility") & Operations Dashboard](#410-fruit-family-design-system-quiet-utility--operations-dashboard)
5. [Complete REST & WebSocket API Reference](#5-complete-rest--websocket-api-reference)
   - [5.1 Basket Core AI Gateway (`127.0.0.1:10010`)](#51-basket-core-ai-gateway-12700110010)
   - [5.2 Basket Operations Control Plane (`127.0.0.1:10020`)](#52-basket-operations-control-plane-12700110020)
6. [Data Models, MongoDB Schemas & ChromaDB Collections](#6-data-models-mongodb-schemas--chromadb-collections)
7. [Service Registry, Loopback Subnetting & Reverse-Proxy Route Matrix](#7-service-registry-loopback-subnetting--reverse-proxy-route-matrix)
8. [BAT Orchestration & CLI Management](#8-bat-orchestration--cli-management)
9. [Testing Suite & Verification](#9-testing-suite--verification)
10. [Known Blindspots, Legacy Artifacts & Developer Gotchas](#10-known-blindspots-legacy-artifacts--developer-gotchas)

---

## 1. Executive Overview & Ecosystem Philosophy

**Basket** is the central operations cockpit, local-first AI inference hub, 3-tier context engine, and reverse-proxy coordinator for the **Fruits Ecosystem** (`plum`, `kiwi`, `banana`, `quince`, `lemon`, `cherry`).

It is built around five strict engineering principles:

1. **100% Local-First Execution**: All AI inference (`llama.cpp` CUDA LLM, `Qwen3-ASR` STT, `PocketTTS` TTS, `SentenceTransformer` embeddings, `CrossEncoder` reranking), database storage (MongoDB + ChromaDB), and reverse proxying (Nginx) run locally on `127.0.0.X` loopback interfaces.
2. **Dual-Server Separation of Concerns**:
   - **Basket Core AI Gateway (`run.py` -> `src/main.py` on `127.0.0.1:10010`)**: Handles LLM completions, streaming chat, hybrid RAG, 3-tier context sync, STT, TTS, Google OAuth handoff, and the `/ws` real-time voice/text WebSocket.
   - **Basket Operations Control Plane (`run_control.py` -> `src/control/server.py` on `127.0.0.1:10020`)**: Handles Windows process lifecycle management, hardware telemetry, Nginx config validation/reload, route reachability auditing, log tailing, and serves the compiled React SPA (`client/dist/`).
3. **Isolated Loopback Subnetting (`127.0.0.1` – `127.0.0.7`)**: Each Fruit application binds to its own loopback alias on standard port `10000` (plus `10010` for WS/MCP where applicable) behind a unified Nginx edge proxy (`*.jam` HTTPS domains), eliminating port collisions and CORS pre-flight overhead.
4. **Tiered Context Isolation**: Separates volatile session history, persistent knowledge notes, and unconditional system commands so behavioral rules are never dropped by vector similarity thresholds.
5. **Deterministic Process Tree Management**: Never uses blind `taskkill /IM python.exe`; instead verifies PIDs, creation timestamps, executable names, command-line/working-directory signatures, and listening TCP ports before terminating process trees.

---

## 2. Repository & Directory Topology

```text
Basket/
├── .env                          # Local environment overrides (gitignored)
├── .env.example                  # Default environment variable template
├── .gitignore                    # Ignores .venv, __pycache__, chromadb, logs, etc.
├── .gitmodules                   # Submodule declarations for banana, kiwi, lemon, plum, quince
├── Fruits.md                     # Authoritative Fruit integration & 3-collection contract guide
├── README.md                     # High-level project overview & visual tour
├── DOCUMENTATION.md              # This exhaustive technical reference
├── requirements.txt              # Pinned Python 3.10+ dependencies (FastAPI, ChromaDB, PyTorch, etc.)
├── run.py                        # Entrypoint for Basket Core AI Gateway (127.0.0.1:10010)
├── run_control.py                # Entrypoint for Basket Operations Control Plane (127.0.0.1:10020)
├── assets/                       # Shared ecosystem static assets & typefaces
├── chromadb/                     # Persistent ChromaDB SQLite + HNSW vector storage (chroma.sqlite3)
│
├── client/                       # Basket Operations Dashboard SPA (React 18 + Vite + Tailwind)
│   ├── index.html
│   ├── package.json              # Dev port 7011, React 18.3.1, Lucide icons, Vite 5.4.8
│   ├── vite.config.ts            # Proxies /api -> http://127.0.0.1:10020, builds to client/dist/
│   ├── tailwind.config.ts        # Fruit Family Design System tokens (Flat Orange #F97316, 7 type sizes)
│   ├── public/
│   │   ├── fonts/                # Local TTFs: Host Grotesk, Unbounded, Azeret Mono
│   │   ├── icons/                # Official ecosystem SVGs (basket, banana, cherry, kiwi, lemon, plum, quince, ai, llm, mongodb, nginx, stt, tts)
│   │   └── sfx/                  # Tactile UI audio: enter.mp3, back.mp3, notification.mp3, failed.mp3, scroll.mp3
│   └── src/
│       ├── main.tsx              # Mounts ThemeProvider -> SoundProvider -> ToastProvider -> App
│       ├── App.tsx               # 3-tab shell (overview, services, diagnostics), polling, Ctrl+Arrow nav
│       ├── index.css             # @font-face, .glass-capsule/.glass-panel/.glass-card, .btn-glass-primary
│       ├── api/client.ts         # Typed fetch wrapper over /api
│       ├── types/api.ts          # TypeScript interfaces mirroring control/server.py responses
│       ├── context/              # ThemeContext.tsx, SoundContext.tsx, ToastContext.tsx
│       ├── lib/                  # keyboard.ts (useShiftArrowCycle), sound.ts, serviceIcons.ts
│       ├── views/                # OverviewView.tsx, ServicesView.tsx, DiagnosticsView.tsx
│       └── components/           # Header, FloatingBottomBar, TelemetryHUD, SystemCommandBar, ModelsCard, FruitCard, ServiceRow, SegmentedControl, CustomSelect, LogViewer, RouteMatrix, OperationHistory, ToggleSwitch
│
├── docs/
│   ├── DESIGN.md                 # Fruit Family Design System v1.2.0 ("Quiet Utility") specification
│   ├── Fruits.md                 # Copy/reference of Fruits.md
│   ├── TODO.md                   # Ecosystem roadmap (memory scoping, RAG, MCP, RTSI, unified logging)
│   ├── screenshots/              # Dashboard UI screenshots
│   └── UI/                       # Kiwi UI extraction checklist, transfer specs, ui-design-tokens.json
│
├── fruits/                       # Autonomous Fruit application submodules / directories
│   ├── banana/                   # Media downloader, audio trimmer, music discovery (127.0.0.4:10000)
│   ├── cherry/                   # Productivity, calendar & habit accountability (127.0.0.7:10000) [local dir]
│   ├── kiwi/                     # Offline file converter & compression studio (127.0.0.3:10000)
│   ├── lemon/                    # Windows activity intelligence & RFC 1035 DNS firewall (127.0.0.6:10000)
│   ├── plum/                     # Intelligent email client (Node/Express + MongoDB) (127.0.0.2:10000, WS :10010)
│   └── quince/                   # Desktop voice companion, Chrome extension & MCP server (127.0.0.5:10000, MCP :10010)
│
├── infrastructure/               # 39 Windows BAT scripts + runtime state
│   ├── config.bat                # Shared ports, loopback hosts, model paths, Nginx & Mongo paths
│   ├── start.bat / stop.bat / restart.bat / status.bat
│   ├── logs/                     # Per-service persistent UTF-8 logs (<service_id>.log)
│   ├── run/                      # <service_id>.pid files and operations.json audit history
│   ├── all/                      # start.bat, restart.bat, end.bat, status.bat
│   ├── basket/                   # start.bat, restart.bat, end.bat
│   ├── cherry/                   # start.bat, restart.bat, end.bat
│   ├── llama/                    # start.bat, restart.bat, end.bat
│   ├── lms/                      # start.bat, restart.bat, end.bat
│   ├── mongodb/                  # start.bat, restart.bat, end.bat
│   ├── nginx/                    # start.bat, restart.bat, end.bat
│   ├── stt/                      # start.bat, restart.bat, end.bat
│   ├── tts/                      # start.bat, restart.bat, end.bat
│   └── fruits/                   # Per-fruit BAT triplets (banana, cherry, kiwi, lemon, plum, quince)
│
├── src/                          # Basket Python Backend
│   ├── main.py                   # Core FastAPI app (port 10010), CORS, routers, lifespan
│   ├── apis/                     # REST endpoints: auth.py, chat.py, context.py, llm.py, stt.py, tts.py
│   ├── clients/                  # External runtime clients: llama_llm.py, llama_stt.py, pocket_tts.py, quince_mcp.py, groq_llm.py, lm_studio.py
│   ├── control/                  # Control plane: registry.py, process_manager.py, manage.py, server.py
│   ├── core/                     # configs.py, state.py
│   ├── jobs/                     # jobs.py, load_models_job.py, refresh_session_job.py
│   ├── schemas/                  # Pydantic & dataclass schemas (Chat, Context, QuinceMCPTool, STT, TTS, Voice)
│   ├── services/                 # Business logic: bm25, chat, chunker, context, db, embedding, models, retrieval, session, vectordb
│   ├── socket/                   # ws.py (VoiceSession & /ws WebSocket handler)
│   └── utils/                    # utils.py (get_datetime)
│
└── tests/                        # Pytest suite (23 unit/contract tests across 5 files)
    ├── conftest.py
    ├── test_error_recovery_and_pipeline.py
    ├── test_fruit_backward_compat.py
    ├── test_quince_mcp_contract.py
    ├── test_rtsi_contract.py
    └── test_ws_async_and_barge_in.py
```

---

## 3. Configuration, Environment Variables & Hardcoded Paths

Configuration is loaded via `python-dotenv` in `src/core/configs.py`. Below is every configuration constant, its environment variable (if any), and its default value:

### 3.1 `src/core/configs.py` Constants

| Constant | Env Var | Default Value | Purpose |
|---|---|---|---|
| `MONGODB_URI` | `MONGODB_URI` | `mongodb://127.0.0.1:10000/` | Central MongoDB connection string |
| `BASKET_DB` | `BASKET_DB` | `basket` | Basket internal database name (`auth_tickets`, etc.) |
| `VECTOR_DB_PATH` | *(hardcoded)* | `./chromadb` | Persistent ChromaDB directory |
| `PATH_TO_QUINCE` | *(hardcoded)* | `Path(r"C:\Users\ADMIN\OneDrive\CODES\Projects\Projects\Basket\fruits\quince")` | Used for stdio MCP fallback |
| `EMBEDDING_MODEL_NAME` | *(hardcoded)* | `jinaai/jina-embeddings-v5-text-nano` | Dense embedding model (comment notes secondary `Qwen/Qwen3-Embedding-0.6B`) |
| `RERANKER_MODEL_NAME` | *(hardcoded)* | `cross-encoder/ettin-reranker-32m-v1` | Cross-encoder reranker (comment notes secondary `jinaai/jina-reranker-v3.5`) |
| `BASKET_HOST` | `BASKET_HOST` | `127.0.0.1` | Core API bind host |
| `BASKET_PORT` | `BASKET_PORT` | `10010` | Core API bind port |
| `PRODUCTION` | `PRODUCTION` | `true` (`.env.example` sets `False`) | Production flag |
| `WS_PATH` | *(hardcoded)* | `/ws` | WebSocket endpoint path |
| `LLM_HOST` / `LLM_PORT` | `LLM_HOST` / `LLM_PORT` | `127.0.0.1` / `10030` | `llama-server.exe` LLM upstream |
| `LLM_DEFAULT_CONTEXT_LENGTH` | *(hardcoded)* | `12000` | Default context length reference |
| `LLM_DEFAULT_ID` | *(hardcoded)* | `quince-llm` | Default model alias sent to `llama.cpp` |
| `LLM_ROOT_SYSTEM_PROMPT` | *(hardcoded)* | `""` | Root system prompt prepended in LLM clients |
| `GROQ_API_KEY` / `GROQ_LLM_MODEL` | `GROQ_API_KEY` / `GROQ_LLM_MODEL` | `"NONE"` / `"qwen/qwen3.8-27b"` | Optional Groq cloud LLM client |
| `STT_HOST` / `STT_PORT` | `STT_HOST` / `STT_PORT` | `127.0.0.1` / `10040` | `Qwen3-ASR` `llama-server.exe` upstream |
| `DEFAULT_STT_MODEL` | *(hardcoded)* | `Qwen3-ASR-0.6B-Q8_0` | Sent in multipart `model` field to STT |
| `TTS_HOST` / `TTS_PORT` | `TTS_HOST` / `TTS_PORT` | `127.0.0.1` / `10050` | `PocketTTS` upstream |
| `DEFAULT_TTS_VOICE` / `DEFAULT_TTS_TEMP` | *(hardcoded)* | `"jane"` / `0.75` | Default TTS voice & temperature |
| `DEFAULT_VECTORDB_N` / `DEFAULT_BM25_N` | *(hardcoded)* | `20` / `20` | Default candidate pool sizes |
| `DEFAULT_CANDIDATES_FOR_RERANKING` / `TOP_K` | *(hardcoded)* | `10` / `10` | Rerank pool and final top-k |
| `CHAT_CHUNK_SIZE` / `CHAT_CHUNK_OVERLAP` | *(hardcoded)* | `600` / `80` | `RecursiveCharacterTextSplitter` sizes |
| `MCP_TOOL_CALL_LIMIT` | *(hardcoded)* | `20` | Default max hops in `agent_loop` |
| `AGENT_MAX_TOKENS` / `AGENT_REPEAT_PENALTY` | *(hardcoded)* | `512` / `1.2` | Agent tool-selection generation limits |
| `AGENT_RETRY_MAX_TOKENS` / `AGENT_RETRY_REPEAT_PENALTY` | *(hardcoded)* | `60` / `1.3` | Agent retry generation limits |
| `QUINCE_MCP_HOST` / `QUINCE_MCP_PORT` | `QUINCE_MCP_HOST` / `QUINCE_MCP_PORT` | `127.0.0.5` / `10010` | Quince MCP server endpoint |
| `QUINCE_MCP_URL` | `QUINCE_MCP_URL` | `http://127.0.0.5:10010/mcp` | Streamable HTTP MCP URL |
| `QUINCE_MCP_TRANSPORT` | `QUINCE_MCP_TRANSPORT` | `streamable-http` | Preferred MCP transport |
| `QUINCE_MCP_CALL_TIMEOUT` | `QUINCE_MCP_CALL_TIMEOUT` | `30.0` | Hard per-call MCP timeout (seconds) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | `""` / `""` | Google OAuth2 client credentials |
| `GOOGLE_REDIRECT_URI` | `GOOGLE_REDIRECT_URI` | `http://localhost:10010/user/auth/callback` | OAuth2 redirect URI |

### 3.2 Hardcoded Host Paths in `registry.py` & `config.bat`
Developers setting up on a new machine must update these Windows paths in `src/control/registry.py`, `src/core/configs.py`, and `infrastructure/config.bat`:
- `BASKET_ROOT`: `C:\Users\ADMIN\OneDrive\CODES\Projects\Projects\Basket`
- `NGINX`: `C:\nginx\nginx.exe`, `C:\nginx\conf\nginx.conf`, `C:\nginx\logs`
- `MONGODB`: `C:\project-data\basket`
- `LLAMA_CUDA_EXE`: `C:\llama-cuda\llama-server.exe`
- `LLM_MODEL`: `C:\Users\ADMIN\models\Qwen3.5-4B-Q4_K_M\Qwen3.5-4B-Q4_K_M.gguf` + `mmproj-Qwen3.5-4B-BF16.gguf`
- `STT_EXE`: `C:\Users\ADMIN\AppData\Local\Microsoft\WinGet\Packages\ggml.llamacpp_Microsoft.Winget.Source_8wekyb3d8bbwe\llama-server.exe`
- `ASR_MODEL`: `C:\Users\ADMIN\models\qwen3-asr-0.6b-q4\Qwen3-ASR-0.6B.Q4_K_M.gguf` + `Qwen3-ASR-0.6B.mmproj-Q8_0.gguf`
- `POCKET_TTS_ROOT`: `C:\pocket-tts\.venv\Scripts\pocket-tts.exe`

---

## 4. Core Architectures (Macro to Micro)

### 4.1 Dual-Server FastAPI Topology & Startup Lifecycle

1. **Basket Core (`src/main.py`)**:
   - Reconfigures `sys.stdout` and `sys.stderr` to `utf-8` with `errors="replace"` at import time to prevent Windows `cp1252` encoding crashes on Unicode box-drawing logs.
   - Runs `lifespan(app)` -> `await run_jobs()` (`src/jobs/jobs.py`), which executes sequentially:
     1. `load_models()` (`src/jobs/load_models_job.py`): Preloads `SentenceTransformer` (`EMBEDDING_MODEL_NAME`) and `CrossEncoder` (`RERANKER_MODEL_NAME`) on CPU via `ModelManager`, then attempts `quince_mcp.start()` with a 4.0s timeout (deferring on-demand if Quince MCP isn't up yet).
     2. `clear_session()` (`src/jobs/refresh_session_job.py`): Clears `quince_memory` short-term ChromaDB records and deletes temporary commands (`is_temporary: True`) in `quince.commands`.
     3. `tiered_context.sync_all_fruits_startup()`: Iterates over `ALL_REGISTERED_FRUITS = ["banana", "plum", "kiwi", "quince", "lemon", "cherry"]`, loading `<fruit>.commands` into `_commands_cache` and indexing `<fruit>.notes` into `persistent_notes` ChromaDB + `persistent_bm25`.
   - Mounts 7 routers (`llmRouter`, `sttRouter`, `ttsRouter`, `context_router`, `chatRouter`, `authRouter`, `wsRouter`) plus a root-level `POST /completion` alias.
2. **Basket Control (`src/control/server.py`)**:
   - Runs on `127.0.0.1:10020` via `run_control.py`.
   - Exposes `/api/*` for process orchestration, telemetry, logs, routes, and Nginx control.
   - Serves `client/dist/` via a catch-all `/{full_path:path}` SPA handler (never intercepting `/api*`).

### 4.2 3-Tier Context & Knowledge Engine

Implemented as a singleton `tiered_context = TieredContextManager()` in `src/services/context/tiered_context.py`:

| Tier | Backing Stores | Isolation Key | Lifecycle & Indexing | Retrieval Weight |
|---|---|---|---|---|
| **Tier 1: Volatile Chat** | `volatile_chats` (ChromaDB) + `volatile_bm25` (BM25Okapi) + MongoDB `<fruit>.chats` | `application` + `chat_id` | On `chat_id` switch (`_active_fruit_chats[app] != chat_id`), purges prior chunks for `application` and indexes all messages from `<fruit>.chats`. On turn completion, `append_chat_turn()` pushes to MongoDB and performs $O(1)$ batch upsert. | RRF ($k=60$, $W_{\text{vec}}=0.6, W_{\text{bm25}}=0.4$), top 4 chunks (`<CONVERSATION_CONTEXT>`) |
| **Tier 2: Persistent Notes** | `persistent_notes` (ChromaDB) + `persistent_bm25` (BM25Okapi) + MongoDB `<fruit>.notes` | `application` + `note_id` | Full sync on startup (`sync_fruit_notes`); incremental mutations via `POST /context/notes/sync` (`upsert_note` / `delete_note`). | RRF ($k=60$, $W_{\text{vec}}=0.5, W_{\text{bm25}}=0.5$), top 3 chunks (`<RELEVANT_NOTES>`) |
| **Tier 3: Stitched Commands** | `_commands_cache[application]` + MongoDB `<fruit>.commands` | `application` | Loaded on startup (`sync_fruit_commands`) or lazily on first `get_formatted_commands()`. Synced via `POST /context/commands/sync`. **Zero vector/BM25 search.** | Unconditionally stitched verbatim inside `<SYSTEM_COMMANDS>` on every turn |

**Legacy Fallback (`chat_id is None`)**: When `chat_id` is omitted in `retrieve_context()` (`src/services/chat/chat_pipeline.py`), Basket falls back to the legacy per-application `Memory` (`memory` ChromaDB collection) + `_get_bm25_mem` + `_get_commands` path, and appends turns via `append_chat_to_memory()` (`src/services/session/session.py`).

### 4.3 Hybrid RAG, Chunking, Embeddings & Reciprocal Rank Fusion (RRF)

- **Chunking (`src/services/chunker/chat_chunker.py` & `tiered_context.py`)**: Uses `RecursiveCharacterTextSplitter` with `chunk_size=600`, `chunk_overlap=80`, and separators `["\n\n", "\n", ". ", "? ", "! ", ", ", " ", ""]`.
- **Dense Embeddings (`src/services/embedding/embedder.py`)**: Uses `jinaai/jina-embeddings-v5-text-nano` on CPU (`trust_remote_code=True`) with `normalize_embeddings=True` and `task="retrieval"`. Batch ingestion uses `batch_encode(..., batch_size=64)`.
- **ChromaDB Similarity (`src/services/vectordb/memory.py`)**: Converts Chroma cosine distance $d$ into a bounded similarity score via $\text{score} = \frac{1}{1 + \max(0, d)}$. Supports `$and` and `$in` metadata filters via `_build_where_filter()`.
- **Sparse Lexical Search (`src/services/bm25/bm25.py`)**: Custom `BM25` wrapper over `rank_bm25.BM25Okapi`. Tokenizes with `re.findall(r"\b\w+\b", text.lower())`, caches `tokenized_documents`, supports `bulk_upsert()` (single index rebuild), and implements MongoDB-style metadata filtering (`$and`, `$or`, `$eq`, `$ne`, `$in`, `$nin`, list membership, exact match).
- **Reciprocal Rank Fusion (`src/services/retrieval/chat_retriever.py`)**:
  $$\text{RRF}(d) = \sum_{m \in \{\text{vector}, \text{bm25}\}} \frac{W_m}{60 + \text{Rank}_m(d)}$$
- **Optional Cross-Encoder Reranking**: When `use_reranker=True`, `rerank()` scores `(query, document)` pairs using `cross-encoder/ettin-reranker-32m-v1` inside `asyncio.to_thread()` and falls back to RRF order if the model fails.

### 4.4 Unified Conversational, Agentic & Streaming Voice Pipeline

Implemented in `src/services/chat/chat_pipeline.py`:

1. **Entrypoints**:
   - `chat_pipeline(...)`: Dispatches to `text_to_voice` (if `text` is non-empty) or `voice_to_voice` (if `audio_stream` is provided).
   - `voice_to_voice(...)`: Collects PCM16 audio, runs `speech_to_text()` (or uses `final_transcript_hint`), emits `stt.started` / `stt.final`, and delegates to `_run_conversational_turn(..., is_voice=True)`.
   - `text_to_voice(...)`: Emits `pipeline.started`, delegates to `_run_conversational_turn(..., is_voice=False)`, and emits `pipeline.completed`.
2. **Turn Execution (`_run_conversational_turn`)**:
   - Calls `retrieve_context()` to assemble `<SYSTEM_COMMANDS>`, `<CONVERSATION_CONTEXT>`, `<RELEVANT_NOTES>`, `Your Exact Previous Response:` (for `quince`), and `DateTime at the moment: ...`.
   - Appends an anti-hallucination system guardrail (*"Never invent facts..."*).
   - **Agentic Bypass (`skip_agent`)**: Bypassed for all non-`quince` fruits (`config.application != "quince"`) and for pure trivial greetings on Quince voice (`fast_path_greetings=True` and `_is_trivial_greeting(user_text)`).
   - Otherwise, runs `agent_loop()` concurrently while draining an `asyncio.Queue` of live `PipelineEvent`s (`rtsi.session`, `rtsi.speak`, `rtsi.await_user`, `tts.started`, `tts.audio`, `tts.completed`).
   - Calls `summarize_agent_actions()` to inject the last 8 tool actions/results into `speaking_conversation`, then prunes to `max_total_chars=30000`.
3. **Adaptive `TextChunker` & `llm_to_speech`**:
   - Streams LLM tokens from `get_llm_response_stream()` into `TextChunker`:
     - **First chunk**: Releases on hard boundary at $\ge 24$ chars, soft boundary (`, ; :`) at $\ge 24$ chars, or whitespace split at $\ge 110$ chars (`first_chunk_max_chars`) for sub-second TTFA.
     - **Subsequent chunks**: Requires hard boundary (`. ? ! \n`) at $\ge 50$ chars (ignoring non-terminal periods like `v1.2`, `Dr.`, `U.S.`), soft boundary at $\ge 190$ chars, or safety whitespace split at `320` chars (`preferred_chars=200`).
   - Producer pushes phrases into `phrase_queue = asyncio.Queue(maxsize=8)` while consumer streams 24kHz 16-bit mono PCM bytes from `stream_tts_pcm()`.
4. **Error Recovery**: Catches context-overflow (`16128` / `exceed` / `context`), browser-extension disconnect (`extension` / `bridge`), and generic errors, synthesizing a graceful spoken fallback response and persisting `final_response` to `tiered_context`.

### 4.5 Quince Hierarchical MCP & RTSI (Real-Time Stateful Interaction)

- **Client (`src/clients/quince_mcp.py`)**:
  - Connects to Quince MCP via `streamable-http` (`http://127.0.0.5:10010/mcp`) and automatically falls back to `stdio` subprocess (`fruits/quince/.venv/Scripts/python.exe run_mcp.py --transport stdio`).
  - Wraps every tool call in `navigate(tool_id=..., arguments=...)` with a hard `asyncio.wait_for(..., timeout=30.0)` (no blind retries on timeout; reconnects once on transport error).
  - Parses JSON tool output and tracks `session_active` (cleared on `terminate`, `root--chat`, `terminate=True`, or `rtsi.state == "ENDED"`).
- **RTSI Control Metadata (`src/schemas/QuinceMCPTool.py`)**:
  - `extract_rtsi_metadata(payload)` extracts control fields **before** `_clean_tool_result_for_llm()` strips them from the LLM's tool-result message:
    - `mode_prompt`: Replaces `AGENT_TOOL_CALL_REMINDER` for subsequent hops.
    - `speak`: Immediately emits `rtsi.speak` and streams TTS audio mid-loop via `_emit_spoken_cue()`.
    - `replaces`: Compacts prior tool observations matching `replaces_key` to `"[superseded]"` so stale DOM snapshots don't blow up the context window.
    - `max_hops`: Dynamically adjusts `hop_limit` (capped at `max_hop_ceiling = 100`).
    - `await_user`: Pauses the agent loop, emits `rtsi.await_user`, waits for `await_user_handler` (with `timeout_s`, default `60.0`), and forwards the user's answer (or `"no"`/`""` on timeout) directly to `root--browser--provide-answer` (up to 3 rounds).
    - `rtsi_outcome`: Preserved for outcome tracking.
- **Agent Loop Guardrails (`src/services/chat/chat_pipeline.py`)**:
  - `_prune_agent_messages(..., max_total_chars=28000)`: Keeps `AGENT_SYSTEM_PROMPT`, initial user message, and last 6 messages (3 tool-call/result pairs), compacting older calls.
  - `_aggressively_compact_for_context()`: Emergency compaction on `llama.cpp` HTTP 400 / context-size errors.
  - `max_consecutive_errors=3`: Exits loop cleanly after 3 consecutive recoverable tool failures (or immediately on `recoverable=False`).
  - **Non-RTSI Repeat-Call Guard**: Detects identical `(tool_id, arguments)` pairs outside RTSI; injects a system notice on repeat 1 and terminates the loop on repeat 2.

### 4.6 WebSocket Full-Duplex Voice & Text Protocol (`basket-voice-v1`)

Implemented in `src/socket/ws.py` (`@router.websocket("/ws")`):

- **On Connect**: Runs `clear_session()`, creates a MongoDB session via `create_session("quince")`, and sends:
  ```json
  {
    "application": "quince",
    "type": "ready",
    "protocol": "basket-voice-v1",
    "transport": "websocket",
    "text_input": true,
    "audio_input": { "encoding": "pcm_s16le", "sample_rate": 16000, "channels": 1 },
    "audio_output": { "encoding": "pcm_s16le", "sample_rate": 24000, "channels": 1 }
  }
  ```
- **Client -> Server Messages**:
  - **JSON Control Frames**:
    - `start` (`VoiceStartRequest`): Validates `sample_rate == 16000` and application lock, opens `LlamaRealtimeSession`, supports **barge-in** (cancels any active non-`await_user` turn and terminates active MCP session before starting).
    - **Binary Frames**: Raw 16kHz PCM16 mono audio (must have even byte length); buffered in `audio_buffer` and forwarded to `stt_session.send_audio()`.
    - `stop`: Commits `LlamaRealtimeSession`, spawns `_run_voice_turn` (or resolves `await_user` via `_complete_await_user_voice` if paused on a prompt).
    - `text` / `text_input` (`TextInputRequest`): If `is_awaiting_user()`, resolves the pending `asyncio.Future`; otherwise barges in on any active turn and spawns `_run_text_turn`.
    - `await_user_response` / `user_answer`: Resolves pending `await_user` prompt with `answer` or `text`.
    - `ping` -> responds with `{"type": "pong"}`.
    - `cancel`: Clears STT buffer, cancels active turn & MCP session, resets state, sends `{"type": "cancelled"}`.
- **Server -> Client Events**:
  - JSON events (`started`, `stt.started`, `stt.final`, `rtsi.speak`, `rtsi.await_user`, `llm.token`, `llm.final`, `tts.started`, `tts.completed`, `pipeline.started`, `pipeline.completed`, `error`, `cancelled`, `pong`) — all automatically tagged with `"application": self.application`.
  - Binary frames: Raw 24kHz 16-bit mono PCM audio chunks from `tts.audio`.

### 4.7 LLM, STT & TTS Client Integrations + GBNF Grammar Engine

- **`llama_llm.py` (`127.0.0.1:10030`)**:
  - OpenAI-compatible `/v1/chat/completions` & `/v1/models` client using `httpx.AsyncClient(read=None)`.
  - Forces `"chat_template_kwargs": {"enable_thinking": False}` and strips `</thinking>` tags in `_abstract_response()`.
  - **GBNF Validation (`validate_gbnf`)**: Enforces `max_length=65536`, non-empty `root ::= ...` rule, balanced parentheses, and closed string/charset literals; rejects requests combining `grammar` with `tools`, `tool_choice != "none"`, `is_tool_call_request`, or `abstract_tool_use` (HTTP 422).
  - **Grammar-Constrained Tool Calling (`_get_tool_call_grammar`)**: Dynamically compiles OpenAI tool schemas into a GBNF grammar enforcing `<tool_call>\n<function=NAME>\n<parameter=ARG>\nVALUE\n</parameter>\n</function>\n</tool_call>\n` with `temperature=0` and `repeat_penalty=1.0`, then parses responses via `_parse_grammar_tool_call()` if native `tool_calls` are absent.
- **`llama_stt.py` (`127.0.0.1:10040`)**:
  - Converts PCM16 mono bytes to WAV (`_pcm16_to_wav`), posts multipart form-data to `/v1/audio/transcriptions` with `model=Qwen3-ASR-0.6B-Q8_0`, `language="en"`.
  - Strips `<asr_text>` markers and leading `language english` / `language en` prefixes via `_clean_transcription()`.
  - `LlamaRealtimeSession` buffers streaming PCM frames and runs full-buffer transcription on `wait_for_final()`.
- **`pocket_tts.py` (`127.0.0.1:10050`)**:
  - Posts form-data (`text`, `voice_url`, `temperature`) to `/tts`.
  - **`_StreamingWAVParser`**: A custom incremental RIFF/WAVE header state machine (`RIFF` -> `fmt ` -> `data`) that validates `audio_format == 1` (PCM), `channels == 1` (mono), and `sample_width == 2` (16-bit), then immediately yields raw PCM bytes without waiting for the entire WAV payload to finish.
- **`groq_llm.py`**: Optional `AsyncGroq` client mirroring `_chat`, `_chat_completion_non_streaming`, and `_chat_completion_streaming`.
- **`lm_studio.py`**: Legacy LM Studio client (see Section 10 for stale import caveat).

### 4.8 Central Google OAuth & Single-Use Ticket Handoff

Implemented in `src/apis/auth.py` so all `.jam` apps share a single Google Cloud OAuth redirect URI (`http://localhost:10010/user/auth/callback`):

1. Fruit requests `GET /auth/url?fruit=<name>&action=login` -> Basket returns Google OAuth2 URL with base64-encoded `state` JSON (`fruit`, `action`, `userEmail`, `targetMailbox`, `timestamp`) and Gmail + profile scopes.
2. Google redirects to `GET /user/auth/callback` (or `/auth/callback`).
3. Basket exchanges `code` at `https://oauth2.googleapis.com/token`, fetches `https://www.googleapis.com/oauth2/v2/userinfo`, generates `ticket_<32-byte-urlsafe>`, stores it in `basket.auth_tickets` (with a **180-second MongoDB TTL index** and unique `ticket_id` index), and redirects `302` to `https://api.<fruit>.jam/user/auth/handoff?ticket=<ticket_id>`.
4. The Fruit backend atomically redeems and deletes the ticket via `POST /auth/ticket/redeem` or `GET /auth/ticket/{ticket_id}` (`find_one_and_delete`).

### 4.9 Operations Control Plane & Process Manager

Implemented in `src/control/` (`registry.py`, `process_manager.py`, `manage.py`, `server.py`):

- **Process Discovery (`ServiceManager.find_process`)**:
  1. Reads `infrastructure/run/<service_id>.pid` (`<pid>:<create_time>`) and validates `p.create_time()` within a `2.0s` tolerance + `match_exe_names` + `_matches_process()`.
  2. Scans `psutil.net_connections(kind="inet")` for `CONN_LISTEN` on `match_ports` & `host`, with a Windows `netstat -ano | findstr` fallback for cross-session elevation boundaries.
  3. Falls back to `psutil.process_iter` matching `match_exe_names`, `match_cmdline_contains` (checked against both `cmdline` and `cwd`), and `match_ports`. Special guard: `basket-api` explicitly rejects processes whose command/cwd contains `"fruits"`.
- **Starting (`ServiceManager.start`)**: On Windows, launches detached hidden processes via `powershell.exe Start-Process cmd.exe` redirecting stdout+stderr (`>> "<service_id>.log" 2>&1`) with `PYTHONUNBUFFERED=1` and `PYTHONIOENCODING=utf-8`, then polls up to 12×0.5s (30×0.5s for `fruit-lemon` and `fruit-cherry`).
- **Stopping (`ServiceManager.stop`)**: Executes `custom_stop` if defined (used by `nginx`), otherwise collects `proc.children(recursive=True) + [proc]`, calls `terminate()`, waits `3.0s`, and force-kills survivors (`p.kill()` or `taskkill /F /T /PID`).
- **Batch Ordering**:
  - `start_all_services()`: Sorts by `startup_priority` ascending (`mongodb` 10 -> `llm-llama` 20 -> `stt-qwen` 25 -> `tts-pocket` 28 -> `basket-api` 30 -> fruits 40–48 -> `nginx` 55 -> `basket-control` 60). **Explicitly skips `fruit-lemon`**.
  - `stop_all_services()`: Sorts by `shutdown_priority` ascending (`nginx` 30 -> fruits 42–50 -> `basket-api` 60 -> `tts-pocket` 68 -> `stt-qwen` 70 -> `llm-llama` 75 -> `mongodb` 90). **Explicitly skips `basket-control`**.
- **Operations Audit**: Persists the last 200 actions to `infrastructure/run/operations.json`.
- **Hardware Telemetry (`get_system_telemetry`)**: Reads `psutil` CPU/RAM, Windows WMI `Win32_PerfFormattedData_Counters_ThermalZoneInformation` (cached 0.9s), and `nvidia-smi` CSV query for GPU utilization, temperature, and VRAM.

### 4.10 Fruit Family Design System ("Quiet Utility") & Operations Dashboard

The React 18 + Vite + TypeScript frontend (`client/`) implements `docs/DESIGN.md` v1.2.0:
- **Color & Glass**: Light canvas `#F8F9F5` / Dark canvas `#121310`, Basket flat vibrant orange accent `#F97316` (`.btn-glass-primary` strictly flat, zero gradients/shadows), and 3 optical glass tiers (`.glass-capsule` 15px blur, `.glass-panel` 12px blur + 160% saturate, `.glass-card` 10px blur + 150% saturate) with `@supports not (backdrop-filter: blur(1px))` solid fallbacks.
- **Typography**: Local variable TTFs (`Host Grotesk` sans, `Unbounded` display, `Azeret Mono` logs/metrics) capped at 7 sizes (`micro` 10px, `caption` 12px, `body` 14px, `subtitle` 16px, `title` 20px, `pagetitle` 24px, `hero` 36px).
- **Contexts**:
  - `ThemeContext.tsx`: Auto-initializes from time of day (`06:00–18:59` = `light`, `19:00–05:59` = `dark`).
  - `SoundContext.tsx` & `sound.ts`: Plays `/sfx/{enter,back,notification,failed,scroll}.mp3` with a 140ms throttle on `scroll` and silent failure on autoplay blocks.
  - `ToastContext.tsx`: Max 4 visible toasts, 4200ms auto-dismiss, paired with `playNotification()` / `playFailed()`.
- **Views & Polling (`App.tsx`)**:
  - Polls `/api/system/telemetry` every **5s** and `/api/overview`, `/api/nginx/status`, `/api/routes`, `/api/operations` every **10s** (only when `document.visibilityState === 'visible'`).
  - Keyboard shortcuts: `Ctrl/Cmd + ArrowLeft/ArrowRight` cycles main tabs (`overview`, `services`, `diagnostics`); `Shift + ArrowLeft/ArrowRight` cycles sub-filters via `useShiftArrowCycle`.
  - `OverviewView` excludes `quince` from the Fruit cards grid (since Quince is managed as background runtime/MCP in `ServicesView`) and renders `ModelsCard` first, followed by `plum`, `kiwi`, `banana`, `lemon`, `cherry`.

---

## 5. Complete REST & WebSocket API Reference

### 5.1 Basket Core AI Gateway (`127.0.0.1:10010`)

All endpoints support `X-Basket-Application: <fruit_name>` and `X-Request-ID` headers.

| Method & Path | Handler (`src/apis/`) | Request / Query | Response |
|---|---|---|---|
| `GET /` | `main.py:hello` | — | Calls `quince_mcp.tool_call("root")` and returns `{"tools": ...}` |
| `POST /chat` & `POST /chat/text` | `chat.py:chat_text_endpoint` | `TextInputRequest` | SSE stream (`event: delta`, `event: done`, plus raw `data: {"type": ..., "data": ..., "chat_id": ...}`) |
| `POST /completion` & `POST /llm/completion` | `llm.py:completion_endpoint` | `CompletionRequest` (`prompt`/`text`, `application`, `system_prompt`, `grammar`, `context`, `chat_id`, `retrieve_chat`, `retrieve_notes`, `stream`) | JSON `{status, content, application, model, usage, raw}` or `text/plain` stream |
| `POST /llm/chat` | `llm.py:chat` | `ChatRequest` | Raw/abstracted LLM completion or `text/plain` stream |
| `POST /llm/embeddings` | `llm.py:create_embeddings_endpoint` | `EmbeddingRequest` (`input: str \| list[str]`) | OpenAI-compatible embedding list (`jina-embeddings-v5-text-nano`) |
| `GET /llm/models` | `llm.py:get_models` | — | Proxies `llama.cpp` `/v1/models` |
| `POST /llm/load` | `llm.py:load_model` | Query `model_id` | Verifies model availability in `llama.cpp` |
| `POST /llm/unload` & `/llm/unload-all` | `llm.py` | Query `instance_id` | Returns HTTP `501` (unsupported in `llama.cpp` REST) |
| `POST /stt/transcribe` | `stt.py:transcribe` | Multipart `file`, `prompt?`, `stream=false` | Normalized `{"text": ..., ...}` from `Qwen3-ASR` (HTTP 400 if `stream=true`) |
| `POST /tts/synthesize` | `tts.py:synthesize` | `TTSRequest` (`text`, `voice`, `temperature`, `stream`) | `audio/wav` response or streaming `audio/wav` |
| `POST /context/rag/ingest` | `context.py:rag_ingest_endpoint` | `RAGIngestRequest` (`text` and/or `documents`) | `{status, application, count, chunks}` |
| `POST /context/rag/query` | `context.py:rag_query_endpoint` | `RAGQueryRequest` | `{status, query, application, count, results}` |
| `POST /context/rag/delete` | `context.py:rag_delete_endpoint` | `RAGDeleteRequest` (`ids` / `metadata_filter`) | `{status, application, deleted_count}` |
| `POST /context/rag/clear` | `context.py:rag_clear_endpoint` | `RAGClearRequest` (`short_term` \| `long_term` \| `all`) | `{status, application, memory_type}` |
| `POST /context/notes/sync` | `context.py:sync_note_endpoint` | `NoteSyncRequest` (`upsert` \| `delete`) | `{status, action, note_id, chunks_indexed?}` |
| `POST /context/commands/sync` | `context.py:sync_command_endpoint` | `CommandSyncRequest` (`upsert` \| `delete`) | `{status, action, command_id, command?}` |
| `POST /context/rag/tiered-query` | `context.py:tiered_query_endpoint` | `TieredQueryRequest` | `{status, application, results}` (`chat_chunks`, `notes_chunks`, `all_fused`) |
| `POST /context/memory/*` | `context.py` | `add`, `get`, `get_all`, `delete` (DELETE), `delete_all` | Legacy `DBMemory` CRUD |
| `POST /context/command/*` | `context.py` | `add`, `get_all`, `delete`, `delete_all` | Legacy `Command` CRUD |
| `GET /auth/url` | `auth.py:get_google_auth_url` | Query `fruit`, `action`, `user_email`, `target_mailbox` | `{success, auth_url, client_id, redirect_uri, state}` |
| `GET /user/auth/callback` & `GET /auth/callback` | `auth.py:google_auth_callback` | Query `code`, `state`, `error` | 302 redirect to `https://api.<fruit>.jam/user/auth/handoff?ticket=...` |
| `POST /auth/ticket/redeem` & `GET /auth/ticket/{ticket_id}` | `auth.py` | `ticket_id` | Atomically returns & deletes `{success, ticket}` |
| `WS /ws` | `socket/ws.py:stt_stream` | JSON control + binary 16kHz PCM16 | JSON events + binary 24kHz PCM16 |

### 5.2 Basket Operations Control Plane (`127.0.0.1:10020`)

| Method & Path | Description |
|---|---|
| `GET /api/health` | Returns `{"status": "healthy", "service": "basket-control", "port": 10020}` |
| `GET /api/system/telemetry` | Live CPU %, logical cores, WMI CPU temp, RAM GB/%, NVIDIA GPU/VRAM |
| `GET /api/overview` | Aggregated metrics, telemetry, 14 service statuses, 6 fruits, 10 recent operations |
| `GET /api/services` & `GET /api/services/{id}` | Detailed status, PID, port, memory MB, CPU %, uptime, health message |
| `POST /api/services/{id}/{start\|end\|restart}` | Individual lifecycle control (special async self-restart for `basket-control`) |
| `POST /api/services/all/{start\|end\|restart}` | Dependency-ordered ecosystem orchestration |
| `POST /api/models/{start\|end\|restart}` | Batch control for `["llm-llama", "tts-pocket", "stt-qwen"]` |
| `GET /api/fruits` & `POST /api/fruits/{id}/{start\|end\|restart}` | Fruit directory + component lifecycle control |
| `GET /api/logs/{service_id}?tail=150` | Tails `10`–`1000` lines (merges & timestamp-sorts `error.log` + `access.log` for `nginx`) |
| `GET /api/routes` | Concurrent HTTP reachability check of all 20 `KNOWN_ROUTES` |
| `GET /api/operations?limit=50` | Returns up to 200 records from `infrastructure/run/operations.json` |
| `GET /api/nginx/status` | Nginx process status + port 80/443 checks |
| `POST /api/nginx/validate` & `POST /api/nginx/reload` | Runs `nginx -t` and `nginx -s reload` |
| `GET /{full_path:path}` | Serves `client/dist/` static files or `index.html` SPA fallback |

---

## 6. Data Models, MongoDB Schemas & ChromaDB Collections

### 6.1 MongoDB (`mongodb://127.0.0.1:10000/`)

- **`basket.auth_tickets`**: `{ ticket_id, fruit, action, tokens: { access_token, refresh_token, id_token, expires_in, expiry_date }, userInfo, stateData, created_at }` (180s TTL index on `created_at`, unique index on `ticket_id`).
- **Per-Fruit `<fruit>.chats`**:
  - *TieredContextManager schema*: `{ _id, session_id, title, application, messages: [{ role, content, created_at }], created_at, updated_at }` (note: `ensure_chat_indexed` reads `messages` or `chats`).
  - *Legacy `Chat` class (`src/services/db/chats/chats.py`) schema*: `{ session_id, chats: [{ role, content }], application, session_number, session_length, created_at, updated_at }`.
- **Per-Fruit `<fruit>.notes`**: `{ _id, title, content, tags, metadata, application, created_at, updated_at }`.
- **Per-Fruit `<fruit>.commands`**: `{ _id, command, is_active, is_temporary, application, created_at, updated_at }`.
- **Per-Fruit `<fruit>.memory`** (legacy `DBMemory`): `{ memory_id, memory, is_temporary, application, memory_number }`.

### 6.2 ChromaDB (`./chromadb/chroma.sqlite3`)

| Collection Name | Used By | Metadata Keys |
|---|---|---|
| `volatile_chats` | `TieredContextManager` (Tier 1) | `application`, `chat_id`, `role`, `source`, `tier="chat"`, `message_index`/`chunk_index`, `created_at` |
| `persistent_notes` | `TieredContextManager` (Tier 2) | `application`, `note_id`, `title`, `tier="notes"`, `memory_type="long_term"`, `chunk_index`, `created_at`, `updated_at`, `meta_*` |
| `memory` | Legacy `Memory` & `/context/rag/*` | `application`, `session_id`, `memory_type`, `source`, `created_at`, plus custom `extra_metadata` |

---

## 7. Service Registry, Loopback Subnetting & Reverse-Proxy Route Matrix

### 7.1 Registered Services (`src/control/registry.py` — 14 Services)

| Service ID | Category | Loopback | Health Check | Startup / Shutdown Priority | Task Scheduler |
|---|---|---|---|---|---|
| `mongodb` | `database` | `127.0.0.1:10000` | TCP `10000` | `10` / `90` | — |
| `llm-llama` | `llm` | `127.0.0.1:10030` | HTTP `GET /health` | `20` / `75` | — |
| `stt-qwen` | `speech` | `127.0.0.1:10040` | HTTP `GET /health` | `25` / `70` | — |
| `tts-pocket` | `speech` | `127.0.0.1:10050` | TCP `10050` | `28` / `68` | — |
| `basket-api` | `infrastructure` | `127.0.0.1:10010` | HTTP `GET /docs` | `30` / `60` | `Basket Server` |
| `fruit-banana` | `fruit` | `127.0.0.4:10000` | HTTP `GET /api` | `40` / `50` | `Banana Backend` |
| `fruit-kiwi` | `fruit` | `127.0.0.3:10000` | HTTP `GET /docs` | `42` / `48` | `Kiwi Backend` |
| `fruit-plum-backend` | `fruit` | `127.0.0.2:10000` (`10010`) | TCP `10000` | `44` / `46` | — |
| `fruit-lemon` | `fruit` | `127.0.0.6:10000` | HTTP `GET /api/v1/system/health` | `45` / `45` | `Lemon Backend` |
| `fruit-quince-server` | `fruit` | `127.0.0.5:10000` | HTTP `GET /` | `46` / `44` | — |
| `fruit-cherry` | `fruit` | `127.0.0.7:10000` | HTTP `GET /api/system/health` | `47` / `43` | `Cherry Backend` |
| `fruit-quince-mcp` | `fruit` | `127.0.0.5:10010` | TCP `10010` | `48` / `42` | — |
| `nginx` | `proxy` | `127.0.0.1:80, 443` | HTTP `GET http://127.0.0.1:80` | `55` / `30` | `Start Enginx` |
| `basket-control` | `control` | `127.0.0.1:10020` | TCP `10020` | `60` / `20` | — |

### 7.2 Reverse-Proxy Route Matrix (`KNOWN_ROUTES` in `src/control/server.py` — 20 Routes)

| Route ID | Public `.jam` URL | Upstream Destination | Type |
|---|---|---|---|
| `basket-frontend` | `https://basket.jam` | `client/dist (Static Nginx)` | `frontend` |
| `basket-control-api` | `https://basket.jam/api/` | `http://127.0.0.1:10020/api/` | `api` |
| `basket-api` | `https://api.basket.jam` | `http://127.0.0.1:10010` | `api` |
| `llama` | `https://llm.basket.jam` | `http://127.0.0.1:10030` | `infrastructure` |
| `stt` | `https://stt.basket.jam` | `http://127.0.0.1:10040` | `infrastructure` |
| `tts` | `https://tts.basket.jam` | `http://127.0.0.1:10050` | `infrastructure` |
| `plum-frontend` / `plum-api` / `plum-ws` | `https://plum.jam`, `https://api.plum.jam`, `wss://plum.jam/ws` | `fruits/plum/client/dist`, `127.0.0.2:10000`, `127.0.0.2:10010` | `frontend` / `api` / `websocket` |
| `kiwi-frontend` / `kiwi-api` | `https://kiwi.jam`, `https://api.kiwi.jam` | `fruits/kiwi/client/dist`, `127.0.0.3:10000` | `frontend` / `api` |
| `banana-frontend` / `banana-api` | `https://banana.jam`, `https://api.banana.jam` | `fruits/banana/client/dist`, `127.0.0.4:10000` | `frontend` / `api` |
| `quince-frontend` / `quince-api` / `quince-mcp` | `https://quince.jam`, `https://api.quince.jam`, `https://mcp.quince.jam` | `fruits/quince/client/dist`, `127.0.0.5:10000`, `127.0.0.5:10010` | `frontend` / `api` |
| `lemon-frontend` / `lemon-api` | `https://lemon.jam`, `https://api.lemon.jam` | `fruits/lemon/client/dist`, `127.0.0.6:10000` | `frontend` / `api` |
| `cherry-frontend` / `cherry-api` | `https://cherry.jam`, `https://api.cherry.jam` | `fruits/cherry/client/dist`, `127.0.0.7:10000` | `frontend` / `api` |

---

## 8. BAT Orchestration & CLI Management

All `infrastructure/**/*.bat` scripts delegate to `src/control/manage.py` using `.venv\Scripts\python.exe` (and support `/nopause` or `BASKET_NO_PAUSE=1` for CI/automation).

```powershell
# Single service lifecycle
python -m src.control.manage <start|restart|end|status> <service_id>

# Fruit lifecycle (starts/stops all components for a fruit)
python -m src.control.manage fruit-<start|restart|end|status> <fruit_id>

# Full ecosystem lifecycle
python -m src.control.manage all-<start|restart|end|status>

# Nginx configuration test / graceful reload
python -m src.control.manage nginx-<test|reload>
```

*(Note: `infrastructure/start.bat` is a legacy direct-terminal launcher that opens `cmd /k` windows using `infrastructure/config.bat`, whereas `infrastructure/all/start.bat` uses the modern `ProcessManager`.)*

---

## 9. Testing Suite & Verification

Run the backend test suite with `pytest tests -v`:

| Test File | Coverage |
|---|---|
| `tests/test_error_recovery_and_pipeline.py` (5 tests) | Recoverable error retry & cap (`max_consecutive_errors`), non-RTSI repeat-call guard, `voice_to_voice` transcript persistence & tiered RAG wiring, Quince voice greeting fast-path |
| `tests/test_fruit_backward_compat.py` (3 tests) | Non-Quince fruits bypassing MCP/RTSI, `/chat/text` SSE contract for `cherry`, backward compatibility of `VoiceStartRequest` & `TextInputRequest` |
| `tests/test_quince_mcp_contract.py` (4 tests) | 30s default timeout, hung call `mcp_timeout` recovery, `is_error` non-JSON handling, `session_active` lifecycle |
| `tests/test_rtsi_contract.py` (5 tests) | Immediate `rtsi.speak` TTS emission, `replaces` observation compaction, `max_hops` loop capping, `await_user` resume on `"yes"` and safe abort on `"no"`/timeout |
| `tests/test_ws_async_and_barge_in.py` (6 tests) | Mid-turn WS `cancel` + MCP `terminate`, non-MCP cancel skip, mid-turn text/voice `await_user` routing, WS `chat_id` & RAG flag wiring, barge-in `start` cancellation |

---

## 10. Known Blindspots, Legacy Artifacts & Developer Gotchas

1. **Stale Imports in `src/clients/lm_studio.py`**: Line 9 imports `DEFAULT_LMS_LLM`, `LMS_HOST`, `LMS_PORT`, and `LM_STUDIO_API_KEY` from `src/core/configs.py`, which do not exist in `configs.py`. Importing `lm_studio.py` will raise `ImportError` unless those constants are restored.
2. **Root `GET /` Depends on Quince MCP (`src/main.py:91-94`)**: `hello()` calls `await quince_mcp.tool_call("root")` directly (noted with `# TODO: Remove this and keep "Serving Fruits!"`). If Quince MCP is offline, `GET /` may stall up to 30s or spawn stdio fallback.
3. **Duplicate Fields in `TextInputRequest` (`src/schemas/VoiceSchema.py:98-186`)**: `chat_id`, `retrieve_chat`, `retrieve_notes`, `rag_top_k`, `rag_metadata_filter`, and `rag_use_reranker` are declared twice in `TextInputRequest` (lines 119–147 and 149–185).
4. **MongoDB `chats` Array Key Mismatch (`chats` vs `messages`)**: Legacy `Chat` (`src/services/db/chats/chats.py`) writes to `"chats"`, while `TieredContextManager` (`src/services/context/tiered_context.py`) writes to `"messages"` (and reads `messages` or `chats`). Legacy `chats.get_immediate_previous_response()` (called when `application == "quince"`) still indexes `chat_obj["chats"]`.
5. **Cherry Directory vs Git Submodules**: `.gitmodules` tracks `banana`, `kiwi`, `lemon`, `plum`, and `quince`, while `fruits/cherry` is a local directory not listed in `.gitmodules`.
6. **`fruit-lemon` Disabled in `start_all_services()`**: `src/control/process_manager.py:804` explicitly skips `fruit-lemon` during aggregate startup (`# Lemon application is currently disabled / broken`).
7. **Vite Dev Port vs CORS**: `client/vite.config.ts` runs on port `7011`, whereas `src/main.py` and `src/control/server.py` CORS lists include `http://localhost:5173` / `127.0.0.1:5173` (and `10020`/`10010`), not `7011`—Vite's `/api` proxy (`changeOrigin: true`) masks this in dev for control API calls, but direct browser calls to `:10010` from `:7011` would hit CORS.
8. **Duplicate `src/control/server.py` Docstring Port**: Line 3 of `server.py` mentions `7010` and `basket.com`, while the actual runtime port is `10020` (`run_control.py`) and domain is `basket.jam`.
9. **RRF `rerank_top_k` in `chat_retriever.py`**: `RAGQueryRequest` accepts `rerank_top_k`, and `context.py` passes `rerank_top_k=request.rerank_top_k` to `retrieve()`, though `retrieve()`'s signature in `chat_retriever.py:239-252` uses `cfg.rerank_top_k` (`DEFAULT_CANDIDATES_FOR_RERANKING = 10`) and does not declare a `rerank_top_k` parameter.
