"""Manage the local access fixture and query OpenSearch through PostgreSQL permissions."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / ".local"
# The local Windows Python can be isolated and ignore PYTHONPATH.
sys.path.insert(0, str(ROOT))
local_packages = PRIVATE / "python"
if local_packages.is_dir():
    sys.path.insert(0, str(local_packages))

import psycopg

import dashscope_models
from search import DEFAULT_CHUNKS, lookup, passage, search, vector_search

ACCOUNTS = PRIVATE / "test-accounts.json"
ACCOUNTS_TO_LIBRARIES = {"operations-test": "notion", "support-test": "feishu"}
PUBLISHED_AND_VALID = """
      AND d.published
      AND (d.valid_from IS NULL OR d.valid_from <= statement_timestamp())
      AND (d.valid_until IS NULL OR d.valid_until > statement_timestamp())
"""
MEMBER_LIBRARY_ACCESS = """
    kb.owner_member_id = m.id OR
    (kb.owner_member_id IS NULL AND g.kb_id IS NOT NULL AND g.revoked_at IS NULL
     AND (g.expires_at IS NULL OR g.expires_at > statement_timestamp()))
"""
MEMBER_LIBRARIES_FROM = """
    FROM member_account m
    JOIN knowledge_base kb ON true
    LEFT JOIN knowledge_grant g ON g.member_id = m.id AND g.kb_id = kb.id
"""
MEMBER_VISIBLE_FROM = MEMBER_LIBRARIES_FROM + """
    JOIN source_document d ON d.kb_id = kb.id
    JOIN source_chunk c ON c.platform = d.platform
         AND c.document_id = d.document_id AND c.version = d.current_version
    WHERE m.token_hash = %s AND m.enabled AND (""" + MEMBER_LIBRARY_ACCESS + ")" + PUBLISHED_AND_VALID
ADMIN_VISIBLE_JOINS = """
    JOIN admin_account a ON a.id = t.admin_id
    JOIN admin_upload_grant g ON g.admin_id = a.id
    JOIN knowledge_base kb ON kb.id = g.library AND kb.owner_member_id IS NULL
    JOIN source_document d ON d.kb_id = kb.id
    JOIN source_chunk c ON c.platform = d.platform
         AND c.document_id = d.document_id AND c.version = d.current_version
    WHERE t.token_hash = %s AND a.enabled
"""
ADMIN_VISIBLE_FROM = " FROM admin_import_token t " + ADMIN_VISIBLE_JOINS + PUBLISHED_AND_VALID
ADMIN_WEB_VISIBLE_FROM = (
    " FROM admin_session t " + ADMIN_VISIBLE_JOINS + " AND t.expires_at > now() " + PUBLISHED_AND_VALID
)
ADMIN_MCP_PREFIX = "imp_"


@dataclass(frozen=True)
class WebSearchScope:
    token: str
    admin: bool
    library: str | None = None


@dataclass
class QueryTrace:
    member_id: str | None = None
    chunk_libraries: dict[str, str] = field(default_factory=dict)
    searched_libraries: list[str] = field(default_factory=list)
    stages_ms: dict[str, int] = field(default_factory=dict)

    def mark_search(self):
        self.searched_libraries = sorted(set(self.chunk_libraries.values()))

    def evidence_libraries(self, hits):
        return sorted({self.chunk_libraries[hit["chunk_id"]] for hit in hits
                       if hit["chunk_id"] in self.chunk_libraries})


@contextmanager
def measure(trace, stage):
    if trace is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        trace.stages_ms[stage] = trace.stages_ms.get(stage, 0) + round((perf_counter() - started) * 1000)


def connect():
    password = (PRIVATE / "postgres-password.txt").read_text(encoding="utf-8").strip()
    return psycopg.connect(host="127.0.0.1", port=int(os.environ.get("KB_DB_PORT", "15432")),
                           dbname=os.environ.get("KB_DB_NAME", "postgres"), user="kb_local",
                           password=password, connect_timeout=4, autocommit=True)


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_member_web_token(token):
    # Existing MCP tokens are 43 characters and keep their own credential path.
    return len(token) == 47 and token.startswith("web_")


def member_web_identity(db, token):
    if not is_member_web_token(token):
        return None
    return db.execute("""
        SELECT m.id, COALESCE(m.display_name, m.id), m.token_hash
        FROM member_web_session s JOIN member_account m ON m.id=s.member_id
        JOIN member_web_credential w ON w.member_id=m.id
        WHERE s.token_hash=%s AND s.expires_at > now() AND m.enabled AND w.password_hash IS NOT NULL
    """, (token_hash(token),)).fetchone()


def reader_digest(db, token):
    if is_member_web_token(token):
        member = member_web_identity(db, token)
        if member is None:
            raise PermissionError("Invalid or expired member session")
        return member[2]
    return token_hash(token)


def is_admin_mcp_token(token):
    # Keep already-issued administrator import tokens valid for the unified connector.
    return len(token) == 47 and token.startswith(ADMIN_MCP_PREFIX)


def reader_visibility(token, columns="c.chunk_id", *, web_admin=False):
    if web_admin:
        scope = ADMIN_WEB_VISIBLE_FROM
    else:
        scope = ADMIN_VISIBLE_FROM if is_admin_mcp_token(token) else MEMBER_VISIBLE_FROM
    return "SELECT " + columns + "\n" + scope


def web_admin_id(db, digest):
    row = db.execute("""
        SELECT a.id FROM admin_session s JOIN admin_account a ON a.id=s.admin_id
        WHERE s.token_hash=%s AND s.expires_at > now() AND a.enabled
    """, (digest,)).fetchone()
    return row[0] if row else None


def reader_id(db, token, digest):
    if is_admin_mcp_token(token):
        row = db.execute("""
            SELECT a.id FROM admin_import_token t JOIN admin_account a ON a.id=t.admin_id
            WHERE t.token_hash=%s AND a.enabled
        """, (digest,)).fetchone()
    else:
        row = db.execute("SELECT id FROM member_account WHERE token_hash=%s AND enabled", (digest,)).fetchone()
    return row[0] if row else None


def fixture_tokens():
    return json.loads(ACCOUNTS.read_text(encoding="utf-8"))


def seed(connection):
    chunks = [json.loads(line) for line in DEFAULT_CHUNKS.read_text(encoding="utf-8").splitlines() if line]
    documents = {}
    for chunk in chunks:
        key = (chunk["platform"], chunk["document_id"])
        if key[0] not in ACCOUNTS_TO_LIBRARIES.values():
            raise ValueError("Unrecognized fixture knowledge base")
        version = str(chunk["document_version"])
        if documents.setdefault(key, version) != version:
            raise ValueError("The fixture contains more than one version of a document")
    if not chunks:
        raise ValueError("No chunks in local snapshot")
    if not ACCOUNTS.exists():
        tokens = {name: secrets.token_urlsafe(32) for name in ACCOUNTS_TO_LIBRARIES}
        with ACCOUNTS.open("x", encoding="utf-8") as stream:
            json.dump(tokens, stream)
    tokens = fixture_tokens()

    with connection.transaction(), connection.cursor() as cursor:
        cursor.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
        cursor.executemany("INSERT INTO knowledge_base (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                           [("notion", "Notion 运营样本"), ("feishu", "飞书客服样本")])
        for account, library in ACCOUNTS_TO_LIBRARIES.items():
            cursor.execute("""
                INSERT INTO member_account (id, token_hash) VALUES (%s, %s)
                ON CONFLICT (id) DO UPDATE SET token_hash = EXCLUDED.token_hash
                """, (account, token_hash(tokens[account])))
            cursor.execute("""
                INSERT INTO knowledge_grant (member_id, kb_id) VALUES (%s, %s) ON CONFLICT DO NOTHING
                """, (account, library))
        for (platform, document_id), version in documents.items():
            cursor.execute("""
                INSERT INTO source_document (platform, document_id, kb_id, current_version)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (platform, document_id) DO UPDATE SET current_version = EXCLUDED.current_version
                """, (platform, document_id, platform, version))
        cursor.executemany("""
            INSERT INTO source_chunk (chunk_id, platform, document_id, version)
            VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, [(chunk["chunk_id"], chunk["platform"], chunk["document_id"],
                   str(chunk["document_version"])) for chunk in chunks])
    print(f"Registered {len(chunks)} chunks, {len(documents)} documents and 2 local test accounts.")


def authorized_ids(connection, token, subset=None, *, trace=None):
    with measure(trace, "authorization"):
        scope = token if isinstance(token, WebSearchScope) else None
        if scope is not None:
            token = scope.token
        web_admin = bool(scope and scope.admin)
        digest = reader_digest(connection, token)
        fragment = ""
        parameters = [digest]
        if scope and scope.library is not None:
            fragment = " AND d.kb_id = %s"
            parameters.append(scope.library)
        if subset is not None:
            rows = connection.execute(reader_visibility(token, web_admin=web_admin) + fragment
                                      + " AND c.chunk_id = ANY(%s)", (*parameters, list(subset))).fetchall()
            return {row[0] for row in rows}
        member = web_admin_id(connection, digest) if web_admin else reader_id(connection, token, digest)
        if member is None:
            raise PermissionError("Invalid or disabled knowledge account")
        if trace is None:
            return {row[0] for row in connection.execute(reader_visibility(token, web_admin=web_admin) + fragment,
                                                         parameters).fetchall()}
        trace.member_id = member
        trace.chunk_libraries = dict(connection.execute(
            reader_visibility(token, "c.chunk_id, d.kb_id", web_admin=web_admin) + fragment, parameters
        ).fetchall())
        return set(trace.chunk_libraries)


def authorized_query(connection, token, question, limit=5, *, filters=None, trace=None):
    allowed = authorized_ids(connection, token, trace=trace)
    if trace is not None:
        trace.mark_search()
    with measure(trace, "recall"):
        hits = search(question, limit, allowed, filters)
    if not hits:
        return []
    still_allowed = authorized_ids(connection, token, [hit["chunk_id"] for hit in hits], trace=trace)
    return [hit for hit in hits if hit["chunk_id"] in still_allowed]


def vector_candidates(question, allowed, filters=None):
    vector = dashscope_models.embed([question], "query")[0]
    return vector_search(vector, 50, allowed, filters)


def reciprocal_rank_fusion(lexical, semantic):
    scores, candidates = {}, {}
    for ranking in (lexical, semantic):
        for rank, row in enumerate(ranking, 1):
            chunk_id = row["chunk_id"]
            candidates.setdefault(chunk_id, row)
            scores[chunk_id] = scores.get(chunk_id, 0) + 1 / (60 + rank)
    ordered = sorted(candidates, key=lambda chunk_id: (-scores[chunk_id], chunk_id))
    return [{**candidates[chunk_id], "rrf_score": scores[chunk_id]} for chunk_id in ordered]


def authorized_fusion_candidates(connection, token, question, *, allow_fallback=True, filters=None, trace=None):
    allowed = authorized_ids(connection, token, trace=trace)
    if not allowed:
        return []
    if trace is not None:
        trace.mark_search()
    with measure(trace, "recall"):
        lexical = search(question, 50, allowed, filters)
        try:
            semantic = vector_candidates(question, allowed, filters)
        except (dashscope_models.ModelError, OSError):
            if not allow_fallback:
                raise
            print("Vector retrieval unavailable; using authorized keyword results.", file=sys.stderr)
            semantic = []

    fused = reciprocal_rank_fusion(lexical, semantic)
    if not fused:
        return []
    permitted = authorized_ids(connection, token, [hit["chunk_id"] for hit in fused], trace=trace)
    return [hit for hit in fused if hit["chunk_id"] in permitted][:30]


def rerank_candidates(question, hits, limit):
    ranked = dashscope_models.rerank(question, [passage(hit) for hit in hits], limit)
    return [{**hits[index], "rerank_score": score} for index, score in ranked]


def authorized_rerank(connection, token, question, hits, limit, *, allow_fallback=True, trace=None):
    if not hits:
        return []
    try:
        with measure(trace, "rerank"):
            hits = rerank_candidates(question, hits, limit)
    except dashscope_models.ModelError:
        if not allow_fallback:
            raise
        print("Rerank unavailable; using authorized fusion results.", file=sys.stderr)
        hits = hits[:limit]
    permitted = authorized_ids(connection, token, [hit["chunk_id"] for hit in hits], trace=trace)
    return [hit for hit in hits if hit["chunk_id"] in permitted]


def authorized_hybrid_query(connection, token, question, limit=5, *, filters=None, trace=None):
    hits = authorized_fusion_candidates(connection, token, question, filters=filters, trace=trace)
    return authorized_rerank(connection, token, question, hits, limit, trace=trace)


def authorized_reference(connection, token, chunk_id):
    allowed = authorized_ids(connection, token)
    if chunk_id not in allowed:
        return None
    hit = lookup(chunk_id, allowed)
    if hit is None or not authorized_ids(connection, token, [chunk_id]):
        return None
    return hit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed")
    query = commands.add_parser("query")
    query.add_argument("question")
    query.add_argument("--limit", type=int, default=5)
    query.add_argument("--hybrid", action="store_true", help="Use DashScope embedding and rerank")
    reference = commands.add_parser("reference")
    reference.add_argument("chunk_id")
    for command in (query, reference):
        command.add_argument("--account", required=True, choices=ACCOUNTS_TO_LIBRARIES)
    args = parser.parse_args()

    try:
        with connect() as connection:
            if args.command == "seed":
                seed(connection)
                return 0
            token = fixture_tokens()[args.account]
            if args.command == "query":
                if not args.question.strip() or not 1 <= args.limit <= 20:
                    parser.error("Provide a question and a limit from 1 to 20.")
                run_query = authorized_hybrid_query if args.hybrid else authorized_query
                result = run_query(connection, token, args.question, args.limit)
            else:
                result = authorized_reference(connection, token, args.chunk_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, psycopg.Error) as exc:
        print(f"Local access request failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
