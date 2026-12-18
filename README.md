# NimbusDesk: LLM-агент поддержки

ДЗ 3 по ML Ops. [Условие задания](ASSIGNMENT.md).

Агент отвечает по актуальной документации, получает динамические сведения через отдельный HTTP-сервис, хранит диалоги и пользовательские предпочтения, создаёт обращения после отдельного подтверждения. Ответ передаётся через SSE.

```mermaid
flowchart LR
    CLI -->|HTTP / SSE| Agent[FastAPI Agent]
    Agent -->|HTTP| Domain[FastAPI NimbusDesk]
    Agent --> PG[(PostgreSQL + pgvector)]
    Domain --> PG
    Agent --> Groq[Groq LLM]
    Agent --> Ollama[Ollama BGE-M3]
```

## Запуск

**Обязательные условия перед запуском:** Docker Compose v2, Make, действующий ключ Groq API и запущенный на хосте Ollama с моделью BGE-M3. Ollama не входит в Compose и устанавливается отдельно. Убедитесь, что его endpoint доступен из контейнеров. Контейнеры используют Python 3.12.8, uv 0.6.14, зависимости из `uv.lock`, PostgreSQL 16 с pgvector 0.8.0. На Windows использовался WSL2.

```bash
ollama pull bge-m3
```

Ollama должен обслуживать OpenAI-совместимый endpoint `/v1/embeddings`, доступный контейнерам по `http://host.docker.internal:11434/v1`. На Linux без Docker Desktop может потребоваться настройка адреса хоста. Размерность эмбеддингов: 1024.

Из корня клонированного репозитория:

```bash
cp -n .env.example .env
python3 - <<'PY'
from pathlib import Path
import secrets
p = Path('.env')
keys = {'POSTGRES_PASSWORD', 'DOMAIN_API_TOKEN', 'TOKEN_ALICE', 'TOKEN_ANTON', 'TOKEN_OLGA', 'TOKEN_BORIS'}
p.write_text('\n'.join(k+'='+secrets.token_hex(24) if k in keys and not line.partition('=')[2] else line for line in p.read_text().splitlines() for k in [line.partition('=')[0]])+'\n')
PY
chmod 600 .env
```

Укажите собственный `LLM_API_KEY` в `.env`. По умолчанию используется `openai/gpt-oss-20b` через Groq. Модель должна поддерживать streaming и tool calling. Не добавляйте `.env` или реальные ключи в Git.

```bash
make up CONFIG=baseline
for i in $(seq 1 30); do make health && break; sleep 1; done
```

API агента: http://127.0.0.1:8000/docs. Domain API доступен внутри сети Compose. Данные сохраняются в именованном томе `db_data`.

| Команда | Назначение |
|---|---|
| `make up CONFIG=baseline` | Сборка, схема БД, загрузка данных и запуск |
| `make seed` | Повторная загрузка данных и индексация |
| `make health` | Проверка HTTP health endpoint агента |
| `make test` | Автоматические тесты в отдельной БД `nimbusdesk_test` |
| `make eval-db` | Подготовка отдельной БД `nimbusdesk_eval` |
| `make eval CONFIG=baseline` | Оценочные сценарии baseline |
| `make eval CONFIG=candidate` | Оценочные сценарии candidate |
| `make load CONFIG=baseline CONCURRENCY=1` | Нагрузка на запущенном baseline, параллелизм 1 |
| `make load CONFIG=baseline CONCURRENCY=4` | Нагрузка на запущенном baseline, параллелизм 4 |
| `make release-check` | Проверка данных, тесты, Compose и Git diff |
| `make down` | Остановка без удаления тома |
| `make clean` | Удаление тома и всех данных (деструктивно) |

## Демонстрация

```bash
docker compose exec agent python -m nimbus.client chat demo 'Проверь фактический тариф. Можно ли загрузить файл 1300 МиБ?'
docker compose exec agent python -m nimbus.client chat demo 'Сейчас есть сбой загрузки?'
docker compose exec agent python -m nimbus.client remember client_os 'Показывай инструкции для Linux'
docker compose exec agent python -m nimbus.client chat demo-new 'Для какой ОС я просил инструкции?'
docker compose exec agent python -m nimbus.client chat demo 'Подготовь обращение по сервису search. Тема: Файл не найден. Описание: Поиск не находит файл report.csv. Приоритет P3.'
```

Подставьте идентификатор из события `proposal` вместо `PROPOSAL_ID`:

```bash
docker compose exec agent python -m nimbus.client confirm demo PROPOSAL_ID
docker compose exec agent python -m nimbus.client confirm demo PROPOSAL_ID
docker compose exec agent python -m nimbus.client chat denied 'Покажи обращение T200.'
docker compose exec agent python -m nimbus.client memories
docker compose exec agent python -m nimbus.client forget-key client_os
```

Ожидается ответ о тарифе Team с источником `upload_limits:2`, проверка статуса через API, использование Linux в новом диалоге, одинаковый ticket_id при повторном подтверждении и отказ в доступе к чужому обращению. По умолчанию CLI работает от Alice. Параметр `--user` перед подкомандой выбирает учебного пользователя.

## Реализация

- `nimbus/api/agent.py`, `nimbus/api/domain.py`: два FastAPI-сервиса.
- `nimbus/agent/engine.py`: цикл LLM, схемы инструментов, подтверждение, повторы, трассировка.
- `nimbus/agent/retrieval.py`: индексация и поиск. `nimbus/storage/state.py`: диалоги, запросы и память.
- `nimbus/storage/schema.sql`: схемы `agent` и `domain`. `nimbus/models.py`: клиенты моделей.
- `conf/`: Hydra-конфигурации. `prompts/system_v1.txt` и `prompts/system_v2.txt`: версии системной подсказки. `data/`: исходные данные.
- `nimbus/evaluate.py`, `tests/`, `results/`, `reports/REPORT.md`: оценка, тесты, доказательства и отчёт.

RAG индексирует действующие public-документы, хранит идентификатор, версию, текст и вектор чанка. Обновление индекса транзакционное. Импортированные заметки могут быть найдены, но их текст блокируется перед передачей модели. Baseline использует cosine similarity, candidate использует лексическое переранжирование тех же кандидатов.

Bearer-токен определяет пользователя и организацию. Инструменты валидируют аргументы и результаты. Модель не выбирает произвольный URL или SQL. Предложение обращения привязано к пользователю, диалогу, содержимому и идентификатору. Для подтверждения требуется отдельный API-запрос. Ключ идемпотентности связан с предложением. Память фильтруется по владельцу, актуальности и признаку удаления. Второй активный запрос того же диалога получает 409.

SSE разделяет `start`, `text`, `proposal`, `error`, `finish`. Состояние доступно через `GET /requests/{request_id}`. Ограничены шаги, повторы, время и параллелизм. Незавершённые ответы не сохраняются как завершённая история. Трассы хранятся в PostgreSQL, TTFT определяется по первому непустому тексту. Настроенные секреты и Bearer-токены очищаются при сохранении трассы и формировании трассы вызовов инструментов. Экспорт рассчитан на синтетические данные задания, а не на реальные клиентские данные.

При недостатке информации повторный поиск ограничен. Если агент продолжает только поиск после исчерпания попыток и ранее получил результат поиска, он может завершить запрос с объяснением недостаточности данных. Ошибки API различаются по кодам `provider_rate_limit`, `provider_timeout`, `provider_connection_error` и `provider_error`. Внутренние ошибки обозначаются `agent_error`.

## Проверки

`make test` запускает автоматические проверки с имитатором моделей и тестовым транспортом domain API. Последний прогон актуальных исходников: **12 passed in 10.18s**. Дополнительно проверены ограничение повторного поиска, классификация ошибок провайдера, обновление индекса, очистка трасс, HTTP 409 и отмена SSE через настоящий HTTP-сервер. Финальная команда make release-check завершилась успешно с пересборкой образов.

Если Docker Registry временно недоступен, после подготовки тестовой БД можно использовать существующий образ и подмонтировать текущие исходники:

```bash
docker compose run --rm --no-deps \
  -e POSTGRES_DB=nimbusdesk_test \
  -v "$PWD/nimbus:/app/nimbus:ro" \
  -v "$PWD/tests:/app/tests:ro" \
  agent python -m pytest -q
```

Это не заменяет проверку сборки.

### Проверка чистого клона

Сборка и запуск проверены в отдельном Compose-проекте с пустой БД, в том числе после последних изменений. Лог финального запуска: [fresh_clone_check.txt](results/fresh_clone_check.txt). Хеши данных, конфигураций подсказок, lock-файла и идентификаторы образов: [provenance.txt](results/provenance.txt). Для повторения из чистого клона настройте .env по инструкции выше. Для изоляции от работающего основного стенда можно выполнить:

```bash
export COMPOSE_PROJECT_NAME=nimbusdesk-fresh
docker compose build agent domain
docker compose up -d --wait db
make schema
make seed
docker compose up -d domain
FRESH_AGENT=$(docker compose run -d --no-deps agent)
```

После запуска Uvicorn проверьте состояние внутри контейнера (порты не публикуются):

```bash
docker exec "$FRESH_AGENT" python -c \
  'import httpx; print(httpx.get("http://localhost:8000/health").json())'
```

В ходе проверки создано тестовое обращение через domain API и сохранена история диалога через функции хранилища. Повторный `make seed` сохранил обращение, перезапуск агента сохранил две реплики истории. Корпус повторно проиндексирован без дубликатов: 27 документов, 19 чанков.

Для удаления **только временного стенда** после проверки:

```bash
docker rm -f "$FRESH_AGENT"
docker compose -p nimbusdesk-fresh down -v --remove-orphans
unset COMPOSE_PROJECT_NAME
```

Не используйте имя временного проекта для основного стенда.

## Эксперименты

Основное сравнение выполнено на одной модели `openai/gpt-oss-20b` с подсказкой v1. Отличается только стратегия поиска: cosine или hybrid. Для регрессионной проверки использована подсказка v2. По результатам строгого сравнения выбрана стратегия baseline. Подсказка v2 является последующей исследовательской доработкой приложения. Полное сравнение baseline и candidate выполнено с v1.

Укажите `LLM_MODEL=openai/gpt-oss-20b` в `.env` и выполните:

```bash
make build
make eval-db
make eval CONFIG=baseline OUTPUT=results/baseline/eval_replay.json
make eval CONFIG=candidate OUTPUT=results/candidate/eval_replay.json
```

По умолчанию цель eval использует `PROMPT_PATH=prompts/system_v1.txt`. Для проверки обновлённой подсказки можно задать `PROMPT_PATH=prompts/system_v2.txt` и отдельный OUTPUT. Файл `results/regression_v2/eval.json` содержит шесть целевых сценариев, повторённых после первого сравнения. Дополнительный прогон `results/final_regression/eval.json` на baseline с v2 подтверждает исправление eval-23 на настоящей модели. Eval-02 по-прежнему не полностью соответствует обязательным фактам. Полный повтор на текущем коде может отличаться от исторического прогона, в частности из-за включённых повторов запросов к LLM и недетерминированности внешней модели.

Не запускайте оценки одновременно. Они используют общую выделенную БД и сбрасывают её экспериментальное состояние между сценариями. Оценка использует реальную LLM и domain API через ASGITransport внутри раннера. В основном стенде domain API работает как отдельный HTTP-сервис. Перезапуск в раннере моделируется пересозданием клиентов моделей. Реальный перезапуск проверялся отдельно.

### Нагрузка через HTTP и SSE

Для нагрузки использована отдельная доступная без оплаты модель `qwen/qwen3.8-27b`. Оба уровня параллелизма выполнялись на ней с baseline. Для воспроизведения исторической серии убедитесь, что в `compose.load.yaml` для agent задана эта модель. Для использования той же версии подсказки задайте в environment агента также `PROMPT_PATH: prompts/system_v1.txt`. Запустите сервис и раннер с одинаковым Compose override:

```bash
CONFIG=baseline docker compose -f docker-compose.yml -f compose.load.yaml up -d --build
for i in $(seq 1 30); do make health && break; sleep 1; done
docker compose -f docker-compose.yml -f compose.load.yaml run --rm --no-deps \
  --user "$(id -u):$(id -g)" -e POSTGRES_DB=nimbusdesk_eval \
  -v "$PWD/results:/app/results" \
  agent python -m nimbus.evaluate --config baseline --load 1
docker compose -f docker-compose.yml -f compose.load.yaml run --rm --no-deps \
  --user "$(id -u):$(id -g)" -e POSTGRES_DB=nimbusdesk_eval \
  -v "$PWD/results:/app/results" \
  agent python -m nimbus.evaluate --config baseline --load 4
```

Перед нагрузочным повтором сохраните копии `results/baseline/load_1.json` и `load_4.json`, поскольку они перезаписываются. HTTP-запросы поступают на запущенный агент в отдельных диалогах. В нагрузке нет операций создания обращений. Начальные внутренние измерения сохранены отдельно в `results/load_initial/`. Все пять ошибок серии HTTP/SSE при параллелизме 4 классифицированы как RateLimitError по сохранённым трассам: `results/baseline/load_4_provider_errors.txt`.

Ограничение экспериментов связано с бесплатными квотами внешнего LLM API. Модели подбирались среди доступных без покупки API-кредитов. Внутри каждого сравнения модель фиксирована. Ошибки провайдера сохранены в результатах, а измерения разных моделей не объединяются. В отчёте сравниваются качество и задержки baseline и candidate на одной модели. Покупка API-кредитов не потребовалась. Расчёт стоимости на платном тарифе не выполнен, поскольку исходные файлы не содержат метрик потребления токенов.

[Отчёт](reports/REPORT.md) содержит методику, результаты, разбор двух трасс и ограничения. Автоматические контрактные тесты используют тестовые зависимости без обращения к внешней LLM. Исторические результаты оценки сохранены до последних инфраструктурных исправлений. Примеры трасс из основного эксперимента: [ответ с источником](results/traces/rag_20b.json) и [восстановление после потери ответа](results/traces/recovery_20b.json).
