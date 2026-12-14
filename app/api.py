"""
REST API for the order agent.

POST /orders                        upload an .eml, .pdf or .txt document
POST /orders/text                   submit text
GET  /orders/{thread_id}            proposal, status, trace, cost
GET  /review-queue                  runs waiting for a person
POST /orders/{thread_id}/decision   approve (optionally fixing SKUs) or reject
"""
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, Field

from agent.service import OrderAgent, ReviewError
from erp import seed
from erp.db import database_path, open_db
from intake.documents import load
from intake.llm import get_llm
from intake.models import IncomingDocument

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("api")

MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def runs_path() -> Path:
    return Path(os.getenv("AGENT_DATABASE", "./data/agent.db")).resolve()


@asynccontextmanager
async def lifespan(app: FastAPI):
    erp_path = database_path()
    if not erp_path.exists():
        with open_db(erp_path) as connection:
            seed.build(connection)
        logger.info("seeded demo ERP at %s", erp_path)
    runs = runs_path()
    runs.parent.mkdir(parents=True, exist_ok=True)
    if getattr(app.state, "agent", None) is None:   # tests inject their own agent
        async with AsyncSqliteSaver.from_conn_string(str(runs.with_suffix(".checkpoints.db"))) as checkpointer:
            app.state.agent = OrderAgent(get_llm(), erp_path, runs, checkpointer)
            yield
    else:
        yield


app = FastAPI(title="Order-to-ERP Agent", version="1.0", lifespan=lifespan)


class TextDocument(BaseModel):
    text: str = Field(min_length=1, max_length=200_000)
    sender: str | None = None
    subject: str | None = None


class Decision(BaseModel):
    approve: bool
    overrides: dict[str, str] = Field(default_factory=dict, description="line_no -> SKU")
    comment: str | None = None


async def _run(document: IncomingDocument) -> dict:
    try:
        return await app.state.agent.submit(document)
    except Exception:
        logger.exception("run_failed source=%s", document.source_name)
        raise HTTPException(status_code=502, detail="Processing failed. See server logs.")


@app.post("/orders")
async def upload_order(file: UploadFile = File(...), sender: str | None = Form(None)):
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File larger than 5 MB")
    try:
        document = load(file.filename or "upload.txt", data, sender)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read the document")
    if not document.text.strip():
        raise HTTPException(status_code=400, detail="The document contains no text (scanned PDFs are not supported)")
    return await _run(document)


@app.post("/orders/text")
async def submit_text(body: TextDocument):
    return await _run(IncomingDocument(sender=body.sender, subject=body.subject, text=body.text, source_name="api"))


@app.get("/orders/{thread_id}")
async def get_order(thread_id: str):
    try:
        return await app.state.agent.get(thread_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Unknown run")


@app.get("/review-queue")
def review_queue():
    return app.state.agent.review_queue()


@app.post("/orders/{thread_id}/decision")
async def decide(thread_id: str, body: Decision, x_reviewer: str = Header(..., description="Reviewer name (from SSO in production)")):
    try:
        return await app.state.agent.decide(thread_id, body.approve, x_reviewer, body.overrides, body.comment)
    except LookupError:
        raise HTTPException(status_code=404, detail="Unknown run")
    except ReviewError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/health")
def health():
    return {"status": "ok", "provider": os.getenv("LLM_PROVIDER", "groq")}
