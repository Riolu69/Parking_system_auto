<p align="center">
  <img src="static/lesnaya_logo.svg" alt="Логотип" width="140" />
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
* `parking.db` — локальная база данных SQLite.
* `venv/` — виртуальное окружение Python на сервере.

## Запуск и обслуживание на сервере

Рабочая директория: `/opt/parking_system`.

### Проверка статуса, перезапуск и проверка API

    cd /opt/parking_system
    systemctl status parking.service --no-pager -l
    systemctl restart parking.service
    ./venv/bin/python -m py_compile app/services.py app/api.py app/bot.py
    curl -sS -o /dev/null -w "/api/settings -> HTTP %{http_code}\n" http://127.0.0.1:8000/api/settings
    curl -sS -o /dev/null -w "/api/cameras -> HTTP %{http_code}\n" http://127.0.0.1:8000/api/cameras

### Очистка пользователей и освобождение слотов RTU5024

    cd /opt/parking_system
    cp parking.db "/tmp/parking_backup_$(date +%F_%H-%M-%S).db"
    systemctl restart parking.service

## Видеонаблюдение

1. Камеры (`name`, `location`, `stream_url`) настраиваются в админке.
2. Просмотр доступен только при активном оплаченном доступе к парковке.
3. На сайте плеер открывается в модальном окне «Видеонаблюдение», а в боте — через кнопку «Видеонаблюдение» с переходом во встроенный WebApp-кабинет.
4. Для перехода на постоянные потоки с регистратора или камер (например, HiWatch) достаточно обновить `stream_url` в настройках камер в админке.
