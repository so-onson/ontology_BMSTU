# Справочник по системе «Опора»

Документ описывает текущий код проекта: что работает, куда обращаться, какие API есть у каждого прикладного сервиса и как проходит запрос пользователя.

Отдельные спецификации OpenAPI 3.1: [Identity](docs/openapi/identity.yaml), [Dialogue](docs/openapi/dialogue.yaml), [Search](docs/openapi/search.yaml), [Knowledge](docs/openapi/knowledge.yaml). Краткое описание файлов — в [docs/openapi/README.md](docs/openapi/README.md).

## 1. Состав системы и адреса

```mermaid
flowchart LR
  Browser[Браузер :8080] --> Gateway[Nginx API gateway]
  Gateway --> Identity[Identity :8001]
  Gateway --> Dialogue[Dialogue :8002]
  Gateway --> Search[Search :8003]
  Gateway --> Knowledge[Knowledge :8004]
  Dialogue -->|HTTP/JSON + X-Service-Token| Identity
  Dialogue -->|HTTP/JSON + X-Service-Token| Search
  Identity --> PGI[(PostgreSQL / identity DB)]
  Dialogue --> PGD[(PostgreSQL / dialogue DB)]
  Search --> PGS[(PostgreSQL / search DB)]
  Search -->|SPARQL 1.1 over HTTP| Fuseki[Fuseki :3030]
  Knowledge -->|SPARQL / Graph Store HTTP| Fuseki
  Knowledge -->|S3 API over HTTP| MinIO[MinIO :9000]
  Knowledge -->|HTTP/JSON indexing| Search
  Dialogue -->|OpenAI-compatible HTTP API| LM[LM Studio на Mac :1234]
```

| Компонент | Адрес с Mac | Назначение |
|---|---|---|
| Веб-приложение и Nginx | http://localhost:8080 | Главная страница, пользовательский чат и техническая панель |
| Identity API | http://localhost:8001 | Аккаунты, вход, проверка сессии |
| Dialogue API | http://localhost:8002 | Чат и история разговоров |
| Search API | http://localhost:8003 | Поиск понятий и графовых связей |
| Knowledge API | http://localhost:8004 | Материалы, SHACL, модерация, RDF-редактор |
| Fuseki UI / dataset | http://localhost:3030 | Граф RDF и SPARQL endpoint `/ds/sparql` |
| MinIO API / Console | http://localhost:9000 / http://localhost:9001 | Файлы источников и управление объектами |
| PostgreSQL | `postgres:5432` внутри Compose | Одна PostgreSQL instance содержит отдельные базы `identity`, `dialogue`, `search`; порт Mac наружу не опубликован |
| LM Studio | `http://host.docker.internal:1234/v1` из контейнеров | Локальная генерация через OpenAI-compatible Chat Completions |

Четыре прикладных сервера — Identity, Dialogue, Search и Knowledge. Nginx, PostgreSQL, Fuseki и MinIO являются gateway/инфраструктурой, а не прикладными микросервисами. API запускаются отдельными процессами из общего исходника `backend/app.py`. PostgreSQL instance общая, но у Identity, Dialogue и Search отдельные базы и роли доступа.

## 1.1. Хранилища и фактическое распределение данных

PostgreSQL контейнер — один, внутри него три отдельные базы с отдельными прикладными ролями. Knowledge владеет данными в Fuseki и MinIO и не подключается к PostgreSQL. `support` — оставленный без изменений legacy-источник переноса, а не настроенная резервная копия.

```mermaid
erDiagram
  USERS {
    text id PK
    text email UK
    text display_name
    text password_hash
    text role
    timestamptz created_at
  }
```

Это схема базы `identity`. В базе `dialogue` таблица `conversations` содержит `user_id` как внешний идентификатор владельца без SQL foreign key на Identity; `conversation_messages.conversation_id` ссылается на `conversations.id` и удаляется каскадно. В базе `search` находится `semantic_chunks(chunk_id PK, source_id, content, embedding vector, created_at)`. `source_id` ссылается на RDF-источник в Fuseki логически, без SQL foreign key. Индексы Dialogue ускоряют выборку по владельцу/дате и сообщений по диалогу/дате.

```mermaid
erDiagram
  CONVERSATIONS ||--o{ CONVERSATION_MESSAGES : contains
  CONVERSATIONS {
    text id PK
    text user_id
    text title
    timestamptz created_at
    timestamptz updated_at
  }
  CONVERSATION_MESSAGES {
    text id PK
    text conversation_id FK
    text role
    text content
    jsonb context
    timestamptz created_at
  }
```

```mermaid
erDiagram
  SEMANTIC_CHUNKS {
    text chunk_id PK
    text source_id
    text content
    vector embedding
    timestamptz created_at
  }
```

Кроме PostgreSQL, есть два самостоятельных хранилища:

| Хранилище | Что в нём лежит | Как сервис обращается |
|---|---|---|
| Fuseki/TDB | TBox, понятия, связи, утверждения, chunks, источники и версии знаний в RDF named graph `https://opora.example/graph/knowledge` | Search читает через SPARQL 1.1 HTTP; Knowledge читает SPARQL и записывает Graph Store HTTP API |
| MinIO bucket `opora-sources` | Исходные байты загруженных документов | Knowledge через S3-compatible HTTP API; в RDF хранится object key |

| Сервис | Какие данные использует сейчас |
|---|---|
| Identity | отдельная PostgreSQL `identity`, роль `identity_app`, таблица `users` |
| Dialogue | отдельная PostgreSQL `dialogue`, роль `dialogue_app`, таблицы conversations/messages |
| Search | отдельная PostgreSQL `search`, роль `search_app`, `semantic_chunks`/pgvector и чтение RDF в Fuseki |
| Knowledge | RDF в Fuseki, оригиналы в MinIO; для индексации вызывает Search по внутреннему API |

Базы создаёт одноразовый контейнер `db-init`. При первом запуске он идемпотентно копирует существующие данные из `support`, сохраняя исходную базу; повторный запуск пропускает уже скопированные ID. Между сервисными базами нет общих SQL foreign key: Dialogue хранит `user_id`, полученный от Identity, а Knowledge передаёт Search chunks через HTTP/JSON с `X-Service-Token`.

## 2. Запуск и проверка

Из корневой папки проекта:

```bash
docker compose up --build
```

Состояние контейнеров:

```bash
docker compose ps -a
```

После первого старта `db-init` должен иметь статус `Exited (0)`: это одноразовый контейнер, он создал базы и скопировал доступные старые записи из `support`. Посмотреть базы и таблицы можно так:

```bash
docker compose exec postgres psql -U support -d support -c '\l'
docker compose exec postgres psql -U support -d identity -c '\dt'
docker compose exec postgres psql -U support -d dialogue -c '\dt'
docker compose exec postgres psql -U support -d search -c '\dt'
```

У Identity должны быть `users`, у Dialogue — `conversations` и `conversation_messages`, у Search — `semantic_chunks`. Команды используют администраторскую роль только для просмотра; прикладные API подключаются собственными ролями.

Логи прикладных API:

```bash
docker compose logs -f identity dialogue search knowledge
```

Swagger UI доступен по адресам `http://localhost:8001/docs` … `http://localhost:8004/docs`. Поскольку процессы запускают общий `backend/app.py`, встроенная схема может показывать маршруты всех сервисов; middleware каждого процесса фактически разрешает только его маршруты. Точные отдельные спецификации лежат в `docs/openapi`.

Docker healthcheck настроен у четырёх прикладных API и PostgreSQL. У MinIO и Fuseki Compose healthcheck не задан. Knowledge и Search проверяют доступность своих зависимостей при запуске; поэтому `Up` для MinIO или Fuseki означает, что контейнер запущен, но готовность подключения лучше сверять по логам и `/api/health` Knowledge.

Сводный статус:

```bash
curl http://localhost:8080/api/health
```

`llm: configured` означает, что клиент создан из переменных окружения, но само по себе не подтверждает удачный inference. Реальный вызов подтверждает поле `llm_used: true` в ответе `/api/chat` и подпись в панели контекста.

## 3. Поток пользовательского вопроса

```text
Браузер
  -> Nginx: POST /api/chat (JSON, cookie сессии)
  -> Dialogue: проверяет сессию через Identity, читает последние 8 сообщений из PostgreSQL
  -> Search: POST /internal/search/context (JSON, X-Service-Token)
  -> Search: ищет узлы/утверждения, получает соседние связи через SPARQL, возвращает JSON
  -> Dialogue: передаёт модели схему онтологии, узлы, связи, пути, источники и историю
  -> LM Studio: POST /v1/chat/completions (OpenAI-compatible JSON)
  -> Dialogue: сохраняет вопрос, ответ и контекст в базе dialogue
  -> Браузер: показывает ответ и контекст поиска
```

Исключение: запросы, содержащие некоторые заданные кризисные фразы, идут в отдельную ветку и не отправляются в Search/LLM. Это проверка по списку фраз, а не полноценная оценка риска.

Search сейчас делает следующее:

1. Получает понятия из named graph Fuseki и ищет в названии, описании, типе и смысловом ракурсе совпадения подстрок токенов вопроса.
2. Читает подтверждённые утверждения (`status = confirmed`) и ищет совпадения в формулировке, предикате, названиях концов связи и тексте chunk.
3. Получает ближайшие chunks из pgvector. При `EMBEDDINGS_ENABLED=false`, отсутствии ключа или ошибке embeddings endpoint используется локальный hash-вектор, который не является семантической embedding-моделью.
4. От найденных понятий делает до двух переходов по умолчанию, максимум четыре, по подтверждённым связям. Обход выполняется серией SPARQL-запросов.
5. Возвращает схему TBox, найденные единицы ABox, утверждения, пути и provenance.

SPARQL-запросы утверждений и связей фильтруются по статусу `confirmed`. При этом `vector_matches` — отдельный список ближайших текстовых chunks; в нём могут оказаться chunks документа, ожидающего модерации. Dialogue не передаёт этот список напрямую в LLM: в prompt входят выбранные графовые данные и источники, построенные из подтверждённых утверждений.

Dialogue **не составляет отдельный детерминированный ответ перед моделью**. Search возвращает структурированный JSON, а Dialogue вкладывает его в system message. LLM сразу формирует естественный ответ по этому контексту. Если LLM не настроена или запрос завершается ошибкой, работает резервная формулировка.

## 4. Почему может быть медленно и где ограничения

- Сначала последовательно выполняются проверка сессии, запрос истории, HTTP-вызов Search и несколько SPARQL/SQL операций. Затем Dialogue ждёт полный ответ модели.
- Search сейчас выполняет несколько последовательных SPARQL запросов: список узлов, подтверждённые утверждения, связи для chunks, уровни обхода и схема. Время сетевых round-trip складывается.
- Для каждого запроса целиком читаются все подтверждённые утверждения и затем фильтруются в Python; при росте графа это будет замедляться.
- Streaming токенов в браузер не реализован: индикатор ожидания остаётся до получения полного ответа.
- Локальная модель Gemma 4 e4b может быть медленной при первом прогреве, длинном контексте или работе на CPU. `max_tokens=500` ограничивает, но не ускоряет обработку уже переданного контекста.
- По health-ответу `units=4` граф содержит только четыре стартовых демонстрационных понятия. Начальные связи помечены демонстрационным источником; это не наполненная проверенными научными материалами база.
- `local-hash` не понимает семантическую близость и способен возвращать слабые кандидаты. Для смыслового retrieval нужны настоящие embeddings и переиндексация chunks.
- Если `llm` всё ещё равен `not_configured`, контейнеры не получили обновлённый `.env`; после его изменения нужно выполнить `docker compose up --build`.

## 5. API Identity (порт 8001)

Публичный обмен — HTTP/JSON. После входа Identity устанавливает HttpOnly cookie `opora_session`.

| Метод и путь | Вход | Результат / доступ |
|---|---|---|
| `POST /api/auth/register` | `{"email":"...","password":"...","display_name":"..."}` | `201`, пользователь и cookie сессии |
| `POST /api/auth/login` | `{"email":"...","password":"..."}` | `200`, пользователь и cookie сессии |
| `POST /api/auth/logout` | Cookie сессии | Очищает cookie |
| `GET /api/auth/me` | Cookie сессии | `{"user":{"id","email","display_name","role"}}` |
| `POST /internal/authenticate` | JSON `{"session_token":"..."}` + заголовок `X-Service-Token` | Внутренний вызов Dialogue и Knowledge для проверки сессии |
| `GET /api/health` | — | Состояние этого процесса |

Ограничения регистрации: пароль минимум 10 символов, email и имя обязательны. Внутренний маршрут нельзя вызывать без `SERVICE_TOKEN`.

### Что реально используется для паролей и сессий

- Пароли хешируются стандартным `hashlib.scrypt` с отдельной случайной 16-байтовой солью (`n=2^14`, `r=8`, `p=1`, длина результата 64 байта). **Argon2id сейчас не используется.** В таблице `users` хранится строка `salt_hex$hash_hex`.
- Сессия — подписанный токен `itsdangerous.URLSafeTimedSerializer` с payload `{ "uid": user_id }`. **Это не JWT.** Токен ставится в cookie `opora_session` на 14 дней; cookie имеет HttpOnly, SameSite=Lax и Secure, если `COOKIE_SECURE=true`.
- Отдельной таблицы сессий, session repository или отдельных классов хранения сессий нет. Токен подписан, а данные пользователя и роль при запросах повторно читаются из таблицы `users`.
- Logout удаляет cookie у браузера. Отдельного server-side списка отозванных сессий сейчас нет; уже скопированный токен останется валиден до истечения срока или смены `SESSION_SECRET`.

Эти детали важны, чтобы не описать в отчёте Argon2id, JWT или отдельное хранилище сессий как уже реализованные функции.

## 6. API Dialogue (порт 8002)

Маршруты требуют cookie `opora_session`; принадлежность разговора проверяется по user id.

| Метод и путь | Вход | Назначение |
|---|---|---|
| `POST /api/chat` | `{"message":"...","conversation_id":null}`; id можно передать для продолжения | Ищет контекст, вызывает LLM/fallback, сохраняет пару сообщений, возвращает `answer`, `context`, `llm_used`, `llm_error`, `urgent_support` |
| `POST /api/conversations` | `{"title":"Новый разговор"}` | Создаёт пустой разговор |
| `GET /api/conversations` | — | История разговоров текущего пользователя |
| `GET /api/conversations/{conversation_id}` | — | Сообщения и сохранённый context разговора |
| `DELETE /api/conversations/{conversation_id}` | — | Удаляет разговор владельца и его сообщения |
| `GET /api/health` | — | Состояние Dialogue |

Dialogue вызывает `POST http://identity:8000/internal/authenticate` и `POST http://search:8000/internal/search/context`. Это HTTP/JSON внутри Docker-сети; межсервисные запросы передают `X-Service-Token`.

## 7. API Search (порт 8003)

| Метод и путь | Параметры / вход | Назначение |
|---|---|---|
| `GET /api/knowledge/search` | `q` обязательно, `limit` 1–20 (по умолчанию 8), `depth` 0–4 (по умолчанию 2) | Публичный поиск. Возвращает `units`, `assertions`, `vector_matches`, `ontology_schema`, `context_subgraph`, `sources` |
| `GET /api/knowledge/graph/{unit_id}` | id понятия | Понятие и непосредственно связанные подтверждённые утверждения |
| `POST /internal/search/context` | `{"query":"...","limit":8,"depth":2}` + `X-Service-Token` | Внутренний retrieval для Dialogue, возвращает подграф и provenance |
| `POST /internal/search/index` | `{"chunks":[{"chunk_id":"...","source_id":"...","content":"..."}]}` + `X-Service-Token` | Внутренняя индексация фрагментов Knowledge в собственной базе Search |
| `GET /api/health` | — | Состояние Search |

Search выполняет SPARQL 1.1 по HTTP к Fuseki `/ds/sparql`. Vector retrieval работает по текстовым chunks в собственной базе PostgreSQL через pgvector. Графовые утверждения, используемые для контекста, выбираются со статусом `confirmed`; список `vector_matches` отдельно может включать chunks ещё не рассмотренных документов.

Пример поиска:

```bash
curl --get --data-urlencode "q=тревога" http://localhost:8003/api/knowledge/search
```

## 8. API Knowledge (порт 8004)

Операции редактирования и модерации требуют cookie модератора. Доступ проверяется через Identity.

| Метод и путь | Вход | Назначение |
|---|---|---|
| `POST /api/knowledge/ingest` | JSON: `title`, `text`, optional `author`, `published_at` | Обрабатывает текст, создаёт chunks и черновые утверждения |
| `POST /api/knowledge/upload` | multipart: `file` обязательно; optional `title`, `author`, `published_at` | Загрузка PDF/DOCX/TXT/MD, максимум 25 MB; исходник сохраняется в MinIO |
| `GET /api/admin/candidates` | Cookie модератора | Очередь утверждений со статусом candidate |
| `POST /api/admin/candidates/{ident}/review` | `{"action":"approve"}` или `{"action":"reject","note":"..."}` | Решение модератора и сохранение KnowledgeVersion |
| `GET /api/admin/ontology` | Cookie модератора | Понятия, подтверждённые связи, классы и свойства TBox |
| `POST /api/admin/ontology/units` | `label`, `unit_type`, `description`, `aspect`, `source_title`, `source_excerpt` | Создаёт понятие и подтверждающее provenance; SHACL перед сохранением |
| `PUT /api/admin/ontology/units/{unit_id}` | `label`, `unit_type`, `description`, `aspect`, `change_reason` | Изменяет понятие, сохраняет версию; SHACL перед сохранением |
| `POST /api/admin/ontology/relations` | `subject_id`, `predicate`, `object_id`, `statement`, `source_title`, `source_excerpt` | Создаёт подтверждённую связь и provenance; SHACL перед сохранением |
| `GET /api/knowledge/export.ttl` | — | Экспорт локального RDF графа процесса Knowledge в Turtle |
| `GET /api/health` | — | Агрегированный статус сервисов, Fuseki, MinIO и настройки LLM |

Knowledge пишет RDF в именованный граф Fuseki через Graph Store HTTP API и использует SPARQL для чтения. Файлы исходников отправляются в MinIO через S3 API. После разбора Knowledge передаёт chunks в Search через `POST /internal/search/index`; только Search пишет их embeddings в свою базу PostgreSQL.

## 9. Форматы и настройки LLM

Браузер говорит с Nginx по HTTP/JSON. Nginx маршрутизирует пути: `/api/auth/*` → Identity, `/api/chat` и `/api/conversations*` → Dialogue, `/api/knowledge/search` и `/api/knowledge/graph/*` → Search, `/api/knowledge/*` и `/api/admin/*` → Knowledge.

Dialogue отправляет в LM Studio OpenAI-compatible запрос `POST /v1/chat/completions` с system message из `backend/prompts/student_support_ru.txt`, JSON-контекстом поиска, последними 8 сообщениями разговора и текущим вопросом. Температура и максимум ответа задаются переменными `OPENAI_CHAT_TEMPERATURE` и `OPENAI_CHAT_MAX_TOKENS`. На Mac в Compose нужен адрес `http://host.docker.internal:1234/v1`. Текущая конфигурация проекта: модель `google/gemma-4-e4b`, temperature `0.35`, предел `500` output tokens, embeddings отключены, поэтому `vector_matches` использует local hash, а не семантические embedding-векторы.

Текущая конфигурация LLM отражается полями health: `llm`, `llm_model`, `generation`. `llm=configured` проверяет только наличие настроенного клиента. Фактический результат конкретного вызова — поле `llm_used` у ответа чата. Если вызов завершился ошибкой, ответ содержит безопасное имя класса ошибки в `llm_error`, а сервис пишет этот тип ошибки в лог Dialogue.
