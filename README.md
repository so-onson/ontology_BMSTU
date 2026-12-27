# Опора — система поддержки студентов на базе онтологии

Подробная схема сервисов и каталог API: [SYSTEM_GUIDE.md](SYSTEM_GUIDE.md). Отдельные OpenAPI 3.1 файлы для каждого сервиса находятся в [docs/openapi](docs/openapi/README.md).

## Запуск на macOS

1. Установите и запустите Docker Desktop.
2. В корне проекта создайте локальный файл `.env` из шаблона: `cp .env.example .env`. Задайте разные случайные значения для `IDENTITY_DB_PASSWORD`, `DIALOGUE_DB_PASSWORD` и `SEARCH_DB_PASSWORD`.
3. В `.env` задайте `SESSION_SECRET`, `SERVICE_TOKEN`, `MINIO_ROOT_PASSWORD`, `FUSEKI_ADMIN_PASSWORD`, `MODERATOR_EMAIL` и `MODERATOR_PASSWORD`. Чтобы включить генеративные ответы и настоящие embedding-векторы OpenAI, добавьте API key в `OPENAI_API_KEY`. API доступен отдельно от подписки ChatGPT и может тарифицироваться.
4. В Терминале запустите:

```bash
docker compose up --build
```

Окно приложения: http://localhost:8080. API доступны напрямую: Identity http://localhost:8001, Dialogue http://localhost:8002, Search http://localhost:8003, Knowledge http://localhost:8004. Встроенный Swagger на этих адресах использует общую схему FastAPI и может показывать маршруты других сервисов; точные спецификации по сервисам находятся в `docs/openapi`. Общий health-check через gateway: http://localhost:8080/api/health. Инфраструктура: Fuseki UI http://localhost:3030, SPARQL endpoint http://localhost:3030/ds/sparql, MinIO console http://localhost:9001. Для входа в Fuseki используется пользователь `admin` и пароль `FUSEKI_ADMIN_PASSWORD`. MinIO использует образ `netvark/minio:20260213`, Fuseki — `secoresearch/fuseki:6.3.0`.

## Реализовано

- Четыре отдельных FastAPI сервера Identity, Dialogue, Search и Knowledge, соединённых Nginx API gateway. Dialogue вызывает Identity и Search через внутренний HTTP/JSON API. Порты и назначение API описаны в `ARCHITECTURE.md`.
- Инфраструктурные контейнеры Nginx, Apache Jena Fuseki, PostgreSQL с pgvector и MinIO. PostgreSQL содержит отдельные базы Identity, Dialogue и Search с разными ролями. Исходные файлы сохраняются в MinIO, ABox/TBox и provenance — в named RDF graph Fuseki/TDB, embeddings — в базе Search.
- Загрузка PDF, DOCX, TXT, MD через окно «Для модератора». Парсер сохраняет исходник в MinIO и выделяет структурные фрагменты; для PDF записывает страницы, для DOCX — заголовки и таблицы.
- Исполнение SHACL-валидации перед сохранением результата обработки и публикацией модерации; формы ограничений находятся в `ontology/shapes.ttl`.
- Векторный retrieval через pgvector для текстовых фрагментов документов. При включённом `EMBEDDINGS_ENABLED` используется embeddings endpoint, заданный `OPENAI_BASE_URL` и `OPENAI_EMBEDDING_MODEL`; без доступной модели работает локальный hash-вектор, который не отражает семантическое сходство.
- Редактор онтологии позволяет модератору создавать понятия и типизированные связи, менять описание/тип/аспект понятия, указывать источник и фрагмент, а также сохраняет версию при изменении. Перед сохранением выполняется SHACL-проверка.
- Контекстный чат использует обход подтверждённых графовых связей глубиной 2 перехода. В Search API глубину можно задать от 0 до 4. Dialogue передаёт модели найденные понятия, подтверждённые утверждения, пути и provenance. При доступном Chat Completions endpoint вызывается настроенная модель; иначе используется шаблонный резервный ответ. Несколько заданных кризисных фраз переключают чат на отдельный ответ без поиска и LLM.
- Черновые утверждения, извлечённые из документов, проходят ручную модерацию. Статус и версия решения сохраняются в RDF-графе Fuseki.
- Регистрация и вход по email/паролю, хеширование паролей, HttpOnly cookie сессия; история диалогов и их контекст сохраняются в PostgreSQL и доступны только владельцу.
- Публичная главная страница с входом и регистрацией. После входа обычный пользователь попадает в чат с сохранёнными диалогами и скрываемой боковой панелью.
- Для роли `moderator` открывается техническая панель с обзором сервисов, редактором понятий и связей с provenance, просмотром графа и отдельным отладочным чатом. Старый адрес `/moderator.html` перенаправляет в интерфейс по роли; доступ к API всё равно проверяется сервером.

## Подключить LLM для демонстрации

В `.env` можно использовать OpenRouter с OpenAI-совместимым API. Создайте API key в своём аккаунте OpenRouter и заполните параметры:

```dotenv
OPENAI_API_KEY=ваш_openrouter_api_key
OPENAI_BASE_URL=https://openrouter.ai/api/v1
OPENAI_CHAT_MODEL=openrouter/free
EMBEDDINGS_ENABLED=false
```

`openrouter/free` запрашивает доступную бесплатную chat-модель; доступность, ограничения и тарификация зависят от текущих условий провайдера. При `EMBEDDINGS_ENABLED=false` ответы LLM включены, а векторный retrieval использует локальные hash-векторы, не семантические embeddings. Лексический поиск по онтологии и обход подтверждённых графовых связей работают отдельно.

Чтобы включить embeddings через OpenRouter, укажите поддерживаемую провайдером модель в `OPENAI_EMBEDDING_MODEL` и задайте `EMBEDDINGS_ENABLED=true`. Проверьте, что выбранная модель и endpoint поддерживают embeddings. Условия оплаты зависят от провайдера и модели. После изменения `.env` перезапустите Compose: `docker compose up --build`.

## Подключить локальную модель из LM Studio

Приложение также принимает OpenAI-совместимый endpoint LM Studio. В LM Studio откройте **Developer**, загрузите нужную chat-модель в память и запустите Local Server. По умолчанию endpoint доступен на порту `1234`; контейнерам Docker на macOS нужно обращаться к хосту через `host.docker.internal`, а не `localhost`.

Узнать точный model id можно в интерфейсе LM Studio либо запросом `curl http://localhost:1234/v1/models` после запуска сервера. При установленном CLI список моделей на диске показывает `lms ls`.

Заполните `.env` значением модели из `/v1/models`:

```dotenv
OPENAI_API_KEY=lm-studio
OPENAI_BASE_URL=http://host.docker.internal:1234/v1
OPENAI_CHAT_MODEL=ВСТАВЬТЕ_MODEL_ID_ИЗ_LM_STUDIO
OPENAI_CHAT_TEMPERATURE=0.35
OPENAI_CHAT_MAX_TOKENS=500
EMBEDDINGS_ENABLED=false
```

Для локального LM Studio ключ не нужен, если авторизация API не включена; `lm-studio` здесь служит значением-заглушкой для OpenAI-клиента. Если в LM Studio включена защита API, укажите вместо заглушки созданный там токен. Системный промпт приложения хранится в `backend/prompts/student_support_ru.txt`: его можно менять под нужный тон и правила ответа. Начальные параметры `temperature=0.35` и `max_tokens=500` дают сдержанные ответы с ограниченной длиной; их также можно менять через `.env`. После изменения `.env` или prompt-файла пересоберите приложение командой `docker compose up --build`. Без отдельной embedding-модели оставьте `EMBEDDINGS_ENABLED=false`: генеративные ответы будут локальными, а векторный retrieval — демонстрационным.

Проверка напрямую с Mac (это OpenAI-compatible endpoint, который использует приложение):

```bash
curl http://localhost:1234/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "ВСТАВЬТЕ_MODEL_ID_ИЗ_LM_STUDIO",
    "messages": [
      {"role": "system", "content": "Отвечай на русском кратко и бережно. Не выдумывай факты."},
      {"role": "user", "content": "Я тревожусь перед экзаменом. Что можно сделать прямо сейчас?"}
    ],
    "temperature": 0.35,
    "max_tokens": 300
  }'
```

Ваш `/api/v1/chat` запрос тоже годится для проверки LM Studio: там системная инструкция задаётся полем `system_prompt`, а лимит ответа называется `max_output_tokens`. В приложении используется `/v1/chat/completions`, где системное сообщение передаётся как `messages[0].role = system`, а лимит — через `max_tokens`.

Проверить поиск напрямую можно так:

```bash
curl --get --data-urlencode "q=тревога" http://localhost:8003/api/knowledge/search
```

Ответ включает `units`, `assertions`, `ontology_schema`, `context_subgraph.paths` и `sources`. В UI ту же информацию показывает контекстная панель рядом с ответом.

## Полезные команды

Остановить контейнеры: `Ctrl+C`. Запустить снова: `docker compose up`. Посмотреть состояние контейнеров, включая одноразовый `db-init`: `docker compose ps -a`. Логи прикладных сервисов: `docker compose logs --tail=100 identity dialogue search knowledge`. Пересобрать backend: `docker compose up --build`.

Для очистки только контейнеров используйте `docker compose down`. Данные сохраняются в Docker volumes. При первом запуске Knowledge импортирует прежний `knowledge.ttl`, если он есть в старом volume `knowledge` и named graph Fuseki пуст. Команда `docker compose down -v` удалит volumes с графом Fuseki, исходными файлами MinIO, базами и legacy-файлом.

## Ограничения

Четыре API работают в отдельных процессах из общего кода `backend/app.py`. Identity, Dialogue и Search используют отдельные базы одного PostgreSQL instance; Knowledge хранит RDF в Fuseki и оригиналы файлов в MinIO. `db-init` переносит старые строки из `support`, которую сам не изменяет; это не автоматическая резервная копия. Автоматические интеграционные тесты не добавлены. Извлечение утверждений пока использует первое предложение фрагмента документа и требует модерации. Векторный поиск становится семантическим только при доступной embeddings-модели; локальный hash-вариант служит резервным. Парсер не восстанавливает сложную вёрстку документов. В прототипе нет восстановления пароля, подтверждения email и интерфейса удаления профиля. Перед реальным запуском нужны резервное копирование, HTTPS (`COOKIE_SECURE=true`), безопасные секреты и политика хранения данных. Приложение не ставит диагноз и не заменяет специалиста.
