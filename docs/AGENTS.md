# Карта документации

Центральный индекс живых документов репозитория. Все исторические планы, журналы закрытых кампаний и старые ревью удалены из рабочего дерева и сохранены в истории git.

## Живые документы

| Файл | Назначение | Когда читать или обновлять |
|---|---|---|
| [AGENTS.md](../AGENTS.md) | Корневые правила для агентов, инварианты и указатели контекста | Всегда загружен; менять только при изменении глобальных правил или указателей |
| [PRODUCT.md](../PRODUCT.md) | Продуктовая модель, границы Telegram/Mini App, принципы UI | Перед изменением пользовательских сценариев или копирайта |
| [README.md](../README.md) | Краткое описание проекта и быстрый старт | При изменении команд установки или запуска |
| [docs/ARCHITECTURE.md](ARCHITECTURE.md) | Архитектура системы (`§§1-20`): модули, planner, journal, recovery, live mode | Перед изменением бэкенда; путь и номера `§§1-20` сохранять (ссылки из докстрингов `src/`) |
| [docs/ASTER_API_RESEARCH_2026-08.md](ASTER_API_RESEARCH_2026-08.md) | Проверенный справочник Aster Futures V3 API, кодов ошибок и комиссий | При работе с `src/copytradeaster/aster/`, подписями или учётом комиссий |
| [docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md](EXTERNAL_FOLLOWER_CLOSE_POLICY.md) | Политика внешнего закрытия фолловера и durable latch (`#60` до `#62`) | Перед изменением `external_close.py`, `coordinator.py` или `reconciler.py` |
| [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) | Единый дом текущих счётчиков тестов, статуса E2E и реестра багов (`#1` до `#27`) | Обновлять после значимых прогонов; счётчики не дублировать в других файлах |
| [docs/SIMPLIFICATION_ALMANAC.md](SIMPLIFICATION_ALMANAC.md) | Альманах упрощённой архитектуры, карта миграции модулей и гайд синхронизации для внешних веток | При рефакторинге, добавлении модулей или синхронизации downstream-веток с `main` |
| [docs/reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md](reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md) | Отчёт предмайнетной кампании 2026-11: `SEC-01..18`, `B1..B8`, `S1..S6`, `phase3-fix1..5`, 34/34 `FLAT-ALL` | Справка по закрытому предмайнетному hardening и оценке Bend 2.0.40 |
| [miniapp/AGENTS.md](../miniapp/AGENTS.md) | Карта фронтенда, live-клиент, кэш ресурсов и контракты тестов | Перед правками в `miniapp/` |
| [miniapp/README.md](../miniapp/README.md) | Локальный запуск Mini App и настройка WalletConnect | При изменении dev-запуска или переменных сборки Mini App |
| [tests/AGENTS.md](../tests/AGENTS.md) | Контракты тестовых сьютов, фейки, формат `wallet.txt` и live-протокол | Перед добавлением или запуском тестов |
| [scripts/AGENTS.md](../scripts/AGENTS.md) | Операционные скрипты, гейты безопасности, DNS/DoH и рецепт продления агентов | Перед запуском или изменением скриптов в `scripts/` |

## Визуальные эталоны Mini App (бинарные артефакты)

| Каталог | Содержимое |
|---|---|
| `docs/reports/acceptance-p27/` | 12 PNG скриншотов ручной приёмки в Telegram WebView (все вкладки, Settings, Pause/Resume) |
| `docs/reports/acceptance-s3/` | 20 PNG скриншотов production bundle (390x844, история сделок, alias/split/partial, вложенные экраны) |
| `docs/reports/assets/stage3-mini-app/` | 18 файлов: 8 эталонных шаблонов экранов `01` до `08` с промптами и 2 контрольных скриншота |

## Конвенции поддержки документации

- Один дом на каждый факт: актуальные счётчики тестов хранятся только в [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md), карта документации только в этом файле.
- Язык: корневой `AGENTS.md`, вложенные `miniapp|tests|scripts/AGENTS.md` и `docs/SIMPLIFICATION_ALMANAC.md` ведутся на английском; продуктовые и архитектурные документы в `docs/` и `README.md` ведутся на русском.
- Перед коммитом документации проверяйте все три гейта:

```bash
uv run python scripts/check_doc_links.py --strict
uv run python scripts/check_doc_budgets.py
uv run python scripts/check_doc_facts.py
```
