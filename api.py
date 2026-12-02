"""Local HTTP entry point for the enterprise knowledge base."""

import argparse
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import sys
from time import perf_counter
from typing import Annotated, Literal
from urllib.error import URLError


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
local_packages = ROOT / ".local" / "python"
if local_packages.is_dir():
    sys.path.insert(0, str(local_packages))

from fastapi import Depends, FastAPI, HTTPException, Path as PathParameter, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, StringConstraints, field_validator

from access import (MEMBER_LIBRARIES_FROM, MEMBER_LIBRARY_ACCESS, QueryTrace, WebSearchScope,
                    authorized_hybrid_query, authorized_ids, authorized_query, authorized_reference,
                    connect, is_member_web_token, measure, member_web_identity, token_hash, web_admin_id)
import deepseek_chat
from metadata import normalize


from admin import migrate
from admin_api import router as admin_router
from import_api import router as import_router


@asynccontextmanager
async def lifespan(app):
    with connect() as db:
        migrate(db)
    yield


app = FastAPI(title="企业知识库", version="0.1.0", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)
log = logging.getLogger(__name__)
HYBRID_ENABLED = os.environ.get("KB_ENABLE_HYBRID") == "1"
app.include_router(admin_router(HYBRID_ENABLED))
app.include_router(import_router(HYBRID_ENABLED))


class SearchRequest(BaseModel):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
    limit: int = Field(default=5, ge=1, le=20)
    filters: dict[str, str | list[str]] = Field(default_factory=dict)

    @field_validator("filters")
    @classmethod
    def validate_filters(cls, value):
        return normalize(value)


class Evidence(BaseModel):
    chunk_id: str
    title: str
    platform: str
    heading_path: list[str]
    snippet: str
    document_version: str
    reference_path: str
    source_url: str
    locator: dict
    metadata: dict[str, list[str]] = Field(default_factory=dict)


class SearchResponse(BaseModel):
    status: Literal["evidence_found", "insufficient_evidence"]
    answer_guidance: str
    evidence: list[Evidence]


ChatQuestion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]


class ChatRequest(BaseModel):
    question: ChatQuestion
    library: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)] | None = None
    previous_questions: list[ChatQuestion] = Field(default_factory=list, max_length=2)


def unauthorized():
    return HTTPException(status_code=401, detail="Valid credentials required",
                         headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})


def token_from_request(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if credentials is None or not credentials.credentials or len(credentials.credentials) > 256:
        raise unauthorized()
    return credentials.credentials


def evidence_from_hit(hit):
    chunk_id = hit["chunk_id"]
    return Evidence(
        chunk_id=chunk_id, title=hit["title"], platform=hit["platform"],
        heading_path=hit["heading_path"], snippet=hit["text"],
        document_version=str(hit["document_version"]),
        reference_path=f"/v1/knowledge/references/{chunk_id}",
        source_url=hit["reference_url"], locator=hit["locator"], metadata=hit.get("metadata", {}),
    )


def unavailable(error):
    # Log only the exception class. Request URLs or exception bodies can contain data.
    log.warning("Knowledge backend unavailable: %s", type(error).__name__)
    return HTTPException(status_code=503, detail="Knowledge service unavailable",
                         headers={"Cache-Control": "no-store"})


def record_retrieval(connection, trace, channel, status, hits, started):
    if trace.member_id is None:
        return
    try:
        duration = round((perf_counter() - started) * 1000)
        migrate(connection)
        connection.execute("""
            INSERT INTO retrieval_event (member_id, channel, status, searched_library_ids,
                evidence_library_ids, evidence_count, duration_ms, stages_ms)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        """, (trace.member_id, channel, status, trace.searched_libraries, trace.evidence_libraries(hits),
              len(hits), duration, Jsonb(trace.stages_ms)))
    except (psycopg.Error, OSError) as error:
        log.warning("Unable to record retrieval: %s", type(error).__name__)


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.post("/v1/knowledge/search", response_model=SearchResponse)
def query(payload: SearchRequest, request: Request, response: Response,
          token: Annotated[str, Depends(token_from_request)]):
    response.headers["Cache-Control"] = "no-store"
    started = perf_counter()
    trace = QueryTrace()
    channel = "mcp" if request.headers.get("X-KB-Channel") == "mcp" else "api"
    try:
        with connect() as connection:
            retrieve = authorized_hybrid_query if HYBRID_ENABLED else authorized_query
            status, hits = "unavailable", []
            try:
                hits = retrieve(connection, token, payload.query, payload.limit, filters=payload.filters, trace=trace)
                evidence = [evidence_from_hit(hit) for hit in hits]
                status = "evidence_found" if evidence else "insufficient_evidence"
            finally:
                record_retrieval(connection, trace, channel, status, hits, started)
        guidance = ("逐项核对证据是否支持所问条件。说明有依据的部分和证据缺口，并引用原文。" if evidence
                    else "没有检索到符合条件的授权证据。请说明资料不足和仍需确认的信息。")
        return SearchResponse(status=status, evidence=evidence, answer_guidance=guidance)
    except PermissionError:
        raise unauthorized() from None
    except (psycopg.Error, OSError, URLError, ValueError, KeyError) as error:
        raise unavailable(error) from None


def chat_identity(db, token, library=None):
    if is_member_web_token(token):
        member = member_web_identity(db, token)
        if member:
            return WebSearchScope(token, False, library), member[0]
    else:
        admin = web_admin_id(db, token_hash(token))
        if admin:
            return WebSearchScope(token, True, library), admin
    raise unauthorized()


def chat_libraries(db, scope, identifier):
    if scope.admin:
        rows = db.execute("""
            SELECT k.id, k.name, false FROM admin_upload_grant g
            JOIN knowledge_base k ON k.id=g.library
            WHERE g.admin_id=%s AND k.owner_member_id IS NULL ORDER BY k.name, k.id
        """, (identifier,)).fetchall()
    else:
        rows = db.execute("""
            SELECT kb.id, kb.name, kb.owner_member_id IS NOT NULL
        """ + MEMBER_LIBRARIES_FROM + " WHERE m.id=%s AND m.enabled AND (" + MEMBER_LIBRARY_ACCESS
                            + ") ORDER BY kb.owner_member_id IS NOT NULL, kb.name, kb.id", (identifier,)).fetchall()
    return [{"id": key, "name": name, "personal": personal} for key, name, personal in rows]


@app.get("/v1/knowledge/chat")
def chat_options(response: Response, token: Annotated[str, Depends(token_from_request)]):
    response.headers["Cache-Control"] = "no-store"
    with connect() as db:
        scope, identifier = chat_identity(db, token)
        return {"libraries": chat_libraries(db, scope, identifier), "model_ready": deepseek_chat.configuration() is not None}


@app.post("/v1/knowledge/chat")
def chat(payload: ChatRequest, response: Response, token: Annotated[str, Depends(token_from_request)]):
    response.headers["Cache-Control"] = "no-store"
    trace, started = QueryTrace(), perf_counter()
    status, hits = "unavailable", []
    try:
        with connect() as db:
            scope, identifier = chat_identity(db, token, payload.library)
            if payload.library and not any(item["id"] == payload.library for item in chat_libraries(db, scope, identifier)):
                raise HTTPException(404, "找不到可访问的知识库。")
            config = deepseek_chat.configuration()
            question = payload.question
            # Short follow-ups benefit from the subject in the last question.
            if len(question) <= 48 and payload.previous_questions:
                question = (question + "\n" + payload.previous_questions[-1])[:1024]
            retrieve = authorized_hybrid_query if HYBRID_ENABLED else authorized_query
            hits = retrieve(db, scope, question, 5, trace=trace)
        if not hits:
            status = "insufficient_evidence"
            return {"status": status, "answer": "当前资料不足以回答这个问题。", "sources": []}
        evidence = [evidence_from_hit(hit) for hit in hits]
        warning, answer, citations = "", "", []
        if config:
            try:
                with measure(trace, "generation"):
                    answer, citations = deepseek_chat.generate(config, payload.question, payload.previous_questions, evidence)
            except deepseek_chat.ChatModelError as error:
                warning = str(error)
        else:
            warning = "DeepSeek 尚未配置，以下是查到的相关资料。"
        with connect() as db:
            ids = {item.chunk_id for item in evidence}
            if authorized_ids(db, scope, ids) != ids:
                hits = []
                raise HTTPException(409, "资料的版本或访问权限已变化，请重新提问。")
        status = "evidence_found"
        answer_status = "answer" if answer else "sources_only"
        if not answer:
            answer = warning or "找到了一些相关资料，现有证据不足以给出可靠答案。"
            citations = range(1, len(evidence) + 1)
        return {
            "status": answer_status,
            "answer": answer,
            "sources": [{"number": number, "chunk_id": evidence[number - 1].chunk_id,
                         "title": evidence[number - 1].title, "heading_path": evidence[number - 1].heading_path}
                        for number in citations],
        }
    except PermissionError:
        raise unauthorized() from None
    except (psycopg.Error, OSError, URLError, ValueError, KeyError) as error:
        raise unavailable(error) from None
    finally:
        if trace.member_id:
            try:
                with connect() as db:
                    record_retrieval(db, trace, "chat", status, hits, started)
            except (psycopg.Error, OSError) as error:
                log.warning("Unable to connect for chat retrieval audit: %s", type(error).__name__)


@app.get("/v1/knowledge/chat/references/{chunk_id}", response_model=Evidence)
def chat_reference(chunk_id: Annotated[str, PathParameter(pattern=r"^[a-f0-9]{64}$")],
                   response: Response, token: Annotated[str, Depends(token_from_request)]):
    response.headers["Cache-Control"] = "no-store"
    try:
        with connect() as db:
            scope, _ = chat_identity(db, token)
            hit = authorized_reference(db, scope, chunk_id)
    except PermissionError:
        raise unauthorized() from None
    except (psycopg.Error, OSError, URLError, ValueError, KeyError) as error:
        raise unavailable(error) from None
    if hit is None:
        raise HTTPException(404, "找不到可访问的引用。", headers={"Cache-Control": "no-store"})
    return evidence_from_hit(hit).model_copy(update={"reference_path": f"/v1/knowledge/chat/references/{chunk_id}"})


@app.get("/v1/knowledge/references/{chunk_id}", response_model=Evidence)
def reference(
    chunk_id: Annotated[str, PathParameter(pattern=r"^[a-f0-9]{64}$")],
    response: Response,
    token: Annotated[str, Depends(token_from_request)],
):
    response.headers["Cache-Control"] = "no-store"
    try:
        with connect() as connection:
            hit = authorized_reference(connection, token, chunk_id)
    except PermissionError:
        raise unauthorized() from None
    except (psycopg.Error, OSError, URLError, ValueError, KeyError) as error:
        raise unavailable(error) from None
    if hit is None:
        # Use an indistinguishable response for missing and inaccessible evidence.
        raise HTTPException(status_code=404, detail="Evidence not found",
                            headers={"Cache-Control": "no-store"})
    return evidence_from_hit(hit)


if __name__ == "__main__":
    import uvicorn

    if HYBRID_ENABLED and not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        sys.exit("Set DASHSCOPE_API_KEY before enabling hybrid retrieval.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18080)
    uvicorn.run(app, host="127.0.0.1", port=parser.parse_args().port, access_log=False, proxy_headers=False)

