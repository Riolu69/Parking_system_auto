<p align="center">
  <img src="static/lesnaya_logo.svg" alt="Лесная Парковка" width="320" />
</p>

# Parking System Auto

Система управления парковкой с веб-интерфейсом, админ-панелью, Telegram-ботом, контролем доступа через контроллер **RTU5024** и разделом **видеонаблюдения** для клиентов с активной оплатой.

## Основные возможности

* **Клиентский веб-интерфейс (`static/index.html`)** — просмотр свободных мест и тарифов, оформление доступа, привязка автомобилей, проверка статуса по телефону, промокоды, дополнительные услуги и модальное окно **«Видеонаблюдение»** с плеером при активной оплате.
* **Telegram-бот (`app/bot.py`)** — главное меню с тарифами и оплатой, добавлением машины, промокодами и кнопкой **«Видеонаблюдение»**, проверка активного доступа, вывод точек установки камер и запуск встроенного WebApp-плеера при настроенном HTTPS `WEBAPP_URL`.
* **Административная панель (`/admin`)** — управление настройками системы, тарифами, промокодами, пользователями, автомобилями, заказами, слотами RTU5024 и списком камер (`name`, `location`, `stream_url`).
* **Бэкенд и база данных (`app/api.py`, `app/services.py`, `app/database.py`)** — FastAPI на Uvicorn (`systemd`-сервис `parking.service`), SQLite (`parking.db` через `sqlite+aiosqlite`) и работа со слотами RTU5024.

## Структура проекта

* `app/` — API, бизнес-логика, модели БД и Telegram-бот.
* `static/index.html` — клиентский интерфейс, модальные окна и админка.
* `static/manifest.json` — PWA-манифест (`name`, `theme_color`, иконка).
* `modem_worker.py` — отдельный процесс: держит COM-порт модема и рассылает SMS-команды RTU5024.
* `parking.db` — локальная база данных SQLite.
* `venv/` — виртуальное окружение Python на сервере.

## Переменные окружения (`.env`)

Файл читается и приложением (`app/config.py`), и воркером (`modem_worker.py`).

| Переменная | Обязательна | Описание |
|---|---|---|
| `DATABASE_URL` | да | `sqlite+aiosqlite:///./parking.db` или `postgresql+asyncpg://...` |
| `ADMIN_WEB_PASSWORD` | да | Пароль админки (`X-Admin-Password`). Минимум 8 символов, не из списка стандартных |
| `PAYMENT_ADMIN_PASSWORD` | да | Отдельный пароль для раздела платежей. Не должен совпадать с `ADMIN_WEB_PASSWORD` |
| `WORKER_API_TOKEN` | да | Bearer-токен для `/api/internal/sms/*`. Тот же, что у `modem_worker.py` |
| `RTU_PASSWORD` | да | Цифровой пароль SMS-команд RTU5024 (заводской `1234` отклоняется) |
| `RTU_PHONE` | — | Номер SIM-карты контроллера, по умолчанию `+79990000000` |
| `BOT_TOKEN` | — | Токен Telegram-бота. Если пусто — сайт работает без бота |
| `ADMIN_TELEGRAM_IDS` | — | ID администраторов бота через запятую (перекрывается значением из админки) |
| `PUBLIC_BASE_URL` | — | Публичный адрес сайта; используется для `return_url` платёжных провайдеров и ссылки на оферту |
| `WEBAPP_URL` | — | HTTPS-адрес WebApp для кнопки в боте |
| `BOT_PROXY` | — | Прокси для Telegram API (если нужен) |
| `ENFORCE_SECURE_CONFIG` | — | `true` по умолчанию: запрещает небезопасные пароли и заводской `RTU_PASSWORD` |
| `MODEM_PORT` | — | COM-порт модема для воркера, например `COM3` или `/dev/ttyUSB0` |
| `WORKER_API_URL` | — | Базовый URL API для воркера, по умолчанию `http://127.0.0.1:8000/api/internal/sms` |

Пример минимального `.env`:

    DATABASE_URL=sqlite+aiosqlite:///./parking.db
    ADMIN_WEB_PASSWORD=ChangeMe_Admin1
    PAYMENT_ADMIN_PASSWORD=ChangeMe_Pay1
    WORKER_API_TOKEN=ChangeMe_Worker1
    RTU_PASSWORD=8241
    RTU_PHONE=+79991234567
    PUBLIC_BASE_URL=https://parking.example.ru
    BOT_TOKEN=

## Запуск и обслуживание на сервере

Рабочая директория: `/opt/parking_system`.

### Проверка статуса, перезапуск и проверка API

    cd /opt/parking_system
    systemctl status parking.service --no-pager -l
    systemctl restart parking.service
    ./venv/bin/python -m py_compile app/services.py app/api.py app/bot.py modem_worker.py
    curl -sS -o /dev/null -w "/api/settings -> HTTP %{http_code}\n" http://127.0.0.1:8000/api/settings
    curl -sS -o /dev/null -w "/api/cameras -> HTTP %{http_code}\n" http://127.0.0.1:8000/api/cameras

### Воркер модема

`modem_worker.py` запускается отдельным процессом (systemd-юнит `parking-worker.service`
или Планировщик задач Windows) и требует заданный `WORKER_API_TOKEN` — без него процесс
сразу завершается с ошибкой в логе, чтобы не работать «вхолостую» с неверным токеном.
При недоступности API воркер уходит в экспоненциальную паузу (до 120 с), а при обрыве
COM-порта завершается, чтобы супервизор перезапустил его с чистым соединением.

    cd /opt/parking_system
    ./venv/bin/python modem_worker.py

### Очистка пользователей и освобождение слотов RTU5024

    cd /opt/parking_system
    cp parking.db "/tmp/parking_backup_$(date +%F_%H-%M-%S).db"
    systemctl restart parking.service

## Видеонаблюдение

1. Камеры (`name`, `location`, `stream_url`) настраиваются в админке; список хранится в настройках (`cameras_json`) и отдаётся клиенту только через `/api/cameras` при подтверждённом доступе.
2. Просмотр доступен только при активном оплаченном доступе к парковке. Ячейка в статусе `pending_add`/`pending_del` (номер ещё не подтверждён модемом) доступа не даёт.
3. На сайте плеер открывается в модальном окне «Видеонаблюдение», а в боте — через кнопку «Видеонаблюдение» с переходом во встроенный WebApp-кабинет.
4. Для перехода на постоянные потоки с регистратора или камер (например, HiWatch) достаточно обновить `stream_url` в настройках камер в админке.

## Проверка после изменений

    python -m py_compile app/*.py modem_worker.py
    node --check <файл с извлечённым inline-JS из static/index.html>

Сквозная проверка API (регистрация → оплата → выдача доступа → видеонаблюдение →
админские ручки → воркер) выполнялась через `fastapi.testclient.TestClient` на временной
SQLite-базе: все «счастливые» пути возвращают `200`, неверный телефон/номер/тариф/дни
и битый `cameras_json` — `400`/`422`, отсутствие пароля — `403`, воркер без токена — `401`,
спам в `/api/support` — `429`.

