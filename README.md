# Опора — система поддержки студентов на базе онтологии

Отдельные OpenAPI 3.1 файлы для каждого сервиса находятся в [docs/openapi](docs/openapi/README.md).

## Запуск на macOS

1. Установите и запустите Docker Desktop.
2. В корне проекта создайте локальный файл `.env` из шаблона: `cp .env.example .env`. Задайте разные случайные значения для `IDENTITY_DB_PASSWORD`, `DIALOGUE_DB_PASSWORD` и `SEARCH_DB_PASSWORD`.
3. В `.env` задайте `SESSION_SECRET`, `SERVICE_TOKEN`, `MINIO_ROOT_PASSWORD`, `FUSEKI_ADMIN_PASSWORD`, `MODERATOR_EMAIL` и `MODERATOR_PASSWORD`. Чтобы включить генеративные ответы и настоящие embedding-векторы OpenAI, добавьте API key в `OPENAI_API_KEY`. API доступен отдельно от подписки ChatGPT и может тарифицироваться.
4. В Терминале запустите:

```bash
docker compose up --build
```

Окно приложения: http://localhost:8080. API доступны напрямую: Identity http://localhost:8001, Dialogue http://localhost:8002, Search http://localhost:8003, Knowledge http://localhost:8004. Встроенный Swagger на этих адресах использует общую схему FastAPI и может показывать маршруты других сервисов; точные спецификации по сервисам находятся в `docs/openapi`. Общий health-check через gateway: http://localhost:8080/api/health. Инфраструктура: Fuseki UI http://localhost:3030, SPARQL endpoint http://localhost:3030/ds/sparql, MinIO console http://localhost:9001. Для входа в Fuseki используется пользователь `admin` и пароль `FUSEKI_ADMIN_PASSWORD`. MinIO использует образ `netvark/minio:20260213`, Fuseki — `secoresearch/fuseki:6.3.0`.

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

## Ограничения

Четыре API работают в отдельных процессах из общего кода `backend/app.py`. Identity, Dialogue и Search используют отдельные базы одного PostgreSQL instance; Knowledge хранит RDF в Fuseki и оригиналы файлов в MinIO. `db-init` переносит старые строки из `support`, которую сам не изменяет; это не автоматическая резервная копия. Автоматические интеграционные тесты не добавлены. Извлечение утверждений пока использует первое предложение фрагмента документа и требует модерации. Векторный поиск становится семантическим только при доступной embeddings-модели; локальный hash-вариант служит резервным. Парсер не восстанавливает сложную вёрстку документов. В прототипе нет восстановления пароля, подтверждения email и интерфейса удаления профиля. Перед реальным запуском нужны резервное копирование, HTTPS (`COOKIE_SECURE=true`), безопасные секреты и политика хранения данных. Приложение не ставит диагноз и не заменяет специалиста.
