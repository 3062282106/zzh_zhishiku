"""Knowledge management operations and revision publication."""
from base64 import b64decode, b64encode
from contextlib import contextmanager
from hashlib import scrypt, sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import re
from secrets import token_bytes, token_urlsafe
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

import dashscope_models
from access import PUBLISHED_AND_VALID, reciprocal_rank_fusion, rerank_candidates, token_hash, vector_candidates
from ingest import notion_units, split_text
from metadata import normalize
import search


ROOT = Path(__file__).resolve().parent
VISIBILITY_STATUS = """
    CASE WHEN d.current_version = '' THEN 'draft'
         WHEN NOT d.published THEN 'off'
         WHEN d.valid_until <= statement_timestamp() THEN 'expired'
         WHEN d.valid_from > statement_timestamp() THEN 'pending'
         ELSE 'live' END
"""


class ManagementError(ValueError):
    pass


class WebLoginError(ManagementError):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


_migrated = False


def migrate(db):
    """Apply the schema once per process.

    Every request used to run the whole schema inside its own transaction. The
    console loads its shell with three requests in parallel, and concurrent DDL
    deadlocks (observed in production as HTTP 500 on /v1/admin/audit). The
    advisory lock serialises the first request; later ones skip it entirely.
    """
    global _migrated
    if _migrated:
        return
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(7319482165017)")
        db.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
        db.execute((ROOT / "admin_schema.sql").read_text(encoding="utf-8"))
        bootstrap_admin(db)
    _migrated = True


MIN_PASSWORD = 10
ADMIN_ID = re.compile(r"a_[0-9a-f]{10}")
ADMIN_USERNAME = re.compile(r"[A-Za-z0-9_.-]{3,32}")
_SCRYPT = {"n": 16384, "r": 8, "p": 1}


def hash_password(password):
    """scrypt with a per-account salt, cost parameters encoded next to the digest.

    Keeping the parameters in the string means they can be raised later without
    invalidating passwords that were hashed with the old ones.
    """
    salt = token_bytes(16)
    digest = scrypt(password.encode("utf-8"), salt=salt, dklen=32, **_SCRYPT)
    return "scrypt${n}${r}${p}${salt}${digest}".format(
        salt=b64encode(salt).decode(), digest=b64encode(digest).decode(), **_SCRYPT)


def verify_password(password, stored):
    try:
        scheme, n, r, p, salt, digest = (stored or "").split("$")
        if scheme != "scrypt":
            return False
        expected = b64decode(digest)
        actual = scrypt(password.encode("utf-8"), salt=b64decode(salt), dklen=len(expected),
                        n=int(n), r=int(r), p=int(p))
    except (TypeError, ValueError):
        return False
    return compare_digest(actual, expected)


def _check_password(password):
    if len(password or "") < MIN_PASSWORD:
        raise ManagementError(f"密码至少 {MIN_PASSWORD} 位。")


def _check_username(username):
    username = (username or "").strip()
    if not ADMIN_USERNAME.fullmatch(username):
        raise ManagementError("用户名只能用字母、数字、下划线、点和连字符，长度 3 到 32 位。")
    return username


def bootstrap_admin(db):
    """Seed the first operator from api.env when no account exists yet.

    Without it an upgrade leaves the console unusable: the shared token still works
    for scripts, but a person has nothing to type into the login form.
    """
    if db.execute("SELECT 1 FROM admin_account LIMIT 1").fetchone():
        return
    password = (os.environ.get("KB_ADMIN_PASSWORD") or "").strip()
    if len(password) < MIN_PASSWORD:
        return
    username = (os.environ.get("KB_ADMIN_USER") or "admin").strip() or "admin"
    db.execute("INSERT INTO admin_account (id, username, password_hash, display_name) VALUES (%s,%s,%s,%s)",
               ("a_" + uuid4().hex[:10], username, hash_password(password), "管理员"))


def admin_directory(db):
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute("""
            SELECT id, username, display_name, email, enabled, created_at, last_login_at
            FROM admin_account ORDER BY created_at
        """).fetchall()


def create_admin(db, username, password, name=None):
    username = _check_username(username)
    _check_password(password)
    display = (name or "").strip() or username
    admin = "a_" + uuid4().hex[:10]
    with db.transaction():
        if db.execute("SELECT 1 FROM admin_account WHERE lower(username)=lower(%s)", (username,)).fetchone():
            raise ManagementError("这个用户名已经有了。")
        db.execute("INSERT INTO admin_account (id, username, password_hash, display_name) VALUES (%s,%s,%s,%s)",
                   (admin, username, hash_password(password), display))
    return {"id": admin, "username": username, "name": display}


def set_admin_password(db, admin, password):
    if not ADMIN_ID.fullmatch(admin or ""):
        raise ManagementError("管理员不存在。")
    _check_password(password)
    with db.transaction():
        changed = db.execute("UPDATE admin_account SET password_hash=%s WHERE id=%s",
                             (hash_password(password), admin)).rowcount
        # A password change must end existing sessions, otherwise a stolen session
        # outlives the rotation that was supposed to fix it.
        db.execute("DELETE FROM admin_session WHERE admin_id=%s", (admin,))
    if not changed:
        raise ManagementError("管理员不存在。")


def set_admin_state(db, admin, enabled):
    if not ADMIN_ID.fullmatch(admin or ""):
        raise ManagementError("管理员不存在。")
    with db.transaction():
        changed = db.execute("UPDATE admin_account SET enabled=%s WHERE id=%s", (enabled, admin)).rowcount
        if not enabled:
            db.execute("DELETE FROM admin_session WHERE admin_id=%s", (admin,))
    if not changed:
        raise ManagementError("管理员不存在。")


def open_session(db, username, password, hours=24):
    with db.transaction():
        identity = (username or "").strip().lower()
        row = db.execute("""
            SELECT id, username, display_name, enabled, password_hash FROM admin_account
            WHERE lower(username)=%s OR lower(email)=%s
            ORDER BY (lower(username)=%s) DESC LIMIT 1
        """, (identity, identity, identity)).fetchone()
        if not row or not row[3] or not verify_password(password, row[4]):
            raise ManagementError("用户名或密码不对。")
        token = token_urlsafe(32)
        db.execute("INSERT INTO admin_session (token_hash, admin_id, expires_at) "
                   "VALUES (%s,%s, now() + make_interval(hours => %s))", (token_hash(token), row[0], hours))
        db.execute("UPDATE admin_account SET last_login_at=now() WHERE id=%s", (row[0],))
    return {"token": token, "id": row[0], "username": row[1], "name": row[2] or row[1], "expires_in": hours * 3600}


def resolve_session(db, token):
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute("""
            SELECT a.id, a.username, a.display_name
            FROM admin_session s JOIN admin_account a ON a.id = s.admin_id
            WHERE s.token_hash=%s AND s.expires_at > now() AND a.enabled
        """, (token_hash(token),)).fetchone()


def close_session(db, token):
    db.execute("DELETE FROM admin_session WHERE token_hash=%s", (token_hash(token),))


def open_member_web_session(db, email, password, setup_code=None):
    with db.transaction():
        row = db.execute("""
            SELECT m.id, COALESCE(m.display_name, m.id)
            FROM member_web_credential w JOIN member_account m ON m.id=w.member_id
            WHERE w.email=%s AND m.enabled FOR UPDATE OF m
        """, (email.lower(),)).fetchone()
        if row is None:
            raise WebLoginError(403, "没有权限，请找管理员开通权限。")
        member, name = row
        password_hash, setup_hash, setup_valid = db.execute("""
            SELECT password_hash, setup_hash, setup_expires_at > clock_timestamp()
            FROM member_web_credential WHERE member_id=%s
        """, (member,)).fetchone()
        if password_hash:
            if setup_code:
                raise WebLoginError(409, "设置凭证已使用，请返回登录。", "setup_used")
            if not verify_password(password, password_hash):
                raise WebLoginError(401, "密码错误，请找管理员重置密码。")
        else:
            if not setup_valid:
                raise WebLoginError(403, "设置凭证已过期，请找管理员重新发放。", "setup_expired")
            if not setup_code:
                raise WebLoginError(428, "首次登录或重置后，请使用管理员发给你的设置凭证。", "setup_required")
            if not compare_digest(token_hash(setup_code), setup_hash):
                raise WebLoginError(401, "设置凭证错误，请核对管理员发给你的链接或设置码。")
            _check_password(password)
            db.execute("""
                UPDATE member_web_credential SET password_hash=%s, setup_hash=NULL, setup_expires_at=NULL
                WHERE member_id=%s
            """, (hash_password(password), member))
        token = "web_" + token_urlsafe(32)
        db.execute("DELETE FROM member_web_session WHERE member_id=%s AND expires_at <= now()", (member,))
        db.execute("""
            INSERT INTO member_web_session (token_hash, member_id, expires_at)
            VALUES (%s,%s,now()+interval '24 hours')
        """, (token_hash(token), member))
    return {"token": token, "id": member, "name": name, "role": "member"}


def access_contact_url(db):
    row = db.execute("SELECT value FROM console_setting WHERE key='access_contact_url'").fetchone()
    return row[0] if row else ""


def set_access_contact_url(db, url):
    try:
        link = urlsplit(url)
        if (link.scheme != "https" or link.netloc != "applink.feishu.cn" or
            link.path != "/client/chat/open" or not link.query or
            any(character.isspace() for character in url)):
            raise ValueError
    except ValueError:
        raise ManagementError("请填写以 https://applink.feishu.cn/client/chat/open 开头的飞书单聊链接。") from None
    db.execute("""
        INSERT INTO console_setting (key, value) VALUES ('access_contact_url',%s)
        ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value
    """, (url,))
    return url


def libraries(db):
    return db.execute("SELECT id, name FROM knowledge_base WHERE owner_member_id IS NULL ORDER BY name").fetchall()


def library_workspace(db):
    counters, issues = [], []
    for key, name in libraries(db):
        rows = documents(db, key, include_pending=True)
        failed = 0
        for row in rows:
            if row["source_error"] and not row["sync_requested"]:
                kind, message = "同步失败", row["source_error"]
            elif row["file_status"] == "failed":
                kind, message = "解析失败", row["file_error"]
            elif row["publication_status"] == "failed":
                kind, message = "发布失败", row["publication_error"]
            else:
                continue
            failed += 1
            issues.append({"library": key, "library_name": name, "document": row["id"], "title": row["title"],
                           "kind": kind, "message": message, "active": row["visibility_status"] == "live",
                           "model_error": bool(re.search(r"百炼|DashScope|DeepSeek", message or "", re.I))})
        count = db.execute("""
            SELECT count(*) FROM source_document d WHERE d.kb_id=%s AND d.current_version <> ''
        """ + PUBLISHED_AND_VALID, (key,)).fetchone()[0]
        updates = [row["live_updated_at"] for row in rows if row["live_updated_at"]]
        counters.append({"id": key, "name": name, "live": count, "failed": failed,
                         "updated_at": max(updates, default=None)})
    return {"libraries": counters, "issues": issues[:30], "issue_count": len(issues)}


def documents(db, library, *, include_pending=False):
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute("""
            SELECT d.document_id AS id, d.current_version, d.published, d.owner,
                   COALESCE(v.title, f.title, s.title) AS title, v.created_at AS updated_at,
                   COALESCE(v.chunk_count, 0) AS chunk_count, COALESCE(v.version_count, 0) AS version_count,
                   CASE WHEN d.current_version <> '' THEN COALESCE(p.created_at, v.created_at) END AS live_updated_at,
                   d.valid_from, d.valid_until,
                   f.id AS file_job_id, f.status AS file_status, f.last_error AS file_error, f.auto_publish,
                   f.publication_status, f.publication_error, f.publication_valid_from, f.publication_valid_until,
                   s.id AS source_id, COALESCE(s.provider, 'upload') AS source,
                   COALESCE(s.auto_sync, d.current_version <> '') AND s.provider='feishu' AS auto_sync,
                   s.checked_at AS source_checked_at, s.last_error AS source_error, s.sync_requested,
                   s.source_url, s.user_imported,
                   """ + VISIBILITY_STATUS + """ AS visibility_status
            FROM source_document d
            JOIN knowledge_base k ON k.id = d.kb_id
            LEFT JOIN LATERAL (
                SELECT title, created_at, jsonb_array_length(chunks) AS chunk_count,
                       (SELECT count(*) FROM managed_version m2
                        WHERE m2.platform = d.platform AND m2.document_id = d.document_id) AS version_count
                FROM managed_version
                WHERE platform = d.platform AND document_id = d.document_id
                ORDER BY (id::text = d.current_version) DESC, created_at DESC, id DESC LIMIT 1
            ) v ON true
            LEFT JOIN managed_source s ON s.document_id = d.document_id AND s.library = d.kb_id
            LEFT JOIN LATERAL (
                SELECT id, title, status, last_error, auto_publish, publication_status, publication_error,
                       publication_valid_from, publication_valid_until
                FROM managed_file WHERE library = d.kb_id AND document_id = d.document_id
                ORDER BY created_at DESC, id DESC LIMIT 1
            ) f ON %s
            LEFT JOIN LATERAL (
                SELECT max(created_at) AS created_at FROM managed_publish_event
                WHERE document_id = d.document_id AND version_id::text = d.current_version
            ) p ON d.current_version <> ''
            WHERE d.kb_id = %s AND d.platform = 'upload'
              AND ((%s AND k.owner_member_id IS NULL) OR (%s = false AND v.title IS NOT NULL))
              AND (v.title IS NOT NULL OR f.id IS NOT NULL OR s.id IS NOT NULL)
            ORDER BY COALESCE(v.title, f.title, s.title), d.document_id
        """, (include_pending, library, include_pending, include_pending)).fetchall()


def versions(db, document, hybrid):
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute("""
            SELECT v.id, v.title, v.filename, v.created_at,
                   (v.keyword_index IS NOT NULL AND (%s = false OR v.vector_index IS NOT NULL)) AS ready,
                   v.last_error, jsonb_array_length(v.chunks) AS chunk_count,
                   d.current_version, d.published, d.valid_from, d.valid_until, """ + VISIBILITY_STATUS + """ AS visibility_status
            FROM managed_version v JOIN source_document d USING (platform, document_id)
            WHERE v.platform = 'upload' AND v.document_id = %s
            ORDER BY v.created_at DESC, v.id DESC
        """, (hybrid, document)).fetchall()


def preview(db, document, version):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute("""
            SELECT title, filename, original, chunks FROM managed_version
            WHERE platform = 'upload' AND document_id = %s AND id = %s
        """, (document, version)).fetchone()
    if not row:
        raise ManagementError("找不到此版本。")
    return row


def live_library_chunks(db, library, subset=None):
    sql = """
        SELECT c.chunk_id, d.platform, d.document_id, d.current_version
        FROM knowledge_base k JOIN source_document d ON d.kb_id=k.id
        JOIN source_chunk c ON c.platform=d.platform AND c.document_id=d.document_id AND c.version=d.current_version
        WHERE k.id=%s AND k.owner_member_id IS NULL
    """ + PUBLISHED_AND_VALID
    args = [library]
    if subset is not None:
        sql += " AND c.chunk_id=ANY(%s)"
        args.append(list(subset))
    return {chunk: (platform, document, version) for chunk, platform, document, version in db.execute(sql, args)}


def retrieval_stage(fetch):
    started = perf_counter()
    detail = ""
    try:
        hits = fetch()
    except dashscope_models.ModelError as error:
        hits, detail = [], str(error)
    except (OSError, KeyError, TypeError, ValueError):
        hits, detail = [], "检索服务暂不可用，请稍后重试。"
    return {"state": "failed" if detail else "ok", "detail": detail, "hits": hits,
            "duration_ms": round((perf_counter() - started) * 1000)}


def compare_library_retrieval(db, library, question):
    """Compare the production scoring stages within one shared library's live corpus."""
    scope = live_library_chunks(db, library)
    if not scope:
        return {"has_chunks": False, "stages": {}}
    allowed = set(scope)
    keyword = retrieval_stage(lambda: search.search(question, 50, allowed))
    vector = retrieval_stage(lambda: vector_candidates(question, allowed))
    fused = retrieval_stage(lambda: reciprocal_rank_fusion(keyword["hits"], vector["hits"]))
    failed = [label for label, item in [("关键词", keyword), ("向量", vector)] if item["state"] == "failed"]
    if len(failed) == 2:
        fused.update(state="failed", detail="关键词和向量召回均失败，无法融合。")
    elif failed:
        fused.update(state="degraded", detail=failed[0] + "召回失败，融合使用另一路召回结果。")
    candidates = fused["hits"]
    permitted = live_library_chunks(db, library, (hit["chunk_id"] for hit in candidates)) if candidates else {}
    candidates = [hit for hit in candidates if hit["chunk_id"] in permitted][:30]
    fused["hits"] = candidates

    if candidates:
        rerank = retrieval_stage(lambda: rerank_candidates(question, candidates, 5))
        if rerank["state"] == "failed":
            rerank.update(state="degraded", hits=candidates[:5])
    else:
        rerank = {"state": "skipped", "detail": "没有候选片段可重排。", "hits": [], "duration_ms": None}

    stages = {"keyword": keyword, "vector": vector, "fusion": fused, "rerank": rerank}
    seen = {hit["chunk_id"] for stage in stages.values() for hit in stage["hits"]}
    live = live_library_chunks(db, library, seen) if seen else {}
    fields = {"keyword": "score", "vector": "score", "fusion": "rrf_score", "rerank": "rerank_score"}
    for name, stage in stages.items():
        hits = []
        for hit in stage["hits"]:
            chunk = hit["chunk_id"]
            if chunk not in live:
                continue
            platform, document, version = live[chunk]
            hits.append({
                "chunk_id": chunk, "title": hit.get("title") or "未命名文档",
                "platform": hit.get("platform") or platform, "heading_path": hit.get("heading_path") or [],
                "text": hit.get("text") or "", "version": version,
                "document_id": document if platform == "upload" else None,
                "source_url": hit.get("reference_url") or "", "locator": hit.get("locator") or {},
                "score": hit.get(fields[name]),
            })
            if len(hits) == 5:
                break
        stage["hits"] = hits
    return {"has_chunks": True, "stages": stages}


def set_availability(db, document, expected, expected_published, expected_valid_until, published, valid_until,
                     valid_from=None, *, actor_id=None):
    with db.transaction(), db.cursor(row_factory=dict_row) as cur:
        row = cur.execute("""
            SELECT current_version, published, valid_from, valid_until
            FROM source_document WHERE platform='upload' AND document_id=%s FOR UPDATE
        """, (document,)).fetchone()
        if not row or not row["current_version"]:
            raise ManagementError("请先发布一个版本，再设置可见性。")
        if (row["current_version"], row["published"], row["valid_until"]) != (
            expected, expected_published, expected_valid_until
        ):
            raise ManagementError("文档状态已变化，请刷新后再操作。")
        if valid_until and valid_from and valid_until <= valid_from:
            raise ManagementError("到期时间必须晚于生效时间。")
        if valid_until and row["valid_from"] and valid_until <= row["valid_from"]:
            raise ManagementError("到期时间必须晚于生效时间。")
        if (row["published"], row["valid_until"], row["valid_from"]) != (published, valid_until, valid_from):
            cur.execute("""
                UPDATE source_document SET published=%s, valid_until=%s, valid_from=%s
                WHERE platform='upload' AND document_id=%s
            """, (published, valid_until, valid_from, document))
            cur.execute("""
                INSERT INTO managed_availability_event
                    (document_id, version_id, was_published, published, previous_valid_until, valid_until,
                     previous_valid_from, valid_from, actor_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (document, expected, row["published"], published, row["valid_until"], valid_until,
                  row["valid_from"], valid_from, actor_id))
    return {"published": published, "valid_until": valid_until, "valid_from": valid_from}


def markdown_chunks(document, version, title, original, source, metadata=None, *,
                    provider="upload", line_blocks=None):
    metadata = normalize(metadata)
    chunks = []
    limit = 2_000 if provider == "feishu" else 200
    for unit in notion_units(original):
        for part, text in enumerate(split_text(unit.text), 1):
            locator = {**unit.locator, "part": part}
            block_id = (line_blocks or {}).get(locator["line_start"])
            if block_id:
                locator["block_id"] = block_id
            chunk_id = sha256(f"{version}:{json.dumps(locator, sort_keys=True)}".encode()).hexdigest()
            if len(chunks) == limit:
                raise ManagementError(f"此文档超过 {limit:,} 个检索分块的导入容量。")
            chunks.append({
                "chunk_id": chunk_id, "platform": provider, "document_id": document,
                "document_version": str(version), "title": title, "heading_path": list(unit.heading),
                "text": text, "source_url": source, "reference_url": f"{source}#{block_id}" if block_id else source,
                "locator": locator,
                "metadata": metadata,
            })
    if not chunks:
        raise ManagementError("文档没有可以检索的正文。")
    return chunks


def upload(db, library, document, title, filename, original, metadata=None, *,
           source_url=None, provider="upload", line_blocks=None):
    create = document is None
    document = document or str(uuid4())
    version = uuid4()
    source = source_url or f"/v1/knowledge/originals/{document}/{version}"
    chunks = markdown_chunks(document, version, title, original, source, metadata,
                             provider=provider, line_blocks=line_blocks)
    return save_version(db, library, document, version, title, filename, original, chunks,
                        online=source_url is not None, create=create)


def record_ingest(db, kind, origin_id, library, actor_id, title):
    db.execute("""
        INSERT INTO knowledge_ingest_event (kind, origin_id, library, actor_id, title)
        SELECT %s, %s, k.id, %s, CASE WHEN k.owner_member_id IS NULL THEN %s END
        FROM knowledge_base k WHERE k.id=%s ON CONFLICT DO NOTHING
    """, (kind, origin_id, actor_id, title, library))


def delete_document(db, document, *, actor_id=None):
    with db.transaction():
        db.execute("SELECT id FROM managed_source WHERE document_platform='upload' AND document_id=%s FOR UPDATE",
                   (document,)).fetchall()
        row = db.execute("""
            SELECT kb_id FROM source_document WHERE platform='upload' AND document_id=%s FOR UPDATE
        """, (document,)).fetchone()
        if row is None:
            return False
        jobs = db.execute("""
            SELECT publication_status FROM managed_file WHERE document_id=%s FOR UPDATE
        """, (document,)).fetchall()
        if any(state == "indexing" for state, in jobs):
            raise ManagementError("文档正在构建索引，完成后可以删除。")
        db.execute("""
            INSERT INTO managed_delete_event (document_id, library, actor_id, title)
            SELECT %s, %s, %s, COALESCE(
                (SELECT title FROM managed_version WHERE platform='upload' AND document_id=%s
                 ORDER BY created_at DESC LIMIT 1),
                (SELECT title FROM managed_file WHERE document_id=%s ORDER BY created_at DESC LIMIT 1),
                (SELECT title FROM managed_source WHERE document_platform='upload' AND document_id=%s),
                '文档')
            WHERE EXISTS (SELECT 1 FROM knowledge_base WHERE id=%s AND owner_member_id IS NULL)
        """, (document, row[0], actor_id, document, document, document, row[0]))
        db.execute("""
            INSERT INTO managed_index_cleanup (index_name)
            SELECT DISTINCT i.name FROM managed_version v
            CROSS JOIN LATERAL unnest(ARRAY[v.keyword_index, v.vector_index]) AS i(name)
            WHERE v.platform='upload' AND v.document_id=%s
              AND i.name ~ '^kb-local-(chunks|hybrid)-managed-[a-f0-9]{16}$'
            ON CONFLICT DO NOTHING
        """, (document,))
        db.execute("DELETE FROM managed_file WHERE document_id=%s", (document,))
        db.execute("DELETE FROM managed_source WHERE document_platform='upload' AND document_id=%s", (document,))
        db.execute("""
            DELETE FROM managed_availability_event WHERE version_id IN (
                SELECT id FROM managed_version WHERE platform='upload' AND document_id=%s
            )
        """, (document,))
        db.execute("""
            DELETE FROM managed_publish_event WHERE version_id IN (
                SELECT id FROM managed_version WHERE platform='upload' AND document_id=%s
            )
        """, (document,))
        db.execute("DELETE FROM source_chunk WHERE platform='upload' AND document_id=%s", (document,))
        db.execute("DELETE FROM managed_version WHERE platform='upload' AND document_id=%s", (document,))
        db.execute("DELETE FROM source_document WHERE platform='upload' AND document_id=%s", (document,))
        return True


def save_version(db, library, document, version, title, filename, original, chunks, *, online=False, create=False):
    with db.transaction():
        if not db.execute("SELECT 1 FROM knowledge_base WHERE id = %s", (library,)).fetchone():
            raise ManagementError("找不到此知识库。")
        if create:
            db.execute("""
                INSERT INTO source_document (platform, document_id, kb_id, current_version, published)
                VALUES ('upload', %s, %s, '', false) ON CONFLICT DO NOTHING
            """, (document, library))
        row = db.execute("""
            SELECT kb_id FROM source_document WHERE platform='upload' AND document_id=%s FOR UPDATE
        """, (document,)).fetchone()
        if not row or row[0] != library:
            raise ManagementError("文档不属于当前知识库。")
        if not online and db.execute("SELECT 1 FROM managed_source WHERE document_id=%s", (document,)).fetchone():
            raise ManagementError("此文档已绑定在线来源，请从来源同步新版。")
        db.execute("""
            INSERT INTO managed_version (id, platform, document_id, title, filename, original, chunks)
            VALUES (%s, 'upload', %s, %s, %s, %s, %s)
        """, (version, document, title, filename, original, Jsonb(chunks)))
    return {"document_id": document, "version_id": version, "chunk_count": len(chunks)}


def build_indexes(chunks, hybrid):
    with TemporaryDirectory() as folder:
        path = Path(folder) / "chunks.jsonl"
        path.write_text("".join(json.dumps(chunk, ensure_ascii=False) + "\n" for chunk in chunks), encoding="utf-8")
        keyword = search.index_snapshot(path, managed=True)
        vector = search.index_snapshot(path, dashscope_models, managed=True) if hybrid else None
    return keyword, vector


@contextmanager
def index_errors(db, version):
    try:
        yield
    except (OSError, ValueError, KeyError) as error:
        if isinstance(error, ManagementError):
            raise
        if isinstance(error, dashscope_models.ModelError):
            message = f"百炼向量构建失败。{error}"
        else:
            message = f"索引构建或校验失败（{type(error).__name__}）。原版本仍生效。"
        db.execute("""
            UPDATE managed_version SET last_error=%s
            WHERE id=%s AND keyword_index IS NULL
        """, (message, version))
        raise ManagementError(message) from None


def activate(db, document, version, expected, hybrid, rollback=False, *, prepared=None, availability=None,
             schedule=None, actor_id=None):
    with index_errors(db, version), db.transaction(), db.cursor(row_factory=dict_row) as cur:
        row = cur.execute("""
            SELECT current_version, published, valid_until FROM source_document
            WHERE platform='upload' AND document_id=%s FOR UPDATE
        """, (document,)).fetchone()
        if not row:
            raise ManagementError("找不到此文档。")
        current = row["current_version"]
        if current != expected:
            raise ManagementError("生效版本已变化，请刷新后再操作。")
        if availability is not None and (row["published"], row["valid_until"]) != availability:
            raise ManagementError("文档的上下架状态或有效期已变化，请核对后重新发布。")
        revision = cur.execute("""
            SELECT chunks, keyword_index, vector_index FROM managed_version
            WHERE platform='upload' AND document_id=%s AND id=%s
        """, (document, version)).fetchone()
        if not revision:
            raise ManagementError("找不到此版本。")
        keyword, vector = prepared or (revision["keyword_index"], revision["vector_index"])
        if not keyword or (hybrid and not vector):
            if rollback:
                raise ManagementError("此版本尚未构建当前检索模式所需的索引。")
            keyword, vector = build_indexes(revision["chunks"], hybrid)
        for index in (keyword, vector):
            if index and search.request("GET", f"/{index}/_count")["count"] != len(revision["chunks"]):
                raise ManagementError("目标版本索引不完整。")
        cur.executemany("""
            INSERT INTO source_chunk (chunk_id, platform, document_id, version)
            VALUES (%s, 'upload', %s, %s) ON CONFLICT DO NOTHING
        """, [(chunk["chunk_id"], document, str(version)) for chunk in revision["chunks"]])
        cur.execute("""
            UPDATE managed_version SET keyword_index=%s, vector_index=%s, last_error=NULL WHERE id=%s
        """, (keyword, vector, version))
        cur.execute("""
            UPDATE source_document SET current_version=%s, published=true
            WHERE platform='upload' AND document_id=%s
        """, (str(version), document))
        if schedule is not None:
            valid_from, valid_until = schedule
            cur.execute("""
                UPDATE source_document SET valid_from=%s, valid_until=%s
                WHERE platform='upload' AND document_id=%s
            """, (valid_from, valid_until, document))
            cur.execute("""
                INSERT INTO managed_availability_event
                    (document_id, version_id, was_published, published, previous_valid_until, valid_until,
                     previous_valid_from, valid_from, actor_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (document, version, row["published"], True, row["valid_until"], valid_until, None, valid_from, actor_id))
        if current != str(version):
            cur.execute("""
                INSERT INTO managed_publish_event (document_id, previous_version, version_id, action, actor_id)
                VALUES (%s, %s, %s, %s, %s)
            """, (document, current, version, "rollback" if rollback else "publish", actor_id))
    return {"current_version": version}


def set_owner(db, document, owner):
    with db.transaction():
        if not db.execute("SELECT 1 FROM source_document WHERE platform='upload' AND document_id=%s",
                          (document,)).fetchone():
            raise ManagementError("找不到此文档。")
        db.execute("UPDATE source_document SET owner=%s WHERE platform='upload' AND document_id=%s",
                   (owner, document))
    return {"owner": owner}


def member_directory(db):
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute("""
            SELECT m.id, COALESCE(m.display_name, m.id) AS name, m.email,
                   COALESCE(m.kind, 'employee') AS kind, m.enabled, m.personal_upload,
                   CASE WHEN w.member_id IS NULL THEN 'not_enabled'
                        WHEN w.password_hash IS NOT NULL THEN 'active'
                        WHEN w.setup_expires_at <= now() THEN 'expired' ELSE 'pending' END AS web_status,
                   COALESCE(json_agg(json_build_object(
                       'library', g.kb_id, 'name', kb.name,
                       'expires_at', g.expires_at, 'revoked_at', g.revoked_at
                   ) ORDER BY kb.name) FILTER (WHERE kb.id IS NOT NULL), '[]'::json) AS grants
            FROM member_account m
            LEFT JOIN knowledge_grant g ON g.member_id = m.id
            LEFT JOIN knowledge_base kb ON kb.id = g.kb_id AND kb.owner_member_id IS NULL
            LEFT JOIN member_web_credential w ON w.member_id=m.id
            GROUP BY m.id, w.member_id, w.password_hash, w.setup_expires_at
            ORDER BY name
        """).fetchall()


def set_member_grants(db, member, libraries, expires_at=None, personal_upload=None):
    if expires_at is not None and expires_at.utcoffset() is None:
        raise ManagementError("到期时间需要包含时区。")
    with db.transaction():
        if not db.execute("SELECT 1 FROM member_account WHERE id=%s AND enabled FOR UPDATE", (member,)).fetchone():
            raise ManagementError("找不到已启用的成员。")
        known = {key for key, _ in db.execute("SELECT id, name FROM knowledge_base WHERE owner_member_id IS NULL")}
        unknown = [name for name in libraries if name not in known]
        if unknown:
            raise ManagementError("找不到知识库：" + "、".join(unknown))
        db.execute("""
            UPDATE knowledge_grant SET revoked_at=now(), updated_at=now()
            WHERE member_id=%s AND revoked_at IS NULL AND NOT (kb_id = ANY(%s))
        """, (member, libraries))
        if personal_upload is not None and db.execute("""
            UPDATE member_account SET personal_upload=%s WHERE id=%s AND personal_upload IS DISTINCT FROM %s
        """, (personal_upload, member, personal_upload)).rowcount:
            member_event(db, member, "personal_upload_enabled" if personal_upload else "personal_upload_revoked")
        for library in libraries:
            db.execute("""
                INSERT INTO knowledge_grant (member_id, kb_id, expires_at, revoked_at, updated_at)
                VALUES (%s, %s, %s, NULL, now())
                ON CONFLICT (member_id, kb_id) DO UPDATE
                  SET revoked_at=NULL, expires_at=excluded.expires_at, updated_at=now()
            """, (member, library, expires_at))
    return {"member": member, "libraries": libraries}


MEMBER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
MEMBER_EVENTS = {"created": "新建成员", "disabled": "停用成员", "enabled": "启用成员", "token_reset": "重置令牌",
                 "web_opened": "开通网页登录", "web_password_reset": "重置网页密码",
                 "personal_upload_enabled": "开通个人库上传", "personal_upload_revoked": "撤销个人库上传"}


def member_event(db, member, action, detail=None):
    db.execute("INSERT INTO member_event (id, member, action, detail) VALUES (%s,%s,%s,%s)",
               (uuid4(), member, action, detail))


def normalize_member_email(value):
    email = (value or "").strip().lower()
    if not email or len(email) > 200 or not re.fullmatch(r"[^\s@]+@[^\s@]+", email):
        raise ManagementError("请填写有效的邮箱。")
    return email


def issue_member_web_setup(db, member, email=None):
    with db.transaction():
        row = db.execute("SELECT email,enabled FROM member_account WHERE id=%s FOR UPDATE", (member,)).fetchone()
        if row is None or not row[1]:
            raise ManagementError("找不到已启用的成员。")
        email = normalize_member_email(row[0] or email)
        code = token_urlsafe(18)
        existing = db.execute("SELECT 1 FROM member_web_credential WHERE member_id=%s", (member,)).fetchone()
        if db.execute("SELECT 1 FROM member_account WHERE lower(email)=%s AND id<>%s", (email, member)).fetchone():
            raise ManagementError("这个邮箱已绑定其他成员。")
        db.execute("UPDATE member_account SET email=%s WHERE id=%s", (email, member))
        try:
            with db.transaction():
                (expires_at,) = db.execute("""
                    INSERT INTO member_web_credential (member_id,email,setup_hash,setup_expires_at)
                    VALUES (%s,%s,%s,clock_timestamp()+interval '24 hours')
                    ON CONFLICT (member_id) DO UPDATE SET email=EXCLUDED.email, password_hash=NULL,
                        setup_hash=EXCLUDED.setup_hash, setup_expires_at=EXCLUDED.setup_expires_at
                    RETURNING setup_expires_at
                """, (member, email, token_hash(code))).fetchone()
        except UniqueViolation:
            raise ManagementError("这个邮箱已绑定其他成员。") from None
        db.execute("DELETE FROM member_web_session WHERE member_id=%s", (member,))
        member_event(db, member, "web_password_reset" if existing else "web_opened")
    return {"email": email, "setup_code": code, "expires_at": expires_at}


def create_member(db, name, email=None, libraries=(), expires_at=None, kind="employee", *, enable_web=False, personal_upload=False):
    """Create an account and return its token once.

    Only the hash is stored, so the plaintext token exists exactly once — in this
    response. There is no endpoint that can hand it out again; a lost token is
    rotated, never recovered.
    """
    name = (name or "").strip()
    if not name or len(name) > 120:
        raise ManagementError("请填写成员姓名，不超过 120 字。")
    email = normalize_member_email(email) if (email or "").strip() else None
    if expires_at is not None and expires_at.utcoffset() is None:
        raise ManagementError("到期时间需要包含时区。")
    token = token_urlsafe(32)
    member = "m_" + uuid4().hex[:10]
    with db.transaction():
        if email and db.execute("SELECT 1 FROM member_account WHERE lower(email)=%s", (email,)).fetchone():
            raise ManagementError("这个邮箱已经有成员了，直接给他授权即可。")
        db.execute("""
            INSERT INTO member_account (id, token_hash, enabled, display_name, email, kind)
            VALUES (%s,%s,true,%s,%s,%s)
        """, (member, token_hash(token), name, email, kind))
        member_event(db, member, "created", name + (f" <{email}>" if email else ""))
        if libraries or personal_upload:
            set_member_grants(db, member, list(libraries), expires_at, personal_upload)
        web_setup = issue_member_web_setup(db, member) if email and enable_web else None
    return {"id": member, "name": name, "email": email, "kind": kind, "token": token,
            "libraries": list(libraries), "web_setup": web_setup}


def reset_member_token(db, member):
    """Issue a new token. The previous one stops working immediately."""
    if not MEMBER_ID.fullmatch(member or ""):
        raise ManagementError("成员标识无效。")
    token = token_urlsafe(32)
    with db.transaction():
        if not db.execute("UPDATE member_account SET token_hash=%s WHERE id=%s", (token_hash(token), member)).rowcount:
            raise ManagementError("找不到此成员。")
        member_event(db, member, "token_reset")
    return {"id": member, "token": token}


def set_member_state(db, member, enabled):
    if not MEMBER_ID.fullmatch(member or ""):
        raise ManagementError("成员标识无效。")
    with db.transaction():
        row = db.execute("SELECT enabled FROM member_account WHERE id=%s FOR UPDATE", (member,)).fetchone()
        if not row:
            raise ManagementError("找不到此成员。")
        if row[0] == enabled:
            return {"id": member, "enabled": enabled}
        db.execute("UPDATE member_account SET enabled=%s WHERE id=%s", (enabled, member))
        if not enabled:
            db.execute("DELETE FROM member_web_session WHERE member_id=%s", (member,))
        member_event(db, member, "enabled" if enabled else "disabled")
    return {"id": member, "enabled": enabled}


PARSE_STATES = {"queued": "queued", "parsing": "running", "ready": "done", "failed": "failed"}
PUBLISH_STATES = {"queued": "queued", "indexing": "running", "published": "done", "failed": "failed"}


def task_feed(db, library=None, days=30, *, member=None):
    scope, parameters = "", []
    if library:
        scope, parameters = " AND f.library=%s", [library]
    if member:
        scope += " AND %s IN (COALESCE(f.requested_by,kb.owner_member_id), f.publication_actor_id)"
        parameters.append(member)
    with db.cursor(row_factory=dict_row) as cur:
        files = cur.execute("""
            SELECT f.id, f.document_id, f.library, kb.name AS library_name, f.title, f.filename,
                   f.status, f.attempts, f.next_check, f.last_error, f.created_at,
                   f.publication_status, f.publication_error, f.publication_requested_at, f.auto_publish,
                   kb.owner_member_id IS NOT NULL AS personal,
                   COALESCE(f.requested_by,kb.owner_member_id) AS member_id,
                   COALESCE(m.display_name,a.display_name,a.username,f.requested_by,kb.owner_member_id) AS member_name,
                   COALESCE(f.publication_actor_id,f.requested_by,kb.owner_member_id) AS publisher_id,
                   COALESCE(pa.display_name,pa.username,pm.display_name,m.display_name,a.display_name,a.username,
                            f.publication_actor_id,f.requested_by,kb.owner_member_id) AS publisher_name,
                   -- next_check is the "look at me again" clock, and a live worker claims a
                   -- free queued job immediately, so a queue that nobody touched for five
                   -- minutes means the parser is down. The NOT EXISTS guard keeps a busy
                   -- worker from looking dead: while it runs anything, the queue is just deep.
                   ((f.status = 'queued' AND f.attempts = 0
                     AND f.next_check < statement_timestamp() - interval '5 minutes'
                     AND NOT EXISTS (SELECT 1 FROM managed_file busy WHERE busy.status = 'parsing'))
                    OR (f.status = 'parsing' AND f.lease_until IS NOT NULL
                        AND f.lease_until < statement_timestamp() - interval '5 minutes')) AS stalled,
                   GREATEST(0, EXTRACT(EPOCH FROM (statement_timestamp() - f.created_at))::int)
                     AS waiting_seconds
            FROM managed_file f JOIN knowledge_base kb ON kb.id = f.library
            LEFT JOIN member_account m ON m.id=COALESCE(f.requested_by,kb.owner_member_id)
            LEFT JOIN admin_account a ON a.id=f.requested_by
            LEFT JOIN admin_account pa ON pa.id=f.publication_actor_id
            LEFT JOIN member_account pm ON pm.id=f.publication_actor_id
            WHERE f.created_at > statement_timestamp() - make_interval(days => %s)""" + scope + """
            ORDER BY COALESCE(f.publication_requested_at, f.created_at) DESC LIMIT 200
        """, [days, *parameters]).fetchall()
        source_scope, source_parameters = "", []
        if library:
            source_scope, source_parameters = " AND s.library=%s", [library]
        if member:
            source_scope += " AND COALESCE(s.requested_by,kb.owner_member_id)=%s"
            source_parameters.append(member)
        sources = cur.execute("""
            SELECT s.id, s.document_id, s.library, kb.name AS library_name, s.title, s.provider,
                   s.checked_at, s.last_error, s.user_imported, kb.owner_member_id IS NOT NULL AS personal,
                   COALESCE(s.requested_by,kb.owner_member_id) AS member_id,
                   COALESCE(m.display_name,a.display_name,a.username,s.requested_by,kb.owner_member_id) AS member_name
            FROM managed_source s JOIN knowledge_base kb ON kb.id = s.library
            LEFT JOIN member_account m ON m.id=COALESCE(s.requested_by,kb.owner_member_id)
            LEFT JOIN admin_account a ON a.id=s.requested_by
            WHERE s.checked_at > statement_timestamp() - make_interval(days => %s)""" + source_scope + """
            ORDER BY s.checked_at DESC LIMIT 100
        """, [days, *source_parameters]).fetchall()

    items = []
    for row in files:
        if row["publication_status"] and (not member or row["publisher_id"] == member):
            items.append({
                "id": "publish:" + str(row["id"]), "kind": "publish", "job_id": str(row["id"]),
                "version_id": str(row["id"]), "document_id": row["document_id"],
                "library": row["library"], "library_name": row["library_name"],
                "title": row["title"], "filename": row["filename"],
                "status": PUBLISH_STATES.get(row["publication_status"], "queued"),
                "error": row["publication_error"], "at": row["publication_requested_at"],
                "member_id": row["publisher_id"], "member_name": row["publisher_name"], "personal": row["personal"],
            })
        if member and row["member_id"] != member:
            continue
        items.append({
            "id": "parse:" + str(row["id"]), "kind": "parse", "job_id": str(row["id"]),
            "version_id": str(row["id"]), "document_id": row["document_id"],
            "library": row["library"], "library_name": row["library_name"],
            "title": row["title"], "filename": row["filename"],
            "status": PARSE_STATES.get(row["status"], "queued"),
            "error": row["last_error"], "at": row["created_at"],
            "stalled": bool(row["stalled"]), "waiting_seconds": row["waiting_seconds"],
            "member_id": row["member_id"], "member_name": row["member_name"], "personal": row["personal"],
            "auto_publish": row["auto_publish"] or row["personal"],
        })
    for row in sources:
        items.append({
            "id": "sync:" + str(row["id"]), "kind": "sync", "source_id": str(row["id"]),
            "document_id": row["document_id"], "library": row["library"],
            "library_name": row["library_name"], "title": row["title"],
            "filename": row["provider"], "status": "failed" if row["last_error"] else "done",
            "error": row["last_error"], "at": row["checked_at"],
            "member_id": row["member_id"], "member_name": row["member_name"], "personal": row["personal"],
            "user_imported": row["user_imported"],
        })
    for item in items:
        if item["personal"]:
            item.update(title="个人知识库", filename=None, document_id=None, version_id=None, job_id=None,
                        source_id=None, library=None, error="处理失败" if item["error"] else None)
    items.sort(key=lambda item: item["at"] or "", reverse=True)
    return items


AUDIT_KINDS = {"publish": "发布", "rollback": "回滚", "unpublish": "下架", "restore": "恢复上线",
               "schedule": "调整有效期", "grant": "授权", "revoke": "撤销访问", "delete": "删除文档", "upload": "上传文档", **MEMBER_EVENTS}


def retrieval_feed(db, *, days, member, library, status, before, limit):
    conditions = ["e.recorded_at >= now() - make_interval(days => %s)"]
    parameters = [days]
    for field, value in (("member_id", member), ("status", status), ("id", before)):
        if value is not None:
            conditions.append(f"e.{field} {'<' if field == 'id' else '='} %s")
            parameters.append(value)
    if library is not None:
        conditions.append("(%s = ANY(e.searched_library_ids) OR %s = ANY(e.evidence_library_ids))")
        parameters.extend((library, library))
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute("""
            SELECT e.id, e.recorded_at, e.member_id,
                   COALESCE(m.display_name, a.display_name, a.username, e.member_id) AS member_name,
                   e.status, e.channel, e.evidence_count, e.duration_ms, e.stages_ms,
                   ARRAY(SELECT COALESCE(k.name, ids.id) FROM unnest(e.searched_library_ids) AS ids(id)
                         LEFT JOIN knowledge_base k USING (id) WHERE k.owner_member_id IS NULL ORDER BY COALESCE(k.name, ids.id)) AS searched_libraries,
                   ARRAY(SELECT COALESCE(k.name, ids.id) FROM unnest(e.evidence_library_ids) AS ids(id)
                         LEFT JOIN knowledge_base k USING (id) WHERE k.owner_member_id IS NULL ORDER BY COALESCE(k.name, ids.id)) AS evidence_libraries
            FROM retrieval_event e LEFT JOIN member_account m ON m.id=e.member_id
            LEFT JOIN admin_account a ON a.id=e.member_id
            WHERE """ + " AND ".join(conditions) + " ORDER BY e.id DESC LIMIT %s", (*parameters, limit + 1)).fetchall()
    return {"items": rows[:limit], "next_before": rows[limit - 1]["id"] if len(rows) > limit else None}


def audit_feed(db, library=None, kind=None, limit=200, *, member=None):
    values = [("feed.library", library), ("feed.action", kind), ("feed.member", member)]
    conditions = [column + "=%s" for column, value in values if value]
    parameters = [value for _, value in values if value]
    scope = " WHERE " + " AND ".join(conditions) if conditions else ""
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute("""
            SELECT feed.*, COALESCE(m.display_name,a.display_name,a.username,feed.member) AS member_name FROM (
                SELECT 'upload' AS source, i.created_at AS at, 'upload' AS action,
                       i.library, k.name AS library_name,
                       COALESCE(i.title, CASE WHEN i.kind='feishu' THEN '飞书链接' ELSE '上传文件' END) AS object_title,
                       NULL::text AS version_id, NULL::text AS document_id, i.actor_id AS member
                FROM knowledge_ingest_event i JOIN knowledge_base k ON k.id=i.library
                UNION ALL
                SELECT 'publish', e.created_at, e.action, d.kb_id, kb.name,
                       CASE WHEN kb.owner_member_id IS NULL THEN mv.title ELSE '个人文档' END,
                       CASE WHEN kb.owner_member_id IS NULL THEN e.version_id::text END,
                       CASE WHEN kb.owner_member_id IS NULL THEN e.document_id END,
                       COALESCE(e.actor_id,kb.owner_member_id, f.requested_by)
                FROM managed_publish_event e
                JOIN managed_version mv ON mv.id = e.version_id
                JOIN source_document d ON d.platform='upload' AND d.document_id = e.document_id
                JOIN knowledge_base kb ON kb.id=d.kb_id
                LEFT JOIN managed_file f ON f.id=e.version_id
                UNION ALL
                SELECT 'availability',
                       a.created_at,
                       CASE WHEN a.was_published IS DISTINCT FROM a.published
                            THEN CASE WHEN a.published THEN 'restore' ELSE 'unpublish' END
                            ELSE 'schedule' END,
                       d.kb_id, kb.name,
                       CASE WHEN kb.owner_member_id IS NULL THEN mv.title ELSE '个人文档' END,
                       CASE WHEN kb.owner_member_id IS NULL THEN a.version_id::text END,
                       CASE WHEN kb.owner_member_id IS NULL THEN a.document_id END,
                       COALESCE(a.actor_id,kb.owner_member_id)
                FROM managed_availability_event a
                JOIN managed_version mv ON mv.id = a.version_id
                JOIN source_document d ON d.platform='upload' AND d.document_id = a.document_id
                JOIN knowledge_base kb ON kb.id=d.kb_id
                UNION ALL
                SELECT 'deletion', e.created_at, 'delete', e.library, kb.name, e.title, NULL, e.document_id, e.actor_id
                FROM managed_delete_event e
                JOIN knowledge_base kb ON kb.id=e.library AND kb.owner_member_id IS NULL
                UNION ALL
                SELECT 'grant', g.updated_at, CASE WHEN g.revoked_at IS NULL THEN 'grant' ELSE 'revoke' END,
                       g.kb_id, kb.name, COALESCE(m.display_name, m.id), NULL, NULL, m.id
                FROM knowledge_grant g
                JOIN knowledge_base kb ON kb.id = g.kb_id AND kb.owner_member_id IS NULL
                JOIN member_account m ON m.id = g.member_id
                UNION ALL
                -- Account lifecycle: creating, disabling and rotating a token leave no
                -- trace in knowledge_grant, and the token itself is only stored hashed.
                SELECT 'member', e.created_at, e.action, NULL::text, NULL::text,
                       COALESCE(m.display_name, e.member), NULL::text, NULL::text, e.member
                FROM member_event e
                LEFT JOIN member_account m ON m.id = e.member
            ) feed
            LEFT JOIN member_account m ON m.id=feed.member
            LEFT JOIN admin_account a ON a.id=feed.member""" + scope + """
            ORDER BY at DESC LIMIT %s
        """, [*parameters, limit]).fetchall()
    for row in rows:
        row["action_label"] = AUDIT_KINDS.get(row["action"], row["action"])
    return rows


def _terms(text):
    lowered = text.lower()
    terms = set(re.findall(r"[a-z0-9]{2,}", lowered))
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        terms.add(run)
        terms.update(run[index:index + 2] for index in range(len(run) - 1))
    return terms


def probe(db, document, version, question, member):
    """Score one draft version against a question for a specific member's permissions."""
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute("""
            SELECT d.kb_id, d.current_version, d.published, d.valid_from, d.valid_until,
                   kb.name AS library_name, v.title, v.chunks,
                   COALESCE(m.display_name, m.id) AS member_name, m.kind
            FROM source_document d
            JOIN knowledge_base kb ON kb.id = d.kb_id
            JOIN managed_version v ON v.platform = d.platform AND v.document_id = d.document_id AND v.id = %s
            LEFT JOIN member_account m ON m.id = %s
            WHERE d.platform='upload' AND d.document_id = %s
        """, (version, member, document)).fetchone()
        if not row:
            raise ManagementError("找不到此版本或此成员。")
        grant = cur.execute("""
            SELECT expires_at FROM knowledge_grant
            WHERE member_id=%s AND kb_id=%s AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > statement_timestamp())
        """, (member, row["kb_id"])).fetchone()
    if row["member_name"] is None:
        raise ManagementError("找不到此成员。")
    if not grant:
        return {"allowed": False, "member": row["member_name"], "library": row["library_name"],
                "reason": f"{row['member_name']} 没有「{row['library_name']}」的访问权限。",
                "hits": [], "live": False}
    terms = _terms(question)
    scored = []
    for chunk in row["chunks"]:
        heading = " / ".join(chunk.get("heading_path") or [])
        body = chunk.get("text") or ""
        haystack = (chunk.get("title") or "") + "\n" + heading + "\n" + body
        matched = terms & _terms(haystack)
        if not matched:
            continue
        heading_hits = len(terms & _terms(heading))
        score = len(matched) + heading_hits * 2
        scored.append((score, len(matched), chunk, heading))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    hits = [{
        "chunk_id": chunk["chunk_id"], "text": chunk["text"], "heading_path": chunk.get("heading_path") or [],
        "locator": chunk.get("locator") or {}, "score": score, "matched": matched,
    } for score, matched, chunk, _ in scored[:5]]
    return {"allowed": True, "member": row["member_name"], "library": row["library_name"],
            "live": str(version) == row["current_version"] and row["published"], "hits": hits}
