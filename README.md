# Email Tunnel 5.0

![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)
![Gemini](https://img.shields.io/badge/AI-Google%20Gemini-4285F4?logo=google&logoColor=white)
![Telegram](https://img.shields.io/badge/Panel-Telegram%20Bot-26A5E4?logo=telegram&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

**Email Tunnel** — self-hosted шлюз между электронной почтой (IMAP/SMTP) и **Google Gemini**, управляемый через Telegram-панель владельца. Вы отправляете письмо (текст и/или изображения) на выделенный ящик и получаете ответ от нейросети прямо в ответном письме.

## Архитектура

```mermaid
flowchart LR
    User([Отправитель]) -->|Email| Mail[(IMAP / SMTP)]
    Mail <--> Main[main.py]
    Main <--> Gemini[gemini.py / Google Gemini]
    Main <--> Storage[(storage.py / data/*.json)]
    Storage <--> Bot[bot.py / Telegram-панель]
    Owner([Владелец]) <--> Bot
```

`main.py` и `bot.py` полностью разделены и общаются только через потоко- и межпроцессно-безопасное хранилище `data/` (блокировка `.storage.lock`).

## Основные возможности

### Почтовый шлюз (`main.py`, `mail.py`, `gemini.py`)
- **Работа с текстом и изображениями:** извлечение `text/plain` и вложений `image/*` из входящих писем.
- **Оптимизация под Gemini:** используется SDK `google-genai` (по умолчанию `gemini-3.5-flash-lite`), обрезка лишних пробелов и ограничение длины промпта для экономии токенов.
- **Анти-LaTeX:** автоматическое преобразование базовой LaTeX-разметки (`\frac`, `\sqrt`, греческие буквы, операторы) в читаемый Unicode-текст без изменения блоков кода.
- **Защита от почтовых петель:** игнорирование собственных писем и заголовков `Auto-Submitted` / `X-Auto-Response-Suppress`.
- **Двухфазное удаление:** обработанные письма помечаются `\Deleted` и удаляются через `EXPUNGE`.
- **Белый и чёрный списки:** неизвестные отправители попадают в очередь уведомлений Telegram, заблокированным отправляется ответное письмо об отказе.

### Telegram-панель владельца (`bot.py`)
Доступ ограничен строго по `OWNER_ID`. Вся навигация построена вокруг единой нижней панели: **`[ 📊 Обзор ]` `[ 👥 Адреса ]` `[ ⚙️ Система ]`**.

- **📊 Обзор:** KPI (запросы, успех, ошибки, фото, средняя задержка), выбор периода (`Сегодня` / `7 дн` / `30 дн` / `Всё`), выровненные моноширинные графики динамики, статистика по часам и топ адресов.
- **👥 Адреса:** управление белым списком, подписи контактов, поиск (по адресам, истории и заметкам), массовый импорт, карточка контакта с историей, экспорт истории контакта в Markdown, блокировка (`🚫 Забанить`).
- **⚙️ Система:**
  - файловый менеджер для кода проекта и отдельный раздел для `data/` (просмотр, скачивание, обновление с проверкой синтаксиса, бэкапы и откат; `bot.py` защищён от изменений);
  - управление бан-листом, заметки владельца, логи событий и системный статус (`uptime`, размер `data/`, диск);
  - тестовый запрос к Gemini, ZIP-бэкап `data/*.json`, экспорт истории в CSV, очистка записей старше 30 дней;
  - полный сброс данных с подтверждением фразой `удалить`.
- **Уведомления о новых отправителях:** фоновый опрос очереди `pending_add.json` каждые 3 секунды с кнопками **«✅ Принять»** и **«🚫 Отклонить»**.

## Структура проекта

```text
Email_tunnel/
├── main.py                # Почтовый цикл (IMAP/SMTP ↔ Gemini ↔ storage)
├── bot.py                 # Telegram-панель владельца
├── gemini.py              # Обёртка над Google Gemini API + анти-LaTeX
├── mail.py                # Работа с IMAP/SMTP, парсинг писем и вложений
├── storage.py             # Единое JSON-хранилище с межпроцессной блокировкой
├── settings.example.py    # Шаблон конфигурации
├── requirements.txt       # Зависимости Python
├── .backups/              # Автоматические бэкапы изменённых через бота файлов
└── data/                  # Рабочие данные (не коммитить в Git!)
    ├── senders.json       # Доверенные отправители и подписи
    ├── banned.json        # Чёрный список
    ├── history.json       # История запросов и ответов
    ├── stats.json         # Суточная и общая статистика
    ├── notified.json      # Уведомлённые неизвестные адреса
    ├── pending_add.json   # Очередь новых отправителей для bot.py
    ├── pending_reject.json# Очередь писем об отказе для main.py
    └── notes.json         # Заметки владельца
```

## Быстрый старт

### 1. Клонирование и виртуальное окружение

```bash
git clone [https://github.com/](https://github.com/)<your-username>/Email_tunnel.git
cd Email_tunnel
python3 -m venv .venv
source .venv/bin/activate
```

### 2. Установка зависимостей

```bash
pip install -U google-genai pyTelegramBotAPI
```

> **Важно:** проект использует новый пакет **`google-genai`** (а не устаревший `google-generativeai`).

### 3. Конфигурация

Скопируйте шаблон конфигурации и заполните свои данные:

```bash
cp settings.example.py settings.py
```

Основные параметры в `settings.py`:

```python
# Telegram
TG_BOT_TOKEN = "123456:ABC-DEF..."
OWNER_ID = 123456789

# Gemini
GEMINI_API_KEY = "AIzaSy..."
GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_MAX_PROMPT_CHARS = 12000
GEMINI_MAX_OUTPUT_TOKENS = 2048

# Почта (IMAP / SMTP)
EMAIL_ADDRESS = "your_tunnel@example.com"
EMAIL_PASSWORD = "your_app_password"
IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

# Интервал проверки почты (сек)
POLL_INTERVAL_SEC = 10
```

> Для Gmail используйте **пароль приложения** (App Password), а не основной пароль от аккаунта.

### 4. Запуск

Запустите оба процесса в отдельных терминалах (или как systemd-сервисы):

```bash
# Терминал 1 — почтовый цикл
python main.py

# Терминал 2 — Telegram-панель
python bot.py
```

После запуска откройте своего Telegram-бота и отправьте `/start`.

## Команды Telegram-бота

| Команда | Описание |
| :--- | :--- |
| `/start`, `/menu`, `/help` | Очистить чат и открыть главный экран **Обзор** |
| `/stats` | Статистика и графики |
| `/list` | Список доверенных адресов |
| `/files` | Файловый менеджер проекта |
| `/get <файл>` | Скачать файл проекта |
| `/write <файл>` | Обновить или создать файл текстом/документом |
| `/cancel` | Отменить текущее действие |

## Безопасность

- Никогда не коммитьте **`settings.py`** и содержимое папки **`data/`** в публичный репозиторий — убедитесь, что они добавлены в `.gitignore`.
- Файл `bot.py` защищён от чтения, перезаписи и удаления через самого бота.

## Лицензия

Проект распространяется под лицензией [MIT](LICENSE).