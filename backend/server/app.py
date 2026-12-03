import json
import os
from typing import Dict, List, Any
import time
import logging
import sys
import warnings
from uuid import uuid4, UUID
from pathlib import Path

# Suppress Pydantic V2 migration warnings
warnings.filterwarnings("ignore", message="Valid config keys have changed in V2")
warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, File, UploadFile, BackgroundTasks, HTTPException
from contextlib import asynccontextmanager
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from pydantic import BaseModel, ConfigDict

# Add the parent directory to sys.path to make sure we can import from server
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(__file__))))

from server.websocket_manager import WebSocketManager
from server.server_utils import (
    get_config_dict, sanitize_filename,
    update_environment_variables, handle_file_upload, handle_file_deletion,
    execute_multi_agents, handle_websocket_communication
)
from server.agent_discovery import build_agent_discovery_document

from server.websocket_manager import run_agent
from utils import write_md_to_word, write_md_to_pdf
from gpt_researcher.utils.enum import Tone
from chat.chat import ChatAgentWithMemory

from server.report_store import ReportStore, ReportVersionConflict
from backend.server.report_sessions import complete_report_chat, trace_event

# MongoDB services removed - no database persistence needed

# Setup logging
logger = logging.getLogger(__name__)

# Don't override parent logger settings
logger.propagate = True

# Silence uvicorn reload logs
logging.getLogger("uvicorn.supervisors.ChangeReload").setLevel(logging.WARNING)

SERVE_FRONTEND = os.getenv("SERVE_FRONTEND", "true").lower() in ("true", "1", "yes", "on")
frontend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend"))

# Models


class ResearchRequest(BaseModel):
    task: str
    report_type: str
    report_source: str
    tone: str
    headers: dict | None = None
    repo_name: str
    branch_name: str
    generate_in_background: bool = True
    knowledge_base_ids: list[str] = []


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # Allow extra fields in the request
    
    report: str
    messages: List[Dict[str, Any]]


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    os.makedirs("outputs", exist_ok=True)
    app.mount("/outputs", StaticFiles(directory="outputs"), name="outputs")
    
    logger.info("GPT Researcher API ready - file-backed report history")
    yield
    # Shutdown
    from gpt_researcher.knowledge_base.service import close_service
    await __import__('asyncio').to_thread(close_service)
    logger.info("Research API shutting down")

# App initialization
app = FastAPI(lifespan=lifespan)
from backend.server.knowledge_base import router as knowledge_router
app.include_router(knowledge_router)


@app.middleware("http")
async def trace_session_requests(request: Request, call_next):
    try:
        trace_id = str(UUID(request.headers.get("X-Trace-Id", "")))
    except ValueError:
        trace_id = str(uuid4())
    request.state.trace_id = trace_id
    started = time.monotonic()
    response = await call_next(request)
    response.headers["X-Trace-Id"] = trace_id
    if request.url.path.startswith("/api/reports"):
        trace_event("http.complete", None, trace_id, method=request.method,
                    path=request.url.path, status=response.status_code,
                    duration_ms=round((time.monotonic() - started) * 1000, 2))
    return response

# Configure allowed origins for CORS
allowed_origins_env = os.getenv("CORS_ALLOW_ORIGINS")
ALLOWED_ORIGINS = (
    [o.strip() for o in allowed_origins_env.split(",") if o.strip()]
    if allowed_origins_env
    else [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://app.gptr.dev",
    ]
)

# Standard JSON response - no custom MongoDB encoding needed

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Trace-Id"],
)

# Use default JSON response class

# API-only deployments do not require the frontend directory to exist.
if SERVE_FRONTEND and os.path.isdir(frontend_dir):
    app.mount("/site", StaticFiles(directory=frontend_dir), name="site")
    for asset_dir in ("static", "vendor"):
        asset_path = os.path.join(frontend_dir, asset_dir)
        if os.path.isdir(asset_path):
            app.mount(f"/{asset_dir}", StaticFiles(directory=asset_path), name=asset_dir)


@app.get("/scripts.js", include_in_schema=False)
@app.get("/styles.css", include_in_schema=False)
@app.get("/config.js", include_in_schema=False)
@app.get("/kb.js", include_in_schema=False)
@app.get("/edits.js", include_in_schema=False)
async def serve_frontend_asset(request: Request):
    if not SERVE_FRONTEND:
        raise HTTPException(status_code=404, detail="Frontend is hosted separately")
    return FileResponse(os.path.join(frontend_dir, request.url.path.rsplit("/", 1)[-1]))

# WebSocket manager
manager = WebSocketManager()

report_store = ReportStore(Path(os.getenv('REPORT_STORE_PATH', os.path.join('data', 'reports.json'))))
from backend.server.document_edits import EditService, router_for
from gpt_researcher.knowledge_base.service import get_service
edit_service = EditService(report_store, report_store._path.with_suffix('.edits.sqlite3'), get_service)
report_store.editing_service = edit_service
app.include_router(router_for(edit_service))

# Constants
DOC_PATH = os.getenv("DOC_PATH", "./my-docs")

# Startup event


# Lifespan events now handled in the lifespan context manager above


# Routes
@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    """Serve the main frontend HTML page."""
    if not SERVE_FRONTEND:
        return JSONResponse({"service": "gpt-researcher-api", "frontend": "separate", "docs": "/docs"})
    frontend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend"))
    index_path = os.path.join(frontend_dir, "index.html")
    
    if not os.path.exists(index_path):
        raise HTTPException(status_code=404, detail="Frontend index.html not found")
    
    with open(index_path, "r", encoding="utf-8") as f:
        content = f.read()
    
    return HTMLResponse(content=content)


@app.get("/.well-known/agent-discovery.json")
async def agent_discovery(request: Request):
    """Advertise GPT Researcher services via the Agent Discovery Protocol."""
    origin = str(request.base_url).rstrip("/")
    domain = request.url.hostname or request.headers.get("host", "")
    contact = os.getenv("AGENT_DISCOVERY_CONTACT")

    document = build_agent_discovery_document(origin=origin, domain=domain, contact=contact)
    response = JSONResponse(content=document)
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response

@app.get("/report/{research_id}")
async def read_report(request: Request, research_id: str):
    docx_path = os.path.join('outputs', f"{research_id}.docx")
    if not os.path.exists(docx_path):
        return {"message": "Report not found."}
    return FileResponse(docx_path)


# Simplified API routes - no database persistence
@app.get("/api/reports")
async def get_all_reports(report_ids: str = None):
    report_ids_list = report_ids.split(",") if report_ids else None
    reports = await report_store.list_reports(report_ids_list)
    return {"reports": reports}


@app.get("/api/reports/{research_id}")
async def get_report_by_id(research_id: str, request: Request):
    report = await report_store.get_report(research_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    trace_event("history.load", research_id, request.state.trace_id,
                report_chars=len(report.get("answer") or ""), chat_count=len(report.get("chatMessages") or []))
    return {"report": report}


@app.post("/api/reports")
async def create_or_update_report(request: Request):
    try:
        data = await request.json()
        research_id = data.get("id") or uuid4().hex
        if not isinstance(research_id, str) or len(research_id) > 200:
            raise HTTPException(status_code=400, detail="Invalid report ID")

        now_ms = int(time.time() * 1000)
        existing = await report_store.get_report(research_id)
        if existing and existing.get('editRevision', 0) != data.get('editRevision', 0):
            raise HTTPException(409, '报告已修改，请重新打开最新报告后重试')
        incoming_timestamp = data.get("timestamp")
        timestamp = incoming_timestamp if isinstance(incoming_timestamp, int) else now_ms
        if existing and isinstance(existing.get("timestamp"), int):
            timestamp = max(timestamp, existing["timestamp"])

        report = {**(existing or {}), "id": research_id, "timestamp": timestamp}
        for field, default in {
            "question": "", "answer": "", "orderedData": [], "chatMessages": [],
            "links": {}, "progressEvents": [], "settings": {},
        }.items():
            # A late browser snapshot must not erase already committed chat.
            if field == "chatMessages" and existing and existing.get("chatMessages"):
                report[field] = existing["chatMessages"]
                continue
            if field in data:
                report[field] = data[field] if data[field] is not None else default
            elif field not in report:
                report[field] = default

        await report_store.upsert_report(research_id, report)
        trace_event("report.persist", research_id, request.state.trace_id,
                    report_chars=len(report.get("answer") or ""),
                    chat_count=len(report.get("chatMessages") or []),
                    progress_count=len(report.get("progressEvents") or []))
        return {"success": True, "id": research_id}
    except HTTPException:
        raise
    except ReportVersionConflict as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        logger.error(f"Error processing report creation: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/reports/{research_id}")
async def update_report(research_id: str, request: Request):
    existing = await report_store.get_report(research_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Report not found")

    data = await request.json()
    if existing.get('editRevision', 0) != data.get('editRevision', 0):
        raise HTTPException(409, '报告已修改，请重新打开最新报告后重试')
    now_ms = int(time.time() * 1000)

    updated = {
        **existing,
        **{k: v for k, v in data.items() if v is not None and k not in ('editRevision', 'editCommits')},
        "id": research_id,
        "timestamp": now_ms,
    }

    try:
        await report_store.upsert_report(research_id, updated)
    except ReportVersionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"success": True, "id": research_id}


@app.get('/api/reports/{research_id}/markdown')
async def current_report_markdown(research_id: str):
    from fastapi.responses import Response
    report = await report_store.get_report(research_id)
    if report is None:
        raise HTTPException(404, '报告不存在')
    return Response(report.get('answer') or '', media_type='text/markdown',
                    headers={'Content-Disposition': 'attachment; filename="report.md"'})


@app.delete("/api/reports/{research_id}")
async def delete_report(research_id: str):
    existed = await report_store.delete_report(research_id)
    if not existed:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"success": True}


@app.get("/api/reports/{research_id}/chat")
async def get_report_chat(research_id: str):
    report = await report_store.get_report(research_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"chatMessages": report.get("chatMessages") or []}


@app.post("/api/reports/{research_id}/chat")
async def research_report_chat(research_id: str, request: Request):
    """Chat against a stored report: LLM reply + persist user/assistant messages."""
    report = await report_store.get_report(research_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")

    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}

    # Accept either a bare chat message object or {messages, report, message}
    incoming_messages = data.get("messages")
    if not isinstance(incoming_messages, list):
        if any(key in data for key in ("role", "content")):
            incoming_messages = [data]
        elif isinstance(data.get("message"), dict):
            incoming_messages = [data["message"]]
        else:
            incoming_messages = []

    try:
        response_message, saved_history = await complete_report_chat(
            report_store, research_id, incoming_messages, ChatAgentWithMemory,
            trace_id=getattr(getattr(request, "state", None), "trace_id", None), report_override=data.get("report"),
        )
    except Exception as e:
        logger.error(f"Error in research report chat: {str(e)}", exc_info=True)
        return {"error": "追问处理失败，请检查当前报告、知识库索引及模型服务后重试。"}
    return {"success": True, "id": research_id, "response": response_message, "chatMessages": saved_history}




async def write_report(research_request: ResearchRequest, research_id: str = None):
    report_information = await run_agent(
        task=research_request.task,
        report_type=research_request.report_type,
        report_source=research_request.report_source,
        source_urls=[],
        document_urls=[],
        tone=Tone[research_request.tone],
        websocket=None,
        stream_output=None,
        headers=research_request.headers,
        query_domains=[],
        config_path="",
        return_researcher=True,
        knowledge_base_ids=research_request.knowledge_base_ids,
    )

    docx_path = await write_md_to_word(report_information[0], research_id)
    pdf_path = await write_md_to_pdf(report_information[0], research_id)
    if research_request.report_type != "multi_agents":
        report, researcher = report_information
        response = {
            "research_id": research_id,
            "research_information": {
                "source_urls": researcher.get_source_urls(),
                "research_costs": researcher.get_costs(),
                "visited_urls": list(researcher.visited_urls),
                "research_images": researcher.get_research_images(),
                # "research_sources": researcher.get_research_sources(),  # Raw content of sources may be very large
            },
            "report": report,
            "docx_path": docx_path,
            "pdf_path": pdf_path
        }
    else:
        response = { "research_id": research_id, "report": "", "docx_path": docx_path, "pdf_path": pdf_path }

    return response

@app.post("/report/")
async def generate_report(research_request: ResearchRequest, background_tasks: BackgroundTasks):
    research_id = sanitize_filename(f"task_{int(time.time())}_{research_request.task}")

    if research_request.generate_in_background:
        background_tasks.add_task(write_report, research_request=research_request, research_id=research_id)
        return {"message": "Your report is being generated in the background. Please check back later.",
                "research_id": research_id}
    else:
        response = await write_report(research_request, research_id)
        return response


@app.get("/files/")
async def list_files():
    if not os.path.exists(DOC_PATH):
        os.makedirs(DOC_PATH, exist_ok=True)
    files = os.listdir(DOC_PATH)
    print(f"Files in {DOC_PATH}: {files}")
    return {"files": files}


@app.post("/api/multi_agents")
async def run_multi_agents():
    return await execute_multi_agents(manager)


@app.post("/upload/")
async def upload_file(file: UploadFile = File(...)):
    return await handle_file_upload(file, DOC_PATH)


@app.delete("/files/{filename}")
async def delete_file(filename: str):
    return await handle_file_deletion(filename, DOC_PATH)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        await handle_websocket_communication(websocket, manager, report_store=report_store)
    except WebSocketDisconnect as e:
        logger.info(f"WebSocket disconnected with code {e.code} and reason: '{e.reason}'")
    except Exception as e:
        logger.error(f"Unexpected WebSocket error: {str(e)}")
    finally:
        # Release the connection's queue and sender task however the loop ended.
        await manager.disconnect(websocket)

@app.post("/api/chat")
async def chat(chat_request: ChatRequest):
    """Process a chat request with a report and message history.

    Args:
        chat_request: ChatRequest object containing report text and message history

    Returns:
        JSON response with the assistant's message and any tool usage metadata
    """
    try:
        logger.info(f"Received chat request with {len(chat_request.messages)} messages")

        # Create chat agent with the report
        chat_agent = ChatAgentWithMemory(
            report=chat_request.report,
            config_path="default",
            headers=None
        )

        # Process the chat and get response with metadata
        response_content, tool_calls_metadata = await chat_agent.chat(chat_request.messages, None)
        logger.info(f"response_content: {response_content}")
        logger.info(f"Got chat response of length: {len(response_content) if response_content else 0}")
        
        if tool_calls_metadata:
            logger.info(f"Tool calls used: {json.dumps(tool_calls_metadata)}")

        # Format response as a ChatMessage object with role, content, timestamp and metadata
        response_message = {
            "role": "assistant",
            "content": response_content,
            "timestamp": int(time.time() * 1000),  # Current time in milliseconds
            "metadata": {
                "tool_calls": tool_calls_metadata
            } if tool_calls_metadata else None
        }

        logger.info(f"Returning formatted response: {json.dumps(response_message)[:100]}...")
        return {"response": response_message}
    except Exception as e:
        logger.error(f"Error processing chat request: {str(e)}", exc_info=True)
        return {"error": str(e)}

