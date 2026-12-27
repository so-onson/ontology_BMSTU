import hashlib
import base64
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Optional

import fitz
import psycopg
from docx import Document
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from minio import Minio
from minio.error import S3Error
from openai import OpenAI
from pgvector.psycopg import register_vector
from pydantic import BaseModel, Field
from itsdangerous import BadSignature, URLSafeTimedSerializer
from psycopg.types.json import Jsonb
from pyshacl import validate as shacl_validate
from rdflib import Graph, Literal, Namespace, RDF, RDFS, XSD

EX = Namespace("https://opora.example/ontology#")
PROV = Namespace("http://www.w3.org/ns/prov#")
LEGACY_GRAPH_PATH = Path(os.getenv("LEGACY_GRAPH_PATH", "/legacy/knowledge.ttl"))
FUSEKI_URL = os.getenv("FUSEKI_URL", "http://localhost:3030/ds").rstrip("/")
FUSEKI_USER = os.getenv("FUSEKI_USER", "admin")
FUSEKI_PASSWORD = os.getenv("FUSEKI_PASSWORD", "")
FUSEKI_GRAPH_URI = "https://opora.example/graph/knowledge"
FUSEKI_QUERY_URL = f"{FUSEKI_URL}/sparql"
FUSEKI_UPDATE_URL = f"{FUSEKI_URL}/update"
FUSEKI_DATA_URL = f"{FUSEKI_URL}/data"
SHAPES_PATH = Path(os.getenv("SHAPES_PATH", "/app/shapes.ttl"))
SESSION_SECRET = os.getenv("SESSION_SECRET", "local-dev-session-secret-change-me")
SESSION_COOKIE = "opora_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 14
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://support:support-dev@localhost:5432/support")
SERVICE_NAME = os.getenv("SERVICE_NAME", "knowledge")
SERVICE_TOKEN = os.getenv("SERVICE_TOKEN", "opora-local-internal-token")
IDENTITY_SERVICE_URL = os.getenv("IDENTITY_SERVICE_URL", "http://localhost:8001").rstrip("/")
DIALOGUE_SERVICE_URL = os.getenv("DIALOGUE_SERVICE_URL", "http://localhost:8002").rstrip("/")
SEARCH_SERVICE_URL = os.getenv("SEARCH_SERVICE_URL", "http://localhost:8003").rstrip("/")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "localhost:9000")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "opora-sources")
EMBED_DIM = int(os.getenv("EMBEDDING_DIMENSIONS", "1536"))
EMBEDDINGS_ENABLED = os.getenv("EMBEDDINGS_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
OPENAI_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
CHAT_MODEL = os.getenv("OPENAI_CHAT_MODEL", "gpt-4o-mini")
CHAT_TEMPERATURE = float(os.getenv("OPENAI_CHAT_TEMPERATURE", "0.35"))
CHAT_MAX_TOKENS = int(os.getenv("OPENAI_CHAT_MAX_TOKENS", "500"))
EMBED_MODEL = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
SYSTEM_PROMPT_PATH = Path(os.getenv("SYSTEM_PROMPT_PATH", str(Path(__file__).parent / "prompts" / "student_support_ru.txt")))
LOCK = threading.RLock()
LOGGER = logging.getLogger("opora")
g = Graph()
g.bind("op", EX); g.bind("prov", PROV); g.bind("rdfs", RDFS)
minio_client: Optional[Minio] = None
llm_client: Optional[OpenAI] = None
vector_status = {"database": "starting", "minio": "starting", "fuseki": "starting", "embeddings": "local-hash"}


def now():
    return datetime.now(timezone.utc).isoformat()


def load_system_prompt():
    try:
        return SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ("Ты — спокойный и бережный помощник по психологической поддержке студентов. "
                "Не ставь диагнозы, не назначай лечение и не выдумывай факты. Отвечай кратко, с эмпатией, "
                "используй только подтверждённый контекст и задай не более одного открытого вопроса.")


def uri(kind: str, ident: str):
    return EX[f"{kind}/{ident}"]


def text(obj):
    return str(obj) if obj is not None else ""


def fuseki_request(url, method="GET", data=None, content_type=None, accept=None):
    headers = {}
    if content_type:
        headers["Content-Type"] = content_type
    if accept:
        headers["Accept"] = accept
    if FUSEKI_USER and FUSEKI_PASSWORD:
        token = base64.b64encode(f"{FUSEKI_USER}:{FUSEKI_PASSWORD}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1200]
        raise RuntimeError(f"Fuseki {method} {url} returned HTTP {exc.code}: {detail}") from exc


def sparql_select(query):
    body = urllib.parse.urlencode({"query": query}).encode("utf-8")
    raw = fuseki_request(FUSEKI_QUERY_URL, "POST", body, "application/x-www-form-urlencoded; charset=utf-8", "application/sparql-results+json")
    return json.loads(raw).get("results", {}).get("bindings", [])


def binding_value(row, key):
    value = row.get(key)
    return value.get("value", "") if value else ""


def uri_tail(value):
    return value.rsplit("/", 1)[-1] if value else ""


def assertion_from_binding(r):
    subject, obj = binding_value(r, "subject"), binding_value(r, "object")
    source, chunk = binding_value(r, "source"), binding_value(r, "chunk")
    return {"id": uri_tail(binding_value(r, "a")), "subject": uri_tail(subject),
            "subject_label": binding_value(r, "subjectLabel"), "predicate": binding_value(r, "predicate"),
            "object": uri_tail(obj), "object_label": binding_value(r, "objectLabel"),
            "statement": binding_value(r, "statement"), "status": binding_value(r, "status"),
            "source": binding_value(r, "sourceLabel"), "chunk": binding_value(r, "chunkText"),
            "created_at": binding_value(r, "createdAt"), "review_note": binding_value(r, "reviewNote"),
            "source_id": uri_tail(source), "chunk_id": uri_tail(chunk)}


def graph_edges_for_nodes(node_ids):
    if not node_ids:
        return []
    values = " ".join(uri("unit", ident).n3() for ident in sorted(set(node_ids)))
    query = f"""PREFIX op: <{EX}> PREFIX rdfs: <{RDFS}>
    SELECT DISTINCT ?a ?status ?subject ?subjectLabel ?predicate ?object ?objectLabel ?statement ?source ?sourceLabel ?chunk ?chunkText ?createdAt ?reviewNote
    WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{
      VALUES ?current {{ {values} }}
      ?a a op:SemanticAssertion ; op:status "confirmed" ; op:subject ?subject .
      OPTIONAL {{ ?a op:predicate ?predicate }} OPTIONAL {{ ?a op:object ?object . ?object rdfs:label ?objectLabel }}
      OPTIONAL {{ ?subject rdfs:label ?subjectLabel }} OPTIONAL {{ ?a op:statement ?statement }}
      OPTIONAL {{ ?a op:source ?source . OPTIONAL {{ ?source rdfs:label ?sourceLabel }} }}
      OPTIONAL {{ ?a op:chunk ?chunk . OPTIONAL {{ ?chunk op:text ?chunkText }} }}
      OPTIONAL {{ ?a op:createdAt ?createdAt }} OPTIONAL {{ ?a op:reviewNote ?reviewNote }}
      BIND("confirmed" AS ?status)
      FILTER(?subject = ?current || (BOUND(?object) && ?object = ?current))
    }} }}"""
    return [assertion_from_binding(r) for r in sparql_select(query)]


def assertions_for_chunks(chunk_ids):
    if not chunk_ids:
        return []
    values = " ".join(uri("chunk", ident).n3() for ident in sorted(set(chunk_ids)))
    query = f"""PREFIX op: <{EX}> PREFIX rdfs: <{RDFS}>
    SELECT DISTINCT ?a ?status ?subject ?subjectLabel ?predicate ?object ?objectLabel ?statement ?source ?sourceLabel ?chunk ?chunkText ?createdAt ?reviewNote
    WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{
      VALUES ?chunk {{ {values} }}
      ?a a op:SemanticAssertion ; op:status "confirmed" ; op:chunk ?chunk .
      OPTIONAL {{ ?a op:subject ?subject }}
      OPTIONAL {{ ?a op:predicate ?predicate }} OPTIONAL {{ ?a op:object ?object . ?object rdfs:label ?objectLabel }}
      OPTIONAL {{ ?subject rdfs:label ?subjectLabel }} OPTIONAL {{ ?a op:statement ?statement }}
      OPTIONAL {{ ?a op:source ?source . OPTIONAL {{ ?source rdfs:label ?sourceLabel }} }}
      OPTIONAL {{ ?chunk op:text ?chunkText }} OPTIONAL {{ ?a op:createdAt ?createdAt }} OPTIONAL {{ ?a op:reviewNote ?reviewNote }}
      BIND("confirmed" AS ?status)
    }} }}"""
    return [assertion_from_binding(r) for r in sparql_select(query)]


def units():
    query = f"""PREFIX op: <{EX}> PREFIX rdfs: <{RDFS}>
    SELECT ?unit ?label ?kind ?description ?aspect WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{
      ?unit a op:SemanticUnit ; rdfs:label ?label ; op:unitType ?kind ; op:description ?description ; op:aspectType ?aspect .
    }} }} ORDER BY LCASE(STR(?label))"""
    rows = sparql_select(query)
    return [{"id": uri_tail(binding_value(r, "unit")), "label": binding_value(r, "label"),
             "type": binding_value(r, "kind"), "description": binding_value(r, "description"),
             "aspect": binding_value(r, "aspect")} for r in rows]


def ontology_schema():
    query = f"""PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
    PREFIX rdfs: <{RDFS}> PREFIX owl: <http://www.w3.org/2002/07/owl#>
    SELECT DISTINCT ?resource ?kind ?label ?comment WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{
      {{ ?resource a rdfs:Class . BIND("class" AS ?kind) }} UNION
      {{ ?resource a owl:Class . BIND("class" AS ?kind) }} UNION
      {{ ?resource a rdf:Property . BIND("property" AS ?kind) }}
      OPTIONAL {{ ?resource rdfs:label ?label }}
      OPTIONAL {{ ?resource rdfs:comment ?comment }}
    }} }} ORDER BY ?kind ?resource"""
    return [{"uri": binding_value(row, "resource"), "kind": binding_value(row, "kind"),
             "label": binding_value(row, "label"), "description": binding_value(row, "comment")}
            for row in sparql_select(query)]


def assertions(status=None):
    status_filter = f"FILTER(?status = {Literal(status).n3()})" if status else ""
    query = f"""PREFIX op: <{EX}> PREFIX rdfs: <{RDFS}>
    SELECT ?a ?status ?subject ?subjectLabel ?predicate ?object ?objectLabel ?statement ?source ?sourceLabel ?chunk ?chunkText ?createdAt ?reviewNote
    WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{
      ?a a op:SemanticAssertion ; op:status ?status .
      OPTIONAL {{ ?a op:subject ?subject . ?subject rdfs:label ?subjectLabel }}
      OPTIONAL {{ ?a op:predicate ?predicate }} OPTIONAL {{ ?a op:object ?object . ?object rdfs:label ?objectLabel }}
      OPTIONAL {{ ?a op:statement ?statement }} OPTIONAL {{ ?a op:source ?source . OPTIONAL {{ ?source rdfs:label ?sourceLabel }} }}
      OPTIONAL {{ ?a op:chunk ?chunk . OPTIONAL {{ ?chunk op:text ?chunkText }} }}
      OPTIONAL {{ ?a op:createdAt ?createdAt }} OPTIONAL {{ ?a op:reviewNote ?reviewNote }}
      {status_filter}
    }} }}"""
    rows = sparql_select(query)
    return [assertion_from_binding(r) for r in rows]


def add_unit(label: str, kind: str, description: str, aspect: str, ident: Optional[str] = None):
    ident = ident or str(uuid.uuid4())
    node = uri("unit", ident)
    g.add((node, RDF.type, EX.SemanticUnit)); g.add((node, EX.unitType, Literal(kind)))
    g.add((node, RDFS.label, Literal(label))); g.add((node, EX.description, Literal(description)))
    g.add((node, EX.aspectType, Literal(aspect))); g.add((node, EX.createdAt, Literal(now(), datatype=XSD.dateTime)))
    return ident


def add_assertion(subject_id, predicate, object_id, source_id, chunk_id, status="confirmed", statement=None):
    ident = str(uuid.uuid4()); node = uri("assertion", ident)
    g.add((node, RDF.type, EX.SemanticAssertion)); g.add((node, EX.subject, uri("unit", subject_id)))
    g.add((node, EX.predicate, Literal(predicate))); g.add((node, EX.object, uri("unit", object_id)))
    g.add((node, EX.status, Literal(status))); g.add((node, EX.createdAt, Literal(now(), datatype=XSD.dateTime)))
    if statement: g.add((node, EX.statement, Literal(statement)))
    if source_id: g.add((node, EX.source, uri("source", source_id)))
    if chunk_id: g.add((node, EX.chunk, uri("chunk", chunk_id)))
    return ident


def add_relation(left, right, rel):
    source_id, chunk_id = "seed-source", "seed-chunk"
    if (uri("source", source_id), RDF.type, EX.SourceEvidence) not in g:
        g.add((uri("source", source_id), RDF.type, EX.SourceEvidence))
        g.add((uri("source", source_id), RDFS.label, Literal("Демонстрационные материалы проекта")))
        g.add((uri("source", source_id), EX.sourceType, Literal("демонстрация")))
        g.add((uri("chunk", chunk_id), RDF.type, EX.SemanticChunk))
        g.add((uri("chunk", chunk_id), EX.text, Literal("Иллюстративные сведения для демонстрации интерфейса; требуют замены на проверенные источники.")))
    add_assertion(left, rel, right, source_id, chunk_id, statement=f"{rel.replace('_', ' ')}")
    g.add((uri("unit", left), EX.relatedTo, uri("unit", right)))


def save():
    graph_url = FUSEKI_DATA_URL + "?" + urllib.parse.urlencode({"graph": FUSEKI_GRAPH_URI})
    payload = g.serialize(format="turtle").encode("utf-8")
    fuseki_request(graph_url, "PUT", payload, "text/turtle; charset=utf-8", "text/plain")


def load_remote_graph():
    query = f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{ ?s ?p ?o }} }}"
    body = urllib.parse.urlencode({"query": query}).encode("utf-8")
    raw = fuseki_request(FUSEKI_QUERY_URL, "POST", body, "application/x-www-form-urlencoded; charset=utf-8", "text/turtle")
    if raw.strip():
        g.parse(data=raw.decode("utf-8"), format="turtle")


def init_graph():
    last_error = None
    for _ in range(45):
        try:
            load_remote_graph()
            vector_status["fuseki"] = "ready"
            break
        except Exception as exc:
            last_error = exc
            time.sleep(2)
    else:
        raise RuntimeError(f"Fuseki did not become ready: {last_error}")
    if len(g):
        return
    if LEGACY_GRAPH_PATH.exists() and LEGACY_GRAPH_PATH.stat().st_size:
        g.parse(LEGACY_GRAPH_PATH, format="turtle")
        if len(g):
            save()
            return
    for cls in (EX.SemanticUnit, EX.SemanticAssertion, EX.SemanticChunk, EX.SourceEvidence, EX.KnowledgeVersion, EX.SemanticRelation):
        g.add((cls, RDF.type, RDFS.Class))
    for prop in (EX.hasAspect, EX.relatedTo, EX.supports, EX.contradicts, EX.refines, EX.hasEvidence, EX.hasChunk):
        g.add((prop, RDF.type, RDF.Property))
    add_unit("Тревога", "Состояние", "Состояние ожидания возможной угрозы или трудности. Само по себе не является диагнозом.", "Определение", "seed-anxiety")
    add_unit("Учебная перегрузка", "Ситуация", "Высокая нагрузка может затруднять отдых, концентрацию и планирование.", "Контекст", "seed-load")
    add_unit("Короткая пауза и дыхание", "Способ поддержки", "Попробуйте на минуту остановиться, почувствовать опору под ногами и сделать несколько спокойных выдохов. Выберите то, что комфортно.", "Поддержка", "seed-pause")
    add_unit("Обращение к психологу", "Ресурс", "Разговор со специалистом может помочь разобраться в ситуации и подобрать подходящую поддержку.", "Поддержка", "seed-specialist")
    add_relation("seed-anxiety", "seed-load", "может_усиливаться_в_контексте")
    add_relation("seed-anxiety", "seed-pause", "возможный_способ_поддержки")
    add_relation("seed-anxiety", "seed-specialist", "ресурс_помощи")
    save()


def validate_graph():
    shapes = Graph(); shapes.parse(str(SHAPES_PATH), format="turtle")
    conforms, report_graph, report_text = shacl_validate(g, shacl_graph=shapes, inference="rdfs", abort_on_first=False)
    return conforms, report_text


def database_connection(retries=1):
    error = None
    for _ in range(retries):
        try:
            conn = psycopg.connect(DATABASE_URL, connect_timeout=3)
            has_vector = conn.execute("SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname='vector')").fetchone()[0]
            if has_vector:
                register_vector(conn)
            return conn
        except Exception as exc:
            error = exc
            time.sleep(2)
    raise error


def init_database():
    if SERVICE_NAME == "knowledge":
        vector_status["database"] = "delegated-to-search"
        return
    with database_connection(30) as conn:
        if SERVICE_NAME == "identity":
            conn.execute("CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, display_name TEXT NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','moderator')), created_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        elif SERVICE_NAME == "dialogue":
            conn.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
            conn.execute("CREATE TABLE IF NOT EXISTS conversation_messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE, role TEXT NOT NULL CHECK (role IN ('user','assistant')), content TEXT NOT NULL, context JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT now())")
            conn.execute("CREATE INDEX IF NOT EXISTS conversations_user_updated_idx ON conversations (user_id, updated_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS conversation_messages_order_idx ON conversation_messages (conversation_id, created_at)")
        elif SERVICE_NAME == "search":
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            register_vector(conn)
            conn.execute(f"CREATE TABLE IF NOT EXISTS semantic_chunks (chunk_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, content TEXT NOT NULL, embedding vector({EMBED_DIM}) NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        conn.commit()
    vector_status["database"] = "ready"
    if SERVICE_NAME == "identity":
        seed_moderator()


def password_digest(password: str, salt: Optional[bytes] = None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=64)
    return f"{salt.hex()}${digest.hex()}"


def password_matches(password: str, stored: str):
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def seed_moderator():
    email = os.getenv("MODERATOR_EMAIL", "").strip().lower()
    password = os.getenv("MODERATOR_PASSWORD", "")
    if not email or not password:
        return
    with database_connection() as conn:
        found = conn.execute("SELECT id FROM users WHERE email=%s", (email,)).fetchone()
        if found:
            conn.execute("UPDATE users SET role='moderator' WHERE email=%s", (email,))
        else:
            conn.execute("INSERT INTO users (id,email,display_name,password_hash,role) VALUES (%s,%s,%s,%s,'moderator') ON CONFLICT (email) DO NOTHING",
                         (str(uuid.uuid4()), email, "Модератор", password_digest(password)))
        conn.commit()


def session_serializer():
    return URLSafeTimedSerializer(SESSION_SECRET, salt="opora-auth-v1")


def public_user(row):
    return {"id": row[0], "email": row[1], "display_name": row[2], "role": row[3]}


def user_from_session(token: str):
    if not token:
        raise HTTPException(401, "Войдите в аккаунт")
    try:
        payload = session_serializer().loads(token, max_age=SESSION_MAX_AGE)
    except BadSignature:
        raise HTTPException(401, "Сессия истекла или недействительна")
    with database_connection() as conn:
        row = conn.execute("SELECT id,email,display_name,role FROM users WHERE id=%s", (payload.get("uid"),)).fetchone()
    if not row:
        raise HTTPException(401, "Аккаунт не найден")
    return public_user(row)


def current_user(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if SERVICE_NAME == "identity":
        return user_from_session(token)
    if not token:
        raise HTTPException(401, "Войдите в аккаунт")
    body = json.dumps({"session_token": token}).encode("utf-8")
    req = urllib.request.Request(
        IDENTITY_SERVICE_URL + "/internal/authenticate", data=body,
        headers={"Content-Type": "application/json", "X-Service-Token": SERVICE_TOKEN}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.loads(response.read()).get("user")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(exc.code, "Сессия истекла или недействительна")
        raise HTTPException(503, "Сервис авторизации временно недоступен") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(503, "Сервис авторизации временно недоступен") from exc


def moderator_user(user=Depends(current_user)):
    if user["role"] != "moderator":
        raise HTTPException(403, "Эта страница доступна только модератору")
    return user


def init_minio():
    global minio_client
    minio_client = Minio(MINIO_ENDPOINT, access_key=os.getenv("MINIO_ACCESS_KEY", "opora"),
                         secret_key=os.getenv("MINIO_SECRET_KEY", "opora-local-secret"),
                         secure=os.getenv("MINIO_SECURE", "false").lower() == "true")
    last_error = None
    for _ in range(30):
        try:
            if not minio_client.bucket_exists(MINIO_BUCKET):
                minio_client.make_bucket(MINIO_BUCKET)
            vector_status["minio"] = "ready"
            return
        except Exception as exc:
            last_error = exc
            time.sleep(2)
    raise RuntimeError(f"MinIO is not ready: {last_error}")


@asynccontextmanager
async def lifespan(_app):
    global llm_client
    init_database()
    if SERVICE_NAME == "knowledge":
        init_minio()
        init_graph()
    elif SERVICE_NAME == "search":
        wait_for_graph_store()
    if OPENAI_KEY:
        llm_client = OpenAI(api_key=OPENAI_KEY, base_url=OPENAI_BASE_URL, timeout=35)
        vector_status["embeddings"] = f"{EMBED_MODEL}" if EMBEDDINGS_ENABLED else "local-hash"
    yield


def wait_for_graph_store():
    last_error = None
    for _ in range(45):
        try:
            sparql_select(f"SELECT ?s WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{ ?s ?p ?o }} }} LIMIT 1")
            vector_status["fuseki"] = "ready"
            return
        except Exception as exc:
            last_error = exc
            time.sleep(2)
    raise RuntimeError(f"Fuseki did not become ready: {last_error}")


app = FastAPI(title=f"Опора · {SERVICE_NAME.title()} API", version="0.3.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


class ServiceBoundaryMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self.allowed = {
            "identity": ("/api/auth", "/internal/authenticate"),
            "dialogue": ("/api/chat", "/api/conversations"),
            "search": ("/api/knowledge/search", "/api/knowledge/graph", "/internal/search/context", "/internal/search/index"),
            "knowledge": ("/api/knowledge/ingest", "/api/knowledge/upload", "/api/knowledge/export.ttl", "/api/admin"),
        }.get(SERVICE_NAME, ())

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path in ("/api/health", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"):
            return await call_next(request)
        if any(path == prefix or path.startswith(prefix + "/") for prefix in self.allowed):
            return await call_next(request)
        return JSONResponse({"detail": f"Endpoint is not served by {SERVICE_NAME} service"}, status_code=404)


app.add_middleware(ServiceBoundaryMiddleware)


class ChatInput(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: Optional[str] = None


class RegisterInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=10, max_length=256)
    display_name: str = Field(min_length=1, max_length=80)


class LoginInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class InternalAuthInput(BaseModel):
    session_token: str


class SearchContextInput(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    limit: int = Field(default=8, ge=1, le=20)
    depth: int = Field(default=2, ge=0, le=4)


class ChunkIndexItem(BaseModel):
    chunk_id: str = Field(min_length=1, max_length=128)
    source_id: str = Field(min_length=1, max_length=512)
    content: str = Field(min_length=1, max_length=100000)


class ChunkIndexInput(BaseModel):
    chunks: list[ChunkIndexItem] = Field(min_length=1, max_length=500)


class ConversationInput(BaseModel):
    title: str = Field(default="Новый разговор", min_length=1, max_length=120)


class IngestInput(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    text: str = Field(min_length=10, max_length=100000)
    author: Optional[str] = None
    published_at: Optional[str] = None


class ReviewInput(BaseModel):
    action: str
    note: Optional[str] = None


class UnitCreateInput(BaseModel):
    label: str = Field(min_length=1, max_length=160)
    unit_type: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=4000)
    aspect: str = Field(min_length=1, max_length=100)
    source_title: str = Field(min_length=1, max_length=240)
    source_excerpt: str = Field(min_length=10, max_length=5000)


class UnitUpdateInput(BaseModel):
    label: str = Field(min_length=1, max_length=160)
    unit_type: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=4000)
    aspect: str = Field(min_length=1, max_length=100)
    change_reason: str = Field(min_length=5, max_length=1000)


class RelationCreateInput(BaseModel):
    subject_id: str
    predicate: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    object_id: str
    statement: str = Field(min_length=1, max_length=2000)
    source_title: str = Field(min_length=1, max_length=240)
    source_excerpt: str = Field(min_length=10, max_length=5000)


def create_provenance(source_title: str, excerpt: str, author: str = "Модератор"):
    source_id, chunk_id = str(uuid.uuid4()), str(uuid.uuid4())
    source, chunk = uri("source", source_id), uri("chunk", chunk_id)
    g.add((source, RDF.type, EX.SourceEvidence)); g.add((source, RDFS.label, Literal(source_title)))
    g.add((source, EX.author, Literal(author))); g.add((source, EX.sourceType, Literal("moderator-curated")))
    g.add((source, EX.receivedAt, Literal(now(), datatype=XSD.dateTime)))
    g.add((chunk, RDF.type, EX.SemanticChunk)); g.add((chunk, EX.text, Literal(excerpt)))
    g.add((chunk, EX.parentSource, source)); g.add((chunk, EX.status, Literal("reviewed")))
    return source_id, chunk_id


@app.post("/api/auth/register", status_code=201)
def register(payload: RegisterInput, response: Response):
    email = payload.email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Введите корректный email")
    ident = str(uuid.uuid4())
    try:
        with database_connection() as conn:
            conn.execute("INSERT INTO users (id,email,display_name,password_hash) VALUES (%s,%s,%s,%s)",
                         (ident, email, payload.display_name.strip(), password_digest(payload.password)))
            conn.commit()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "Аккаунт с таким email уже существует")
    user = {"id": ident, "email": email, "display_name": payload.display_name.strip(), "role": "user"}
    response.set_cookie(SESSION_COOKIE, session_serializer().dumps({"uid": ident}), max_age=SESSION_MAX_AGE,
                        httponly=True, secure=os.getenv("COOKIE_SECURE", "false").lower() == "true", samesite="lax", path="/")
    return {"user": user}


@app.post("/api/auth/login")
def login(payload: LoginInput, response: Response):
    email = payload.email.strip().lower()
    with database_connection() as conn:
        row = conn.execute("SELECT id,email,display_name,role,password_hash FROM users WHERE email=%s", (email,)).fetchone()
    if not row or not password_matches(payload.password, row[4]):
        raise HTTPException(401, "Неверный email или пароль")
    response.set_cookie(SESSION_COOKIE, session_serializer().dumps({"uid": row[0]}), max_age=SESSION_MAX_AGE,
                        httponly=True, secure=os.getenv("COOKIE_SECURE", "false").lower() == "true", samesite="lax", path="/")
    return {"user": public_user(row)}


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(user=Depends(current_user)):
    return {"user": user}


@app.post("/internal/authenticate")
def internal_authenticate(payload: InternalAuthInput, request: Request):
    supplied = request.headers.get("X-Service-Token", "")
    if not hmac.compare_digest(supplied, SERVICE_TOKEN):
        raise HTTPException(403, "Недействительный токен сервиса")
    return {"user": user_from_session(payload.session_token)}


@app.post("/api/conversations", status_code=201)
def create_conversation(payload: ConversationInput, user=Depends(current_user)):
    ident = str(uuid.uuid4())
    with database_connection() as conn:
        conn.execute("INSERT INTO conversations (id,user_id,title) VALUES (%s,%s,%s)",
                     (ident, user["id"], payload.title.strip()))
        conn.commit()
    return {"id": ident, "title": payload.title.strip()}


@app.get("/api/conversations")
def list_conversations(user=Depends(current_user)):
    with database_connection() as conn:
        rows = conn.execute("SELECT c.id,c.title,c.created_at,c.updated_at,COUNT(m.id) FROM conversations c LEFT JOIN conversation_messages m ON m.conversation_id=c.id WHERE c.user_id=%s GROUP BY c.id ORDER BY c.updated_at DESC LIMIT 100",
                            (user["id"],)).fetchall()
    return {"conversations": [{"id": r[0], "title": r[1], "created_at": r[2].isoformat(), "updated_at": r[3].isoformat(), "message_count": r[4]} for r in rows]}


@app.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: str, user=Depends(current_user)):
    with database_connection() as conn:
        row = conn.execute("SELECT id,title,created_at,updated_at FROM conversations WHERE id=%s AND user_id=%s",
                           (conversation_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Диалог не найден")
        messages = conn.execute("SELECT id,role,content,context,created_at FROM conversation_messages WHERE conversation_id=%s ORDER BY created_at,id",
                                (conversation_id,)).fetchall()
    return {"id": row[0], "title": row[1], "created_at": row[2].isoformat(), "updated_at": row[3].isoformat(),
            "messages": [{"id": m[0], "role": m[1], "content": m[2], "context": m[3] or {}, "created_at": m[4].isoformat()} for m in messages]}


@app.delete("/api/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: str, user=Depends(current_user)):
    with database_connection() as conn:
        cur = conn.execute("DELETE FROM conversations WHERE id=%s AND user_id=%s", (conversation_id, user["id"]))
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Диалог не найден")
    return Response(status_code=204)


def hashed_embedding(value: str):
    # Offline fallback keeps the vector pipeline usable before an embedding API key is configured.
    vec = [0.0] * EMBED_DIM
    terms = re.findall(r"[\w-]+", value.lower())
    terms += [value.lower()[i:i + 3] for i in range(max(0, len(value) - 2))]
    for term in terms:
        digest = hashlib.blake2b(term.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "little") % EMBED_DIM
        vec[index] += 1.0 if digest[4] % 2 else -1.0
    norm = sum(x * x for x in vec) ** 0.5 or 1.0
    return [x / norm for x in vec]


def embed(value: str):
    if llm_client is None or not EMBEDDINGS_ENABLED:
        return hashed_embedding(value)
    try:
        response = llm_client.embeddings.create(model=EMBED_MODEL, input=value, dimensions=EMBED_DIM)
        vector = response.data[0].embedding
        if len(vector) != EMBED_DIM:
            raise ValueError(f"Embedding dimension is {len(vector)}; configured {EMBED_DIM}")
        return vector
    except Exception:
        vector_status["embeddings"] = "local-hash-fallback"
        return hashed_embedding(value)


def index_chunks(chunks):
    if SERVICE_NAME != "search":
        indexed = 0
        for offset in range(0, len(chunks), 500):
            batch = chunks[offset:offset + 500]
            body = json.dumps({"chunks": batch}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(SEARCH_SERVICE_URL + "/internal/search/index", data=body,
                                         headers={"Content-Type": "application/json", "X-Service-Token": SERVICE_TOKEN}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=60) as response:
                    result = json.loads(response.read().decode("utf-8"))
                if result.get("indexed") != len(batch):
                    raise RuntimeError("Search вернул неполный результат индексации")
                indexed += result["indexed"]
            except urllib.error.HTTPError as exc:
                raise HTTPException(503, f"Search отклонил индексацию chunks: HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                raise HTTPException(503, f"Search не выполнил индексацию chunks: {exc}") from exc
        return {"indexed": indexed}
    prepared = [(item["chunk_id"], item["source_id"], item["content"], embed(item["content"])) for item in chunks]
    with database_connection() as conn:
        conn.executemany("INSERT INTO semantic_chunks (chunk_id, source_id, content, embedding) VALUES (%s, %s, %s, %s) ON CONFLICT (chunk_id) DO UPDATE SET source_id=EXCLUDED.source_id, content=EXCLUDED.content, embedding=EXCLUDED.embedding",
                         prepared)
        conn.commit()
    return {"indexed": len(prepared)}


def vector_matches(query: str, limit=6):
    try:
        query_vector = embed(query)
        with database_connection() as conn:
            rows = conn.execute("SELECT chunk_id, source_id, content, 1 - (embedding <=> %s) AS similarity FROM semantic_chunks ORDER BY embedding <=> %s LIMIT %s",
                                (query_vector, query_vector, limit)).fetchall()
        return [{"chunk_id": r[0], "source_id": r[1], "text": r[2], "similarity": float(r[3])} for r in rows]
    except Exception:
        return []


def search_context(query: str, limit=8, depth=2):
    terms = [t.lower() for t in re.findall(r"[\w-]+", query) if len(t) > 2]
    all_unit_list = units()
    all_units = {u["id"]: u for u in all_unit_list}
    ranked = []
    for unit in all_unit_list:
        hay = " ".join((unit["label"], unit["description"], unit["aspect"], unit["type"])).lower()
        score = sum(2 if t in unit["label"].lower() else 1 for t in terms if t in hay)
        if score:
            ranked.append((score, unit))
    ranked.sort(key=lambda x: x[0], reverse=True)
    roots = [u for _, u in ranked[:min(limit, 4)]]
    matched_assertions = []
    for assertion in assertions("confirmed"):
        assertion_text = " ".join((assertion["statement"], assertion["predicate"],
            assertion["subject_label"], assertion["object_label"], assertion["chunk"])).lower()
        assertion_score = sum(1 for term in terms if term in assertion_text)
        if assertion_score:
            matched_assertions.append(assertion)
            for unit_id in (assertion["subject"], assertion["object"]):
                candidate = all_units.get(unit_id)
                if candidate and all(existing["id"] != unit_id for existing in roots):
                    roots.append(candidate)
    vector_hits = vector_matches(query)
    hit_ids = {h["chunk_id"] for h in vector_hits}
    # Assertions attached to semantically matched chunks can provide graph entry points.
    chunk_edges = assertions_for_chunks(hit_ids)
    for assertion in chunk_edges:
        for uid in (assertion["subject"], assertion["object"]):
            match = all_units.get(uid)
            if match and all(u["id"] != uid for u in roots):
                roots.append(match)

    selected_ids = {u["id"] for u in roots}
    relevant_by_id = {edge["id"]: edge for edge in matched_assertions + chunk_edges}
    paths = []
    frontier = [(u["id"], [u["id"]], []) for u in roots]
    visited_depth = {u["id"]: 0 for u in roots}
    for level in range(max(0, min(depth, 4))):
        current_ids = [entry[0] for entry in frontier]
        frontier_edges = graph_edges_for_nodes(current_ids)
        next_frontier = []
        for current, node_path, edge_path in frontier:
            for edge in frontier_edges:
                left, right = edge["subject"], edge["object"]
                if not left or not right or current not in (left, right):
                    continue
                other = right if current == left else left
                relevant_by_id[edge["id"]] = edge
                if other not in all_units:
                    continue
                selected_ids.add(other)
                new_nodes = node_path + [other]
                new_edges = edge_path + [edge["id"]]
                if other not in node_path:
                    paths.append({"nodes": new_nodes, "edges": new_edges})
                    if visited_depth.get(other, 99) > level + 1:
                        visited_depth[other] = level + 1
                        next_frontier.append((other, new_nodes, new_edges))
        frontier = next_frontier
        if not frontier:
            break

    # Retrieve source-backed descriptive assertions connected to each selected node.
    for edge in graph_edges_for_nodes(selected_ids):
        if edge["source_id"] and edge["chunk_id"]:
            relevant_by_id[edge["id"]] = edge
    selected = [all_units[i] for i in selected_ids if i in all_units]
    relevant = list(relevant_by_id.values())
    sources = []
    seen_sources = set()
    for edge in relevant:
        sid = edge["source_id"]
        if sid and sid not in seen_sources:
            seen_sources.add(sid)
            sources.append({"id": sid, "title": edge["source"] or "Источник без названия",
                            "excerpt": edge["chunk"][:700], "assertion_ids": [edge["id"]]})
        elif sid:
            for source in sources:
                if source["id"] == sid:
                    source["assertion_ids"].append(edge["id"])
                    break
    subgraph = {"nodes": selected, "edges": relevant, "paths": paths, "depth": depth, "sources": sources}
    return selected, relevant, vector_hits, subgraph


def extract_document(filename: str, raw: bytes):
    suffix = Path(filename).suffix.lower()
    parts = []
    if suffix == ".pdf":
        doc = fitz.open(stream=raw, filetype="pdf")
        for page_no, page in enumerate(doc, 1):
            content = page.get_text("text")
            for block in re.split(r"\n\s*\n", content):
                if block.strip():
                    parts.append((block.strip(), f"Страница {page_no}"))
    elif suffix == ".docx":
        doc = Document(BytesIO(raw)); section = "Документ"
        for paragraph in doc.paragraphs:
            content = paragraph.text.strip()
            if not content:
                continue
            style = paragraph.style.name if paragraph.style else ""
            if style.lower().startswith("heading"):
                section = content
            else:
                parts.append((content, section))
        for table_no, table in enumerate(doc.tables, 1):
            for row in table.rows:
                content = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                if content:
                    parts.append((content, f"Таблица {table_no}"))
    elif suffix in (".txt", ".md"):
        content = raw.decode("utf-8-sig", errors="replace")
        section = "Документ"
        for paragraph in re.split(r"\n\s*\n", content):
            paragraph = paragraph.strip()
            if not paragraph:
                continue
            if paragraph.startswith("#"):
                section = paragraph.lstrip("# ")[:200]
            else:
                parts.append((paragraph, section))
    else:
        raise HTTPException(415, "Поддерживаются PDF, DOCX, TXT и MD")
    return parts


def store_document(title: str, filename: str, raw: bytes, parts, author=None, published_at=None):
    source_id = str(uuid.uuid4()); source = uri("source", source_id)
    key = f"{source_id}/{Path(filename).name}"
    minio_client.put_object(MINIO_BUCKET, key, BytesIO(raw), len(raw), content_type="application/octet-stream")
    g.add((source, RDF.type, EX.SourceEvidence)); g.add((source, RDFS.label, Literal(title)))
    g.add((source, EX.author, Literal(author or "Не указан"))); g.add((source, EX.sourceType, Literal(Path(filename).suffix.lower().lstrip("."))))
    g.add((source, EX.receivedAt, Literal(now(), datatype=XSD.dateTime))); g.add((source, EX.objectKey, Literal(key)))
    g.add((source, EX.fileName, Literal(Path(filename).name)))
    if published_at:
        g.add((source, EX.publishedAt, Literal(published_at)))
    candidates = []; chunk_ids = []
    for paragraph, section in parts:
        if len(paragraph) < 30:
            continue
        cid = str(uuid.uuid4()); chunk = uri("chunk", cid); chunk_ids.append((cid, paragraph))
        g.add((chunk, RDF.type, EX.SemanticChunk)); g.add((chunk, EX.text, Literal(paragraph)))
        g.add((chunk, EX.parentSource, source)); g.add((chunk, EX.documentSection, Literal(section)))
        g.add((chunk, EX.status, Literal("processed")))
        first = re.split(r"(?<=[.!?])\s+", paragraph)[0][:500]
        aid = str(uuid.uuid4()); assertion = uri("assertion", aid)
        g.add((assertion, RDF.type, EX.SemanticAssertion)); g.add((assertion, EX.statement, Literal(first)))
        g.add((assertion, EX.status, Literal("candidate"))); g.add((assertion, EX.source, source)); g.add((assertion, EX.chunk, chunk))
        g.add((assertion, EX.createdAt, Literal(now(), datatype=XSD.dateTime)))
        g.add((assertion, EX.extractionMethod, Literal("heuristic: first sentence per structural paragraph")))
        candidates.append({"id": aid, "text": first, "chunk_id": cid, "section": section})
    conforms, report = validate_graph()
    if not conforms:
        raise HTTPException(422, f"SHACL не пропустил документ: {report[:1600]}")
    save()
    index_result = index_chunks([{"chunk_id": cid, "source_id": source_id, "content": paragraph} for cid, paragraph in chunk_ids]) if chunk_ids else {"indexed": 0}
    return {"source_id": source_id, "object_key": key, "title": title, "chunks": len(chunk_ids), "candidates": candidates,
            "status": "awaiting_review", "shacl": {"conforms": True, "report": "SHACL validation passed"},
            "vector_index": "indexed" if index_result["indexed"] == len(chunk_ids) else "unavailable"}


@app.get("/api/health")
def health():
    unit_count = len(units()) if SERVICE_NAME in ("search", "knowledge") else None
    services = {SERVICE_NAME: "ok"}
    if SERVICE_NAME == "knowledge":
        for name, base_url in (("identity", IDENTITY_SERVICE_URL), ("dialogue", DIALOGUE_SERVICE_URL), ("search", SEARCH_SERVICE_URL)):
            try:
                req = urllib.request.Request(base_url + "/api/health", method="GET")
                with urllib.request.urlopen(req, timeout=1.5) as response:
                    payload = json.loads(response.read())
                    services[name] = payload.get("status", "unknown") if response.status == 200 else "unavailable"
            except Exception:
                services[name] = "unavailable"
    return {"status": "ok", "service": f"opora-{SERVICE_NAME}", "units": unit_count,
            "dependencies": vector_status, "services": services,
            "llm": "configured" if llm_client else "not_configured",
            "llm_model": CHAT_MODEL if llm_client else None,
            "generation": {"temperature": CHAT_TEMPERATURE, "max_tokens": CHAT_MAX_TOKENS}}


@app.get("/api/knowledge/search")
def knowledge_search(q: str, limit: int = 8, depth: int = 2):
    found, rels, hits, subgraph = search_context(q, max(1, min(limit, 20)), max(0, min(depth, 4)))
    return {"query": q, "units": found, "assertions": rels, "vector_matches": hits,
            "ontology_schema": ontology_schema(), "context_subgraph": subgraph, "sources": subgraph["sources"],
            "source_policy": "Показаны только подтверждённые утверждения; происхождение хранится у каждого утверждения."}


@app.post("/internal/search/context")
def internal_search_context(payload: SearchContextInput, request: Request):
    supplied = request.headers.get("X-Service-Token", "")
    if not hmac.compare_digest(supplied, SERVICE_TOKEN):
        raise HTTPException(403, "Недействительный токен сервиса")
    found, rels, hits, subgraph = search_context(payload.query, payload.limit, payload.depth)
    return {"units": found, "assertions": rels, "vector_matches": hits,
            "ontology_schema": ontology_schema(), "context_subgraph": subgraph, "sources": subgraph["sources"]}


@app.post("/internal/search/index")
def internal_search_index(payload: ChunkIndexInput, request: Request):
    supplied = request.headers.get("X-Service-Token", "")
    if not hmac.compare_digest(supplied, SERVICE_TOKEN):
        raise HTTPException(403, "Недействительный токен сервиса")
    if SERVICE_NAME != "search":
        raise HTTPException(404, "Только Search индексирует chunks")
    return index_chunks([chunk.model_dump() for chunk in payload.chunks])


@app.get("/api/knowledge/graph/{unit_id}")
def knowledge_graph(unit_id: str):
    items = units(); lookup = {u["id"]: u for u in items}
    if unit_id not in lookup:
        raise HTTPException(404, "Понятие не найдено")
    rels = graph_edges_for_nodes([unit_id])
    ids = {unit_id}
    for a in rels:
        ids.update((a["subject"], a["object"]))
    return {"units": [lookup[i] for i in ids if i in lookup], "assertions": rels}


@app.get("/api/knowledge/export.ttl")
def export_ttl():
    from fastapi.responses import Response
    return Response(g.serialize(format="turtle"), media_type="text/turtle; charset=utf-8")


def request_search_context(query: str, depth: int = 2):
    body = json.dumps({"query": query, "limit": 8, "depth": depth}).encode("utf-8")
    req = urllib.request.Request(
        SEARCH_SERVICE_URL + "/internal/search/context", data=body,
        headers={"Content-Type": "application/json", "X-Service-Token": SERVICE_TOKEN}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(503, "Сервис поиска временно недоступен. Повторите запрос позже.") from exc
    except urllib.error.HTTPError as exc:
        raise HTTPException(503, "Сервис поиска не смог построить контекст ответа.") from exc


@app.post("/api/chat")
def chat(payload: ChatInput, user=Depends(current_user)):
    message = payload.message.strip(); low = message.lower()
    conversation_id = payload.conversation_id or str(uuid.uuid4())
    with database_connection() as conn:
        if payload.conversation_id:
            owner = conn.execute("SELECT 1 FROM conversations WHERE id=%s AND user_id=%s", (conversation_id, user["id"])).fetchone()
            if not owner:
                raise HTTPException(404, "Диалог не найден")
        else:
            title = re.sub(r"\s+", " ", message)[:90] or "Новый разговор"
            conn.execute("INSERT INTO conversations (id,user_id,title) VALUES (%s,%s,%s)", (conversation_id, user["id"], title))
            conn.commit()
        prior_rows = conn.execute("SELECT role,content FROM conversation_messages WHERE conversation_id=%s ORDER BY created_at DESC,id DESC LIMIT 8",
                                  (conversation_id,)).fetchall()
    history = list(reversed(prior_rows))
    urgent = any(x in low for x in ("покончить с собой", "убить себя", "не хочу жить", "суицид", "самоубийств", "причинить себе вред"))
    search_result = ({"units": [], "assertions": [], "vector_matches": [],
                      "context_subgraph": {"nodes": [], "edges": [], "paths": [], "sources": []}}
                     if urgent else request_search_context(message, depth=2))
    found = search_result.get("units", [])
    rels = search_result.get("assertions", [])
    hits = search_result.get("vector_matches", [])
    subgraph = search_result.get("context_subgraph", {"nodes": [], "edges": [], "paths": [], "sources": []})
    ontology = search_result.get("ontology_schema", [])
    llm_used = False
    llm_error = "skipped_for_safety" if urgent else None
    if urgent:
        answer = ("Мне жаль, что вам сейчас так тяжело. Если есть непосредственная опасность, пожалуйста, позвоните в местную экстренную службу (в России — 112) или обратитесь в ближайший пункт неотложной помощи. По возможности побудьте рядом с человеком, которому доверяете, и прямо скажите ему, что вам небезопасно оставаться одному. Я могу остаться с вами в разговоре, пока вы ищете живую помощь.")
    elif llm_client:
        evidence = {
            "ontology_schema": ontology,
            "nodes": [{"id": u["id"], "label": u["label"], "type": u["type"],
                       "aspect": u["aspect"], "description": u["description"]} for u in found],
            "confirmed_assertions": [{"id": a["id"], "subject": a["subject_label"],
                "predicate": a["predicate"], "object": a["object_label"], "statement": a["statement"],
                "source_id": a["source_id"], "source_title": a["source"], "excerpt": a["chunk"][:1800]}
                for a in rels if a["statement"] or a["chunk"]],
            "graph_paths": subgraph.get("paths", []),
            "sources": [{"id": source["id"], "title": source["title"], "excerpt": source["excerpt"][:1800]}
                        for source in subgraph.get("sources", [])],
        }
        system = (load_system_prompt() + "\n\n" +
                  "Дополнительные правила для этого запроса: используй переданную схему, подграф и provenance. "
                  "Отделяй факты из подтверждённых утверждений от эмпатической поддержки. "
                  "Не называй связь графа причинно-следственной, если это прямо не сказано в утверждении или источнике.")
        msgs = [{"role": "system", "content": system + "\nСхема и найденный подграф (JSON): " + json.dumps(evidence, ensure_ascii=False)}]
        for role, content in history:
            if role in ("user", "assistant") and content:
                msgs.append({"role": role, "content": str(content)[:2000]})
        msgs.append({"role": "user", "content": message})
        try:
            answer = llm_client.chat.completions.create(
                model=CHAT_MODEL, messages=msgs, temperature=CHAT_TEMPERATURE,
                max_tokens=CHAT_MAX_TOKENS).choices[0].message.content
            if answer and answer.strip():
                llm_used = True
            else:
                llm_error = "empty_response"
                answer = fallback_answer(found, rels)
        except Exception as exc:
            llm_error = type(exc).__name__
            LOGGER.warning("LLM request failed (%s)", llm_error)
            answer = fallback_answer(found, rels)
    else:
        llm_error = "not_configured"
        answer = fallback_answer(found, rels)
    context = {"units": found, "assertions": rels, "ontology_schema": ontology, "vector_matches": hits,
               "llm_used": llm_used, "llm_error": llm_error,
               "context_subgraph": subgraph, "sources": subgraph["sources"]}
    with database_connection() as conn:
        conn.execute("INSERT INTO conversation_messages (id,conversation_id,role,content) VALUES (%s,%s,'user',%s)",
                     (str(uuid.uuid4()), conversation_id, message))
        conn.execute("INSERT INTO conversation_messages (id,conversation_id,role,content,context) VALUES (%s,%s,'assistant',%s,%s)",
                     (str(uuid.uuid4()), conversation_id, answer, Jsonb(context)))
        conn.execute("UPDATE conversations SET updated_at=now() WHERE id=%s", (conversation_id,))
        conn.commit()
    return {"answer": answer, "conversation_id": conversation_id, "context": context,
            "urgent_support": urgent, "llm_used": llm_used, "llm_error": llm_error}


def fallback_answer(found, rels):
    if not found and not rels:
        return ("Спасибо, что рассказали. Я пока не нашёл в базе подтверждённый материал, который точно подходит к вашей ситуации, "
                "и не хочу придумывать факты. Но я могу выслушать и помочь разложить всё по шагам. "
                "Что сейчас беспокоит вас сильнее всего?")
    snippets = [f"{u['label']} — {u['description']}" for u in found[:3]]
    answer = "Спасибо, что рассказали. Из базы знаний нашлись такие материалы:\n\n" + "\n\n".join(snippets)
    standalone = [a["statement"] for a in rels if a["statement"] and not a["subject_label"]]
    if standalone:
        answer += "\n\nИз проверенных материалов: " + "; ".join(standalone[:2])
    if not rels:
        answer += "\n\nВ базе пока нет достаточно точной информации по этой теме."
    return answer + "\n\nЭто общая информационная поддержка, а не диагноз или замена консультации. Что в этой ситуации сейчас кажется самым трудным?"


@app.post("/api/knowledge/ingest", status_code=202)
def ingest(payload: IngestInput, user=Depends(moderator_user)):
    raw = payload.text.encode("utf-8")
    return store_document(payload.title, f"{payload.title}.txt", raw,
                          [(p.strip(), "Текст") for p in re.split(r"\n\s*\n", payload.text) if len(p.strip()) >= 30],
                          payload.author, payload.published_at)


@app.post("/api/knowledge/upload", status_code=202)
async def upload_document(file: UploadFile = File(...), title: Optional[str] = Form(None), author: Optional[str] = Form(None), published_at: Optional[str] = Form(None), user=Depends(moderator_user)):
    raw = await file.read()
    if not raw or len(raw) > 25 * 1024 * 1024:
        raise HTTPException(413, "Файл пустой или больше 25 МБ")
    filename = file.filename or "source.txt"
    parts = extract_document(filename, raw)
    if not parts:
        raise HTTPException(422, "Не удалось извлечь текст из документа")
    return store_document(title or Path(filename).stem, filename, raw, parts, author, published_at)


@app.get("/api/admin/candidates")
def get_candidates(user=Depends(moderator_user)):
    return {"candidates": assertions("candidate")}


@app.get("/api/admin/ontology")
def admin_ontology(user=Depends(moderator_user)):
    tbox_query = f"""PREFIX rdfs: <{RDFS}> PREFIX owl: <http://www.w3.org/2002/07/owl#>
    SELECT DISTINCT ?resource ?kind WHERE {{ GRAPH <{FUSEKI_GRAPH_URI}> {{
      {{ ?resource a rdfs:Class . BIND("class" AS ?kind) }} UNION
      {{ ?resource a owl:Class . BIND("owl-class" AS ?kind) }} UNION
      {{ ?resource a rdf:Property . BIND("property" AS ?kind) }}
    }} }} ORDER BY ?kind ?resource"""
    schema_rows = sparql_select("PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> " + tbox_query)
    confirmed = [a for a in assertions("confirmed") if a["subject"] and a["object"]]
    return {"units": units(), "relations": confirmed,
            "schema": [{"uri": binding_value(row, "resource"), "kind": binding_value(row, "kind")} for row in schema_rows]}


@app.post("/api/admin/ontology/units", status_code=201)
def create_ontology_unit(payload: UnitCreateInput, user=Depends(moderator_user)):
    with LOCK:
        unit_id = add_unit(payload.label.strip(), payload.unit_type.strip(), payload.description.strip(), payload.aspect.strip())
        source_id, chunk_id = create_provenance(payload.source_title.strip(), payload.source_excerpt.strip(), user["display_name"])
        assertion = uri("assertion", str(uuid.uuid4()))
        g.add((assertion, RDF.type, EX.SemanticAssertion)); g.add((assertion, EX.subject, uri("unit", unit_id)))
        g.add((assertion, EX.statement, Literal(payload.description.strip()))); g.add((assertion, EX.status, Literal("confirmed")))
        g.add((assertion, EX.source, uri("source", source_id))); g.add((assertion, EX.chunk, uri("chunk", chunk_id)))
        g.add((assertion, EX.createdAt, Literal(now(), datatype=XSD.dateTime)))
        conforms, report = validate_graph()
        if not conforms:
            raise HTTPException(422, f"SHACL: {report[:1200]}")
        save()
    return {"id": unit_id, "label": payload.label, "status": "created", "source_id": source_id}


@app.put("/api/admin/ontology/units/{unit_id}")
def update_ontology_unit(unit_id: str, payload: UnitUpdateInput, user=Depends(moderator_user)):
    node = uri("unit", unit_id)
    if (node, RDF.type, EX.SemanticUnit) not in g:
        raise HTTPException(404, "Понятие не найдено")
    with LOCK:
        old_values = {"label": text(g.value(node, RDFS.label)), "type": text(g.value(node, EX.unitType)),
                      "description": text(g.value(node, EX.description)), "aspect": text(g.value(node, EX.aspectType))}
        new_values = {"label": payload.label.strip(), "type": payload.unit_type.strip(),
                      "description": payload.description.strip(), "aspect": payload.aspect.strip()}
        version = uri("version", str(uuid.uuid4()))
        g.add((version, RDF.type, EX.KnowledgeVersion)); g.add((version, EX.entity, node))
        g.add((version, EX.previousValue, Literal(json.dumps(old_values, ensure_ascii=False))))
        g.add((version, EX.newValue, Literal(json.dumps(new_values, ensure_ascii=False))))
        g.add((version, EX.reviewNote, Literal(payload.change_reason.strip())))
        g.add((version, EX.changedAt, Literal(now(), datatype=XSD.dateTime)))
        g.set((node, RDFS.label, Literal(new_values["label"])))
        g.set((node, EX.unitType, Literal(new_values["type"])))
        g.set((node, EX.description, Literal(new_values["description"])))
        g.set((node, EX.aspectType, Literal(new_values["aspect"])))
        conforms, report = validate_graph()
        if not conforms:
            raise HTTPException(422, f"SHACL: {report[:1200]}")
        save()
    return {"id": unit_id, "status": "updated", "previous": old_values, "current": new_values}


@app.post("/api/admin/ontology/relations", status_code=201)
def create_ontology_relation(payload: RelationCreateInput, user=Depends(moderator_user)):
    subject, obj = uri("unit", payload.subject_id), uri("unit", payload.object_id)
    if (subject, RDF.type, EX.SemanticUnit) not in g or (obj, RDF.type, EX.SemanticUnit) not in g:
        raise HTTPException(404, "Выберите существующие понятия")
    with LOCK:
        source_id, chunk_id = create_provenance(payload.source_title.strip(), payload.source_excerpt.strip(), user["display_name"])
        assertion_id = add_assertion(payload.subject_id, payload.predicate.strip(), payload.object_id,
                                     source_id, chunk_id, "confirmed", payload.statement.strip())
        relation_property = EX[payload.predicate.strip()]
        g.add((relation_property, RDF.type, RDF.Property))
        g.add((subject, relation_property, obj))
        conforms, report = validate_graph()
        if not conforms:
            raise HTTPException(422, f"SHACL: {report[:1200]}")
        save()
    return {"assertion_id": assertion_id, "status": "created", "source_id": source_id}


@app.post("/api/admin/candidates/{ident}/review")
def review_candidate(ident: str, payload: ReviewInput, user=Depends(moderator_user)):
    if payload.action not in ("approve", "reject"):
        raise HTTPException(400, "action: approve или reject")
    node = uri("assertion", ident)
    if (node, RDF.type, EX.SemanticAssertion) not in g:
        raise HTTPException(404, "Кандидат не найден")
    if text(g.value(node, EX.status)) != "candidate":
        raise HTTPException(409, "Кандидат уже рассмотрен")
    previous = text(g.value(node, EX.status)); new_status = "confirmed" if payload.action == "approve" else "rejected"
    g.set((node, EX.status, Literal(new_status)))
    version_id = str(uuid.uuid4()); version = uri("version", version_id)
    g.add((version, RDF.type, EX.KnowledgeVersion)); g.add((version, EX.entity, node))
    g.add((version, EX.previousStatus, Literal(previous))); g.add((version, EX.newStatus, Literal(new_status)))
    g.add((version, EX.changedAt, Literal(now(), datatype=XSD.dateTime))); g.add((version, EX.reviewNote, Literal(payload.note or "")))
    g.add((node, EX.reviewNote, Literal(payload.note or "")))
    if payload.action == "approve":
        statement = text(g.value(node, EX.statement))
        if statement:
            uid = add_unit(statement[:120], "Утверждение", statement, "Из источника", ident=f"reviewed-{ident}")
            g.add((node, EX.subject, uri("unit", uid)))
    conforms, report = validate_graph()
    if not conforms:
        raise HTTPException(422, f"SHACL не пропустил изменение: {report[:1600]}")
    save()
    return {"id": ident, "status": new_status, "version_id": version_id, "shacl": "conforms"}
