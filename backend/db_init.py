"""Create service-owned databases and idempotently migrate the legacy support DB."""
import os
import time

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb


ADMIN_URL = os.environ["DATABASE_ADMIN_URL"]
LEGACY_URL = os.environ.get("LEGACY_DATABASE_URL", ADMIN_URL)
EMBED_DIM = int(os.getenv("EMBEDDING_DIMENSIONS", "1536"))
SERVICES = {
    "identity": ("identity_app", os.environ["IDENTITY_DB_PASSWORD"]),
    "dialogue": ("dialogue_app", os.environ["DIALOGUE_DB_PASSWORD"]),
    "search": ("search_app", os.environ["SEARCH_DB_PASSWORD"]),
}


def admin_connect():
    last_error = None
    for _ in range(45):
        try:
            return psycopg.connect(ADMIN_URL, connect_timeout=3, autocommit=True)
        except psycopg.OperationalError as exc:
            last_error = exc
            time.sleep(2)
    raise RuntimeError(f"PostgreSQL is unavailable: {last_error}")


def provision_databases():
    with admin_connect() as conn:
        for database, (role, password) in SERVICES.items():
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
            if exists:
                conn.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)))
            else:
                conn.execute(sql.SQL("CREATE ROLE {} WITH LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)))
            db_exists = conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (database,)).fetchone()
            if not db_exists:
                conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(database), sql.Identifier(role)))
            else:
                conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                    sql.Identifier(database), sql.Identifier(role)))
    # Install pgvector in the Search database as the cluster administrator.
    admin_parts = psycopg.conninfo.conninfo_to_dict(ADMIN_URL)
    admin_parts["dbname"] = "search"
    with psycopg.connect(psycopg.conninfo.make_conninfo(**admin_parts), autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")


def service_url(database, role, password):
    parts = psycopg.conninfo.conninfo_to_dict(ADMIN_URL)
    parts.update(user=role, password=password, dbname=database)
    return psycopg.conninfo.make_conninfo(**parts)


def prepare_schemas():
    with psycopg.connect(service_url("identity", *SERVICES["identity"])) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, display_name TEXT NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','moderator')), created_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    with psycopg.connect(service_url("dialogue", *SERVICES["dialogue"])) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        conn.execute("CREATE TABLE IF NOT EXISTS conversation_messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE, role TEXT NOT NULL CHECK (role IN ('user','assistant')), content TEXT NOT NULL, context JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        conn.execute("CREATE INDEX IF NOT EXISTS conversations_user_updated_idx ON conversations (user_id, updated_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS conversation_messages_order_idx ON conversation_messages (conversation_id, created_at)")
    with psycopg.connect(service_url("search", *SERVICES["search"])) as conn:
        conn.execute(f"CREATE TABLE IF NOT EXISTS semantic_chunks (chunk_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, content TEXT NOT NULL, embedding vector({EMBED_DIM}) NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now())")


def relation_exists(conn, table):
    return conn.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()[0] is not None


def migrate_identity():
    with psycopg.connect(LEGACY_URL) as source, psycopg.connect(service_url("identity", *SERVICES["identity"])) as target:
        if not relation_exists(source, "users"):
            return 0
        rows = source.execute("SELECT id,email,display_name,password_hash,role,created_at FROM users").fetchall()
        target.cursor().executemany("INSERT INTO users (id,email,display_name,password_hash,role,created_at) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING", rows)
        return len(rows)


def migrate_dialogue():
    with psycopg.connect(LEGACY_URL) as source, psycopg.connect(service_url("dialogue", *SERVICES["dialogue"])) as target:
        if not relation_exists(source, "conversations"):
            return 0, 0
        conversations = source.execute("SELECT id,user_id,title,created_at,updated_at FROM conversations").fetchall()
        target.cursor().executemany("INSERT INTO conversations (id,user_id,title,created_at,updated_at) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING", conversations)
        messages = []
        if relation_exists(source, "conversation_messages"):
            for row in source.execute("SELECT id,conversation_id,role,content,context,created_at FROM conversation_messages").fetchall():
                ident, conversation_id, role, content, context, created_at = row
                messages.append((ident, conversation_id, role, content, Jsonb(context) if context is not None else None, created_at))
            target.cursor().executemany("INSERT INTO conversation_messages (id,conversation_id,role,content,context,created_at) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING", messages)
        return len(conversations), len(messages)


def migrate_search():
    with psycopg.connect(LEGACY_URL) as source, psycopg.connect(service_url("search", *SERVICES["search"])) as target:
        if not relation_exists(source, "semantic_chunks"):
            return 0
        rows = source.execute("SELECT chunk_id,source_id,content,embedding::text,created_at FROM semantic_chunks").fetchall()
        target.cursor().executemany("INSERT INTO semantic_chunks (chunk_id,source_id,content,embedding,created_at) VALUES (%s,%s,%s,%s::vector,%s) ON CONFLICT (chunk_id) DO NOTHING", rows)
        return len(rows)


if __name__ == "__main__":
    provision_databases()
    prepare_schemas()
    users = migrate_identity()
    conversations, messages = migrate_dialogue()
    chunks = migrate_search()
    print(f"Service databases ready. Legacy rows copied or already present: users={users}, conversations={conversations}, messages={messages}, chunks={chunks}. Legacy support database was preserved.")
