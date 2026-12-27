# Архитектура «Опоры»

## Контекстная карта

```text
Браузер ──HTTP/JSON──> Nginx API gateway
                         ├──> Identity :8001 ──> PostgreSQL/identity
                         ├──> Dialogue :8002 ──> PostgreSQL/dialogue
                         │        ├──HTTP/JSON──> Identity /internal/authenticate
                         │        └──HTTP/JSON──> Search /internal/search/context
                         ├──> Search :8003 ──> Fuseki/SPARQL + PostgreSQL/search
                         └──> Knowledge :8004 ──> Fuseki/SPARQL + MinIO
                                      └──HTTP/JSON──> Search /internal/search/index
```

Compose запускает четыре отдельных FastAPI процесса с разными именами сервиса и границами маршрутов. Процессы можно перезапускать независимо; Nginx направляет публичные маршруты соответствующему API. Все четыре порта доступны напрямую на localhost. Swagger UI использует общую схему FastAPI и может показывать маршруты других сервисов; отдельные спецификации находятся в `docs/openapi`.

| Сервис | Контекст и маршруты | Владеет данными / отвечает за |
|---|---|---|
| Identity | `/api/auth/*`, `/internal/authenticate` | Регистрация, вход, подписанная сессия и проверка роли |
| Dialogue | `/api/chat`, `/api/conversations*` | Оркестрация ответа и история сообщений |
| Search | `/api/knowledge/search`, `/api/knowledge/graph/*`, `/internal/search/context`, `/internal/search/index` | Гибридный поиск, SPARQL-обход, pgvector retrieval и контекст с provenance; собственная база индекса |
| Knowledge | `/api/knowledge/ingest`, `/api/knowledge/upload`, `/api/admin/*` | Разбор материалов, SHACL, модерация, редактор и публикация RDF; Fuseki и MinIO, индексация через Search API |

Внешний и межсервисный протокол — HTTP с JSON. Внутренние API требуют общий `SERVICE_TOKEN`; браузер его не получает. Dialogue передаёт cookie сессии Identity для проверки пользователя и отдельно передаёт вопрос в Search. При недоступности Identity или Search Dialogue возвращает HTTP 503 вместо ответа, который выглядел бы как результат пустого графа.

PostgreSQL instance одна, но содержит три отдельные базы `identity`, `dialogue`, `search` с разными ролями. Knowledge хранит граф в Fuseki и исходники в MinIO. `db-init` подготавливает базы, идемпотентно копирует старые строки из `support` и не изменяет исходную базу. Это сохранённый legacy-источник, а не автоматическая резервная копия.

## Fuseki и RDF

Fuseki обслуживает dataset `ds`; данные Опоры находятся в именованном графе `<https://opora.example/graph/knowledge>`. Точка запросов — `/ds/sparql`; запись выполняет Knowledge через Graph Store HTTP API. Данные сохраняются в volume `fuseki_data`, конфигурация Fuseki — в `fuseki_config`.

RDFLib остаётся в Knowledge как локальный рабочий граф для SHACL-валидации входящих изменений и подготовки Turtle при записи. После успешной проверки Knowledge отправляет граф в Fuseki. Search читает понятия и утверждения только SPARQL-запросами к Fuseki. Knowledge при старте импортирует старый `/legacy/knowledge.ttl` только если named graph Fuseki пуст.

## Поток документа и запроса

1. Knowledge принимает файл, проверяет формат и размер, извлекает текст из загруженных байтов, сохраняет оригинал в MinIO, формирует RDF-фрагменты и кандидатов. После SHACL-проверки RDF сохраняется в Fuseki со статусом `candidate`; фрагменты отдельно передаются Search для индексации в базе `search`.
2. Пользователь отправляет сообщение в Dialogue. Dialogue проверяет сессию через Identity и запрашивает контекст у Search по внутреннему HTTP API.
3. Search ранжирует понятия и фрагменты, выполняет SPARQL-обход подтверждённых связей и возвращает утверждения, пути и provenance.
4. Dialogue формирует ответ и сохраняет вопрос, ответ и использованный контекст в собственной базе `dialogue`.

## Запуск и проверка API

- Приложение через gateway: `http://localhost:8080`.
- Identity API: `http://localhost:8001/docs`.
- Dialogue API: `http://localhost:8002/docs`.
- Search API: `http://localhost:8003/docs`.
- Knowledge API: `http://localhost:8004/docs`.

Каждый прикладной API и PostgreSQL имеют Docker healthcheck. У MinIO и Fuseki Compose healthcheck не задан; Knowledge и Search ожидают доступность зависимостей при старте. Nginx ждёт успешного healthcheck всех четырёх API. `/api/health` Knowledge показывает состояние прикладных зависимостей и своих подключений к хранилищам. Межсервисные маршруты `/internal/*` защищены `SERVICE_TOKEN`.

## Ограничения

Сервисы запускаются отдельно, но собираются из общего кода `backend/app.py`; данные разделены по трём базам одного PostgreSQL instance. Автоматические интеграционные тесты не добавлены. Извлечение кандидатов основано на первом предложении фрагмента; модератор проверяет их до перевода в подтверждённый статус. Для production нужны резервное копирование, отдельное управление секретами и политика хранения чувствительных данных.
