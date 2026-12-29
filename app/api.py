import re
import os
from pathlib import Path
import html
from app.payments import create_payment_for_order
import secrets
import segno
import asyncio
import csv
import io
import json
import logging
import time
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from fastapi.responses import HTMLResponse
from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import (
    init_db, async_session, User, Vehicle, SmsQueue, Tariff, Order, PromoCode, RtuSlot, ExtraService, ServiceOrder
)
from app.services import (
    has_active_parking_access, is_valid_phone, is_valid_plate,
    normalize_phone, normalize_plate, register_user_and_car, create_order, confirm_order, reject_order,
    grant_access_days, revoke_access, get_next_sms_task, report_sms_task,
    validate_promo_code, parse_tariff_ids, get_app_settings, set_app_settings,
    get_payment_settings, set_payment_settings, mark_order_paid_by_user,
    process_expired_slots, pop_expiring_slots, queue_open_gate, get_finance_stats,
    set_user_spot, set_vehicle_spot, pop_expired_vehicles_for_check, mark_vehicle_overstay, get_daily_tariff_price, calc_vehicle_debt, create_service_order, get_spots_availability
)
from app.bot import (
    bot, dp, notify_admins_order, notify_user_activated,
    notify_user_expiring, notify_admins_text, send_db_backup_to_admins, broadcast_to_users, notify_admins_support, notify_admins_expired_vehicle
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = STATIC_DIR / "index.html"

logger = logging.getLogger("uvicorn")

worker_state = {
    "last_ping": None,
    "alert_sent": False,
    "last_incoming_sms": None,
    "last_backup_day": None,
}


async def run_bot():
    if bot is None:
        logger.warning("Telegram-бот не сконфигурирован — работает только веб-интерфейс.")
        return
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Telegram-бот запущен.")
        await dp.start_polling(bot, handle_signals=False)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.error(f"Ошибка запуска Telegram-бота: {e}")


async def scheduler_loop():
    while True:
        try:
            async with async_session() as session:
                expired_count = await process_expired_slots(session)
                expired_vehs = await pop_expired_vehicles_for_check(session)
                for ev in expired_vehs:
                    await notify_admins_expired_vehicle(ev)
                if expired_count:
                    logger.info(f"Автоудаление: {expired_count} просроченных ячеек.")

                expiring = await pop_expiring_slots(session)
                for tg_id, valid_until in expiring:
                    await notify_user_expiring(tg_id, valid_until)

            lp = worker_state["last_ping"]
            if lp is not None and (time.time() - lp) > 120 and not worker_state["alert_sent"]:
                worker_state["alert_sent"] = True
                await notify_admins_text("Внимание! Модем RX100-R4 не выходит на связь более 2 минут.")

            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            if now.hour == 3 and worker_state["last_backup_day"] != today_str:
                worker_state["last_backup_day"] = today_str
                await send_db_backup_to_admins()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Ошибка планировщика: {e}")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    async with async_session() as _s:
        _cfg = await get_app_settings(_s)
        _saved = (_cfg.get("bot_admin_ids") or "").strip()
        if _saved:
            settings.ADMIN_TELEGRAM_IDS = _saved
    bot_task = asyncio.create_task(run_bot())
    sched_task = asyncio.create_task(scheduler_loop())
    yield
    sched_task.cancel()
    bot_task.cancel()
    for t in (sched_task, bot_task):
        try:
            await t
        except asyncio.CancelledError:
            pass
    if bot is not None:
        await bot.session.close()


app = FastAPI(title="Parking RTU5024 API", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def verify_worker(authorization: str = Header(None)):
    expected = f"Bearer {settings.WORKER_API_TOKEN}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="Invalid worker token")


def verify_admin(x_admin_password: str = Header(None)):
    if not x_admin_password or not secrets.compare_digest(x_admin_password, settings.ADMIN_WEB_PASSWORD):
        raise HTTPException(status_code=403, detail="Invalid admin password")


def verify_payment_admin(x_payment_password: str = Header(None)):
    if not x_payment_password or not secrets.compare_digest(x_payment_password, settings.PAYMENT_ADMIN_PASSWORD):
        raise HTTPException(status_code=403, detail="Неверный пароль раздела платежей")


def _check_phone(phone: str) -> str:
    if not is_valid_phone(phone):
        raise HTTPException(status_code=400, detail="Укажите корректный номер телефона (+7 XXX XXX-XX-XX)")
    return normalize_phone(phone)


def _check_plate(plate: str) -> str:
    if not is_valid_plate(plate):
        raise HTTPException(status_code=400, detail="Укажите корректный госномер автомобиля")
    return normalize_plate(plate)


def parse_date_end(date_str: str | None) -> datetime | None:
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str.strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    except ValueError:
        raise HTTPException(status_code=400, detail="Неверный формат даты (ожидается ГГГГ-ММ-ДД)")


class RegisterReq(BaseModel):
    phone: str = Field(max_length=32)
    plate_number: str = Field(max_length=20)
    tariff_id: int
    car_model: str | None = Field(default=None, max_length=100)
    full_name: str | None = Field(default=None, max_length=100)
    promo_code: str | None = Field(default=None, max_length=50)


class PaymentSettingsReq(BaseModel):
    pay_provider: str = "manual"
    pay_auto_renew: str = "0"
    yk_shop_id: str = ""
    yk_secret_key: str = ""
    rk_login: str = ""
    rk_pass1: str = ""
    rk_pass2: str = ""
    tb_terminal_key: str = ""
    tb_password: str = ""
    cp_public_id: str = ""
    cp_api_secret: str = ""


class SettingsReq(BaseModel):
    sbp_phone: str = Field(default="", max_length=32)
    sbp_bank: str = Field(default="", max_length=100)
    sbp_recipient: str = Field(default="", max_length=100)
    gate_phone: str = Field(default="", max_length=32)
    bot_username: str = Field(default="", max_length=64)
    max_spots: int = 200
    description_enabled: bool = False
    description_text: str = Field(default="", max_length=5000)
    contract_text: str = Field(default="", max_length=20000)
    privacy_text: str = Field(default="", max_length=20000)
    requisites_text: str = Field(default="", max_length=20000)
    bot_admin_ids: str | None = Field(default=None, max_length=1000)
    cameras_json: str | None = Field(default=None, max_length=20000)


class TariffCreateReq(BaseModel):
    name: str
    price: int
    days: int = 1
    is_night: bool = False
    is_active: bool = True
    description: str = ""


class TariffUpdateReq(TariffCreateReq):
    pass


class SupportReq(BaseModel):
    text: str = Field(max_length=2000)
    phone: str | None = Field(default=None, max_length=32)
    telegram_id: int | None = None
    full_name: str | None = Field(default=None, max_length=100)


class PromoReq(BaseModel):
    code: str
    discount_percent: int
    valid_until: str | None = None
    target_audience: str = "all"
    tariff_ids: list[int] = []
    max_uses: int | None = Field(default=None, ge=1, le=1000000)
    used_count: int = Field(default=0, ge=0)


class GrantReq(BaseModel):
    user_id: int
    days: int = 30


class RevokeReq(BaseModel):
    user_id: int


class SpotUpdateReq(BaseModel):
    spot: str = Field(default="", max_length=50)


class ExtraServiceReq(BaseModel):
    name: str
    price: int
    description: str = ""
    is_active: bool = True


class ServiceOrderReq(BaseModel):
    service_id: int
    phone: str = Field(max_length=32)
    spot: str = Field(default="", max_length=50)
    comment: str = Field(default="", max_length=500)


class BroadcastReq(BaseModel):
    text: str


class SmsReportReq(BaseModel):
    status: str
    error_msg: str | None = None


class IncomingSmsReq(BaseModel):
    sender: str
    text: str


# --- Простое ограничение частоты для публичных ручек (защита от спама в Telegram админов) ---
_rate_buckets: dict[str, list[float]] = {}

# Верхняя граница количества камер, принимаемых из админки.
MAX_CAMERAS = 50


def _rate_limit(key: str, limit: int, window_sec: int = 300):
    now = time.time()
    bucket = [t for t in _rate_buckets.get(key, []) if now - t < window_sec]
    if len(bucket) >= limit:
        _rate_buckets[key] = bucket
        raise HTTPException(status_code=429, detail="Слишком много запросов. Попробуйте позже.")
    bucket.append(now)
    _rate_buckets[key] = bucket


# HTML отдаём с запретом кэширования: иначе после обновления файла браузер
# продолжает показывать старую версию интерфейса (в т.ч. админки) из кэша.
_NO_STORE_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}


@app.get("/")
async def index():
    return FileResponse(INDEX_FILE, headers=_NO_STORE_HEADERS)


def _extract_default_contract_text() -> str:
    try:
        raw = INDEX_FILE.read_text(encoding="utf-8")
        m = re.search(r"Настоящий документ является публичной офертой.*?(?=</textarea>|`;|'\s*\+)", raw, flags=re.S)
        if m:
            txt = m.group(0).replace("\\n", "\n").strip()
            return html.unescape(txt)
    except Exception:
        pass
    return (
        "Настоящий документ является публичной офертой и определяет порядок предоставления "
        "доступа на парковку и размещения транспортного средства (ТС) Пользователя на условиях выбранного тарифа."
    )


@app.get("/api/contract")
async def api_contract():
    async with async_session() as session:
        cfg = await get_app_settings(session)
    custom = (cfg.get("contract_text") or "").strip()
    text = custom if custom else _extract_default_contract_text()
    return {
        "title": "Договор аренды (публичная оферта)",
        "text": text,
        "recipient": cfg.get("sbp_recipient") or "Парковка",
        "phone": cfg.get("sbp_phone") or "",
        "bank": cfg.get("sbp_bank") or "",
    }


@app.get("/offer", response_class=HTMLResponse)
async def offer_page():
    async with async_session() as session:
        cfg = await get_app_settings(session)
    custom = (cfg.get("contract_text") or "").strip()
    body_text = custom if custom else _extract_default_contract_text()
    escaped_body = html.escape(body_text).replace("\n", "<br>")
    title = html.escape("Договор аренды (публичная оферта)")
    recipient = html.escape(str(cfg.get("sbp_recipient") or "Парковка"))
    phone = html.escape(str(cfg.get("sbp_phone") or ""))
    bank = html.escape(str(cfg.get("sbp_bank") or ""))

    page = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title}</title>
  <link rel="icon" type="image/png" href="/static/lesnaya_logo.png" />
  <style>
    :root {{
      color-scheme: dark light;
      --bg: #0c140f;
      --card: #152119;
      --text: #eef3ef;
      --muted: #a6b5aa;
      --accent: #38b764;
      --border: rgba(255,255,255,0.12);
    }}
    @media (prefers-color-scheme: light) {{
      :root {{
        --bg: #eef2ef;
        --card: #ffffff;
        --text: #142018;
        --muted: #55655a;
        --accent: #1f7a3e;
        --border: rgba(20,32,24,0.14);
      }}
    }}
    body {{
      margin: 0;
      padding: 24px 16px 48px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.55;
    }}
    .wrap {{
      max-width: 780px;
      margin: 0 auto;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 18px;
      padding: 24px;
      box-shadow: 0 12px 32px rgba(0,0,0,0.18);
    }}
    .top {{
      display: flex;
      align-items: center;
      gap: 12px;
      margin-bottom: 18px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border);
    }}
    .top img {{
      width: 38px;
      height: 38px;
      border-radius: 10px;
      object-fit: contain;
    }}
    h1 {{
      font-size: 20px;
      margin: 0;
    }}
    .meta {{
      font-size: 13px;
      color: var(--muted);
      margin-top: 2px;
    }}
    .content {{
      font-size: 14.5px;
      white-space: normal;
    }}
    .actions {{
      margin-top: 24px;
      padding-top: 16px;
      border-top: 1px solid var(--border);
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
    }}
    a.btn {{
      display: inline-block;
      padding: 10px 16px;
      border-radius: 10px;
      background: var(--accent);
      color: #fff;
      text-decoration: none;
      font-weight: 600;
      font-size: 14px;
    }}
    a.btn.secondary {{
      background: transparent;
      color: var(--text);
      border: 1px solid var(--border);
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <img src="/static/lesnaya_logo.png" alt="Логотип" />
      <div>
        <h1>{title}</h1>
        <div class="meta">Исполнитель: {recipient}{f" · {bank}" if bank else ""}{f" · {phone}" if phone else ""}</div>
      </div>
    </div>
    <div class="content">{escaped_body}</div>
    <div class="actions">
      <a class="btn" href="/">На главную</a>
      <a class="btn secondary" href="javascript:window.print()">Печать / PDF</a>
    </div>
  </div>
</body>
</html>"""
    return HTMLResponse(content=page)


@app.get("/admin")
async def admin_page():
    return FileResponse(INDEX_FILE, headers=_NO_STORE_HEADERS)


@app.get("/manifest.json")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.json")


@app.get("/api/qr")
async def api_qr(data: str):
    if not data or len(data) > 512:
        raise HTTPException(status_code=400, detail="Параметр data обязателен (до 512 символов)")
    buf = io.BytesIO()
    segno.make(data).save(buf, kind="svg", scale=6, border=2)
    return Response(content=buf.getvalue(), media_type="image/svg+xml")


@app.get("/api/settings")
async def api_public_settings():
    async with async_session() as session:
        cfg = await get_app_settings(session)
        avail = await get_spots_availability(session)
    # Отдаём только публичные ключи: служебные (bot_admin_ids, cameras, платёжные ключи)
    # не должны попадать в открытый эндпоинт.
    public = {
        "sbp_phone": cfg.get("sbp_phone", ""),
        "sbp_bank": cfg.get("sbp_bank", ""),
        "sbp_recipient": cfg.get("sbp_recipient", ""),
        "gate_phone": cfg.get("gate_phone", ""),
        "bot_username": cfg.get("bot_username", ""),
        "max_spots": cfg.get("max_spots", 200),
        "description_enabled": cfg.get("description_enabled", False),
        "description_text": cfg.get("description_text", ""),
        "requisites_text": cfg.get("requisites_text", ""),
        "contract_text": cfg.get("contract_text", ""),
        "privacy_text": cfg.get("privacy_text", ""),
    }
    return {**public, "free_spots": avail["free_spots"], "used_spots": avail["used_spots"]}


@app.get("/api/gate-contact.vcf")
async def api_gate_vcf():
    async with async_session() as session:
        cfg = await get_app_settings(session)
    phone = cfg["gate_phone"] or settings.RTU_PHONE
    vcf = f"BEGIN:VCARD\nVERSION:3.0\nFN:Шлагбаум Парковка\nTEL;TYPE=CELL:{phone}\nEND:VCARD\n"
    return Response(
        content=vcf,
        media_type="text/vcard; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gate_parking.vcf"'},
    )



@app.get("/api/cameras")
async def api_cameras(phone: str | None = None, telegram_id: int | None = None):
    async with async_session() as session:
        user = None
        if telegram_id is not None:
            res = await session.execute(
                select(User).options(selectinload(User.vehicles), selectinload(User.slot)).where(User.telegram_id == telegram_id)
            )
            user = res.scalar_one_or_none()
        elif phone:
            norm = normalize_phone(phone)
            res = await session.execute(
                select(User).options(selectinload(User.vehicles), selectinload(User.slot)).where(User.phone == norm)
            )
            user = res.scalar_one_or_none()
        if not await has_active_parking_access(session, user):
            raise HTTPException(status_code=403, detail="Видеонаблюдение доступно только при активном оплаченном доступе.")
        cfg = await get_app_settings(session)
        return {"ok": True, "cameras": cfg.get("cameras", [])}

@app.get("/api/tariffs")
async def api_tariffs():
    async with async_session() as session:
        res = await session.execute(select(Tariff).where(Tariff.is_active == True).order_by(Tariff.id))
        return [
            {"id": t.id, "code": t.code, "name": t.name, "price": t.price, "days": t.days, "is_night": t.is_night, "description": t.description or ""}
            for t in res.scalars().all()
        ]


@app.get("/api/promo/{code}")
async def api_check_promo(code: str, phone: str | None = None, tariff_id: int | None = None):
    async with async_session() as session:
        try:
            promo = await validate_promo_code(session, code, phone=phone, tariff_id=tariff_id)
            return {
                "code": promo.code,
                "discount_percent": promo.discount_percent,
                "valid_until": promo.valid_until.strftime("%d.%m.%Y") if promo.valid_until else None,
                "target_audience": promo.target_audience or "all",
                "tariff_ids": parse_tariff_ids(promo.tariff_ids),
            }
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/register")
async def api_register(data: RegisterReq):
    _check_phone(data.phone)
    _check_plate(data.plate_number)
    async with async_session() as session:
        user = await register_user_and_car(
            session,
            phone=data.phone,
            plate_number=data.plate_number,
            car_model=(data.car_model or "").strip() or None,
            full_name=(data.full_name or "").strip() or None,
        )
        norm_pl = normalize_plate(data.plate_number)
        v_res = await session.execute(
            select(Vehicle)
            .where(Vehicle.user_id == user.id, Vehicle.plate_number == norm_pl)
            .order_by(Vehicle.id.desc())
            .limit(1)
        )
        matched_veh = v_res.scalar_one_or_none() or (user.vehicles[-1] if user.vehicles else None)
        try:
            order = await create_order(
                session,
                user.id,
                data.tariff_id,
                data.promo_code,
                vehicle_id=matched_veh.id if matched_veh else None,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        cfg = await get_app_settings(session)
        return_url = (settings.public_base_url or "") + "/" if settings.public_base_url else None
        pay_res = await create_payment_for_order(session, order, return_url=return_url, phone=user.phone)
        # Клиенту нужны только реквизиты для ручного перевода по СБП,
        # поэтому отдаём белый список, а не весь словарь настроек.
        payment_info = {
            "sbp_phone": cfg.get("sbp_phone", ""),
            "sbp_bank": cfg.get("sbp_bank", ""),
            "sbp_recipient": cfg.get("sbp_recipient", ""),
        }
        return {
            "ok": True,
            "user_id": user.id,
            "order_id": order.id,
            "amount": order.amount,
            "promo_code": order.promo_code,
            "discount_percent": order.discount_percent,
            "phone": user.phone,
            "payment": payment_info,
            "pay_provider": pay_res["provider"],
            "payment_url": pay_res["payment_url"],
            "payment_error": pay_res["error"],
        }


@app.post("/api/orders/{order_id}/paid")
async def api_order_paid_by_user(order_id: int):
    async with async_session() as session:
        try:
            order = await mark_order_paid_by_user(session, order_id)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    await notify_admins_order(order)
    return {"ok": True}


@app.get("/api/status/{phone}")
async def api_status(phone: str, plate: str | None = None):
    """Статус клиента.

    Без параметра plate отдаются только служебные данные (статус доступа и срок),
    а персональные сведения по автомобилям — только при совпадении госномера.
    """
    norm = _check_phone(phone)
    async with async_session() as session:
        res = await session.execute(
            select(User)
            .options(selectinload(User.vehicles), selectinload(User.slot))
            .where(User.phone == norm)
        )
        user = res.scalar_one_or_none()
        cfg = await get_app_settings(session)
        daily_price = await get_daily_tariff_price(session)
        if not user:
            raise HTTPException(status_code=404, detail="Номер не найден")
        norm_plate = normalize_plate(plate) if plate else ""
        vehicles = [v for v in user.vehicles if not norm_plate or v.plate_number == norm_plate]
        return {
            "phone": user.phone,
            "vehicles": [
                {
                    "id": v.id,
                    "plate": v.plate_number,
                    "model": v.car_model,
                    "spot": v.spot_label,
                    "overstay_status": getattr(v, "overstay_status", "none"),
                    "debt_days": calc_vehicle_debt(v, daily_price)[0],
                    "debt_amount": calc_vehicle_debt(v, daily_price)[1],
                    "valid_until": v.valid_until.strftime("%d.%m.%Y %H:%M") if v.valid_until else None,
                }
                for v in vehicles
            ],
            "slot": {
                "number": user.slot.slot_number,
                "spot": user.slot.spot_label,
                "status": user.slot.status,
                "valid_until": user.slot.valid_until.strftime("%d.%m.%Y %H:%M") if user.slot.valid_until else None,
            } if user.slot else None,
        }


@app.post("/api/support")
async def api_support(data: SupportReq):
    txt = data.text.strip()
    if not txt:
        raise HTTPException(status_code=400, detail="Введите текст сообщения")
    tg_id = data.telegram_id
    phone = normalize_phone(data.phone) if data.phone else ""
    full_name = (data.full_name or "").strip()
    _rate_limit(f"support:{phone or tg_id or 'anon'}", limit=5)
    async with async_session() as session:
        user = None
        if tg_id:
            res = await session.execute(select(User).where(User.telegram_id == tg_id))
            user = res.scalar_one_or_none()
        elif phone:
            res = await session.execute(select(User).where(User.phone == phone))
            user = res.scalar_one_or_none()
        if user:
            tg_id = tg_id or user.telegram_id
            phone = phone or user.phone
            full_name = full_name or (user.full_name or "")
    await notify_admins_support(text=txt, user_tg_id=tg_id, phone=phone, full_name=full_name)
    return {"ok": True}


@app.get("/api/extra-services")
async def api_extra_services():
    async with async_session() as session:
        res = await session.execute(select(ExtraService).where(ExtraService.is_active == True).order_by(ExtraService.id))
        return [{"id": x.id, "name": x.name, "price": x.price, "description": x.description or ""} for x in res.scalars().all()]


@app.post("/api/extra-services/order")
async def api_create_service_order(data: ServiceOrderReq):
    _check_phone(data.phone)
    _rate_limit(f"xsvc:{normalize_phone(data.phone)}", limit=5)
    async with async_session() as session:
        try:
            order = await create_service_order(session, data.service_id, data.phone, data.spot, data.comment)
            cfg = await get_app_settings(session)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    return {
        "ok": True,
        "order_id": order.id,
        "amount": order.amount,
        "payment": {
            "sbp_phone": cfg.get("sbp_phone", ""),
            "sbp_bank": cfg.get("sbp_bank", ""),
            "sbp_recipient": cfg.get("sbp_recipient", ""),
        },
    }


@app.post("/api/extra-services/orders/{order_id}/paid")
async def api_service_order_paid(order_id: int):
    async with async_session() as session:
        res = await session.execute(
            select(ServiceOrder)
            .options(selectinload(ServiceOrder.service))
            .where(ServiceOrder.id == order_id)
        )
        order = res.scalar_one_or_none()
        if not order:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        if order.status != "pending":
            # Повторное нажатие «Я оплатил» не должно дублировать уведомление админам.
            return {"ok": True, "already": True}
        _rate_limit(f"xsvc-paid:{order.id}", limit=3)
        order.status = "paid_by_user"
        await session.commit()
        svc_name = order.service.name if order.service else f"Услуга #{order.service_id}"
        phone = order.phone
        spot = order.spot or "—"
        comment = order.comment or "—"
        amount = order.amount

    await notify_admins_text(
        f"Оплата доп. услуги · Заказ #{order_id}\n"
        f"Услуга: {svc_name} ({amount} ₽)\n"
        f"Телефон: +{phone}\n"
        f"Место: {spot}\n"
        f"Комментарий: {comment}"
    )
    return {"ok": True}


# --- Админка ---
@app.get("/api/admin/stats", dependencies=[Depends(verify_admin)])
async def admin_stats():
    async with async_session() as session:
        avail = await get_spots_availability(session)
        fin = await get_finance_stats(session)
    lp = worker_state["last_ping"]
    online = lp is not None and (time.time() - lp) <= 120
    return {
        "slots_used": avail["used_spots"],
        "slots_total": avail["max_spots"],
        "free_spots": avail["free_spots"],
        "worker_online": online,
        "last_incoming_sms": worker_state["last_incoming_sms"],
        "finance": fin,
    }


@app.post("/api/admin/open-gate", dependencies=[Depends(verify_admin)])
async def admin_open_gate():
    async with async_session() as session:
        await queue_open_gate(session)
    return {"ok": True}


@app.post("/api/admin/broadcast", dependencies=[Depends(verify_admin)])
async def admin_broadcast(data: BroadcastReq):
    if not data.text.strip():
        raise HTTPException(status_code=400, detail="Пустой текст")
    sent = await broadcast_to_users(data.text.strip())
    return {"ok": True, "sent": sent}


@app.post("/api/admin/backup-now", dependencies=[Depends(verify_admin)])
async def admin_backup_now():
    await send_db_backup_to_admins()
    return {"ok": True}


@app.get("/api/admin/export/users", dependencies=[Depends(verify_admin)])
async def admin_export_users():
    async with async_session() as session:
        res = await session.execute(select(User).options(selectinload(User.vehicles), selectinload(User.slot)).order_by(User.id))
        users = res.scalars().all()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["ID", "Телефон", "Имя", "Машины", "Ячейка", "Место", "Статус", "Действует до"])
    for u in users:
        cars = ", ".join([v.plate_number for v in u.vehicles])
        w.writerow([
            u.id, f"+{u.phone}", u.full_name or "", cars,
            u.slot.slot_number if u.slot else "",
            u.slot.spot_label if (u.slot and u.slot.spot_label) else "",
            u.slot.status if u.slot else "",
            u.slot.valid_until.strftime("%d.%m.%Y %H:%M") if (u.slot and u.slot.valid_until) else "",
        ])
    return Response(content=("\ufeff" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8")


@app.get("/api/admin/payments/settings", dependencies=[Depends(verify_admin), Depends(verify_payment_admin)])
async def admin_get_payment_settings():
    async with async_session() as session:
        return await get_payment_settings(session)


@app.put("/api/admin/payments/settings", dependencies=[Depends(verify_admin), Depends(verify_payment_admin)])
async def admin_set_payment_settings(data: PaymentSettingsReq):
    async with async_session() as session:
        await set_payment_settings(session, data.model_dump())
        return {"ok": True}


def parse_cameras_payload(raw: str) -> list[dict]:
    """Разбирает cameras_json из админки и приводит его к безопасному виду."""
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Некорректный формат списка камер (ожидается JSON-массив)")
    if not isinstance(parsed, list):
        raise HTTPException(status_code=400, detail="Некорректный формат списка камер (ожидается JSON-массив)")
    if len(parsed) > MAX_CAMERAS:
        raise HTTPException(status_code=400, detail=f"Слишком много камер (максимум {MAX_CAMERAS})")
    out = []
    for i, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Каждая камера должна быть объектом")
        out.append({
            "id": str(item.get("id") or f"cam{i + 1}")[:32],
            "name": str(item.get("name") or f"Камера {i + 1}")[:80],
            "location": str(item.get("location") or "")[:120],
            "stream_url": str(item.get("stream_url") or "")[:500],
        })
    return out


@app.put("/api/admin/settings", dependencies=[Depends(verify_admin)])
async def admin_set_settings(data: SettingsReq):
    async with async_session() as session:
        payload = data.model_dump()
        payload["max_spots"] = max(0, int(payload.get("max_spots", 200)))
        payload["description_enabled"] = "1" if payload.get("description_enabled") else "0"
        if payload.get("bot_admin_ids") is not None:
            _ids = sorted(set(int(x.strip()) for x in str(payload["bot_admin_ids"]).replace(";", ",").replace(" ", ",").split(",") if x.strip().isdigit() and int(x.strip()) > 0))
            _norm = ",".join(map(str, _ids))
            payload["bot_admin_ids"] = _norm
            settings.ADMIN_TELEGRAM_IDS = _norm
        else:
            payload.pop("bot_admin_ids", None)
        if payload.get("cameras_json") is not None:
            # Сохраняем только валидный JSON-массив; иначе 400 и настройки не трогаем.
            parsed = parse_cameras_payload(payload["cameras_json"])
            payload["cameras_json"] = json.dumps(parsed, ensure_ascii=False)
        else:
            payload.pop("cameras_json", None)
        await set_app_settings(session, payload)
        return {"ok": True}


class BotAdminsReq(BaseModel):
    admin_ids: list[int]


@app.get("/api/admin/settings", dependencies=[Depends(verify_admin)])
async def admin_get_settings():
    """Полные настройки для админки (включая список администраторов бота и камеры)."""
    async with async_session() as session:
        try:
            cfg = await get_app_settings(session)
        except Exception as e:
            logger.exception("Не удалось прочитать настройки приложения")
            raise HTTPException(status_code=500, detail=f"Ошибка чтения настроек: {e}")
    return cfg


@app.get("/api/admin/cameras", dependencies=[Depends(verify_admin)])
async def admin_get_cameras():
    """Список камер для админской формы.

    Отдельная ручка нужна, потому что /api/cameras закрыт оплатой, а
    /api/admin/settings может быть недоступен — тогда форма камер оставалась пустой.
    """
    async with async_session() as session:
        cfg = await get_app_settings(session)
    cams = cfg.get("cameras") or []
    return {"ok": True, "cameras": cams, "count": len(cams)}


@app.get("/api/diag", dependencies=[Depends(verify_admin)])
async def diag():
    """Быстрая диагностика для админки: что реально лежит в базе и настройках.

    Нужна, чтобы по одному запросу понять, «данные пропали» или «не отрисовалось».
    """
    out: dict = {"ok": True}
    async with async_session() as session:
        try:
            out["users"] = (await session.execute(select(func.count(User.id)))).scalar() or 0
            out["vehicles"] = (await session.execute(select(func.count(Vehicle.id)))).scalar() or 0
            out["slots"] = (await session.execute(select(func.count(RtuSlot.slot_number)))).scalar() or 0
            out["orders"] = (await session.execute(select(func.count(Order.id)))).scalar() or 0
            out["sms_queue"] = (await session.execute(select(func.count(SmsQueue.id)))).scalar() or 0
        except Exception as e:
            out["ok"] = False
            out["db_error"] = str(e)
        try:
            cfg = await get_app_settings(session)
            out["contract_text_len"] = len(cfg.get("contract_text") or "")
            out["privacy_text_len"] = len(cfg.get("privacy_text") or "")
            out["cameras"] = len(cfg.get("cameras") or [])
            out["bot_admin_ids"] = cfg.get("bot_admin_ids") or ""
        except Exception as e:
            out["ok"] = False
            out["settings_error"] = str(e)
    out["db_url"] = settings.DATABASE_URL.split("///")[-1]
    out["db_file_exists"] = os.path.exists(settings.DATABASE_URL.split("///")[-1])
    return out


@app.get("/api/admin/bot-admins", dependencies=[Depends(verify_admin)])
async def admin_get_bot_admins():
    async with async_session() as session:
        cfg = await get_app_settings(session)
        saved = (cfg.get("bot_admin_ids") or "").strip()
        if saved:
            ids = [int(x.strip()) for x in saved.split(",") if x.strip().isdigit()]
            settings.ADMIN_TELEGRAM_IDS = ",".join(map(str, ids))
        else:
            ids = list(settings.admin_ids)
        return {"admin_ids": ids}


@app.put("/api/admin/bot-admins", dependencies=[Depends(verify_admin)])
async def admin_set_bot_admins(data: BotAdminsReq):
    ids = sorted(set(int(x) for x in data.admin_ids if int(x) > 0))
    val = ",".join(map(str, ids))
    async with async_session() as session:
        await set_app_settings(session, {"bot_admin_ids": val})
    settings.ADMIN_TELEGRAM_IDS = val
    return {"ok": True, "admin_ids": ids}


@app.get("/api/admin/tariffs", dependencies=[Depends(verify_admin)])
async def admin_tariffs():
    async with async_session() as session:
        res = await session.execute(select(Tariff).order_by(Tariff.id))
        return [
            {
                "id": t.id, "code": t.code, "name": t.name, "price": t.price,
                "days": t.days, "is_night": t.is_night, "is_active": t.is_active,
                "description": t.description or "",
            }
            for t in res.scalars().all()
        ]


@app.post("/api/admin/tariffs", dependencies=[Depends(verify_admin)])
async def admin_create_tariff(data: TariffCreateReq):
    if not data.name.strip():
        raise HTTPException(status_code=400, detail="Укажите название тарифа")
    async with async_session() as session:
        code = f"t_{int(time.time() * 1000) % 100000000}"
        t = Tariff(
            code=code, name=data.name.strip(), price=max(0, data.price),
            days=0 if data.is_night else max(1, data.days),
            is_night=data.is_night, is_active=data.is_active,
            description=data.description.strip(),
        )
        session.add(t)
        await session.commit()
        return {"ok": True, "id": t.id}


@app.put("/api/admin/tariffs/{tariff_id}", dependencies=[Depends(verify_admin)])
async def admin_update_tariff(tariff_id: int, data: TariffUpdateReq):
    async with async_session() as session:
        t = await session.get(Tariff, tariff_id)
        if not t:
            raise HTTPException(status_code=404, detail="Тариф не найден")
        t.name = data.name.strip()
        t.price = max(0, data.price)
        t.days = 0 if data.is_night else max(1, data.days)
        t.is_night = data.is_night
        t.is_active = data.is_active
        t.description = data.description.strip()
        await session.commit()
        return {"ok": True}


@app.delete("/api/admin/tariffs/{tariff_id}", dependencies=[Depends(verify_admin)])
async def admin_delete_tariff(tariff_id: int):
    async with async_session() as session:
        t = await session.get(Tariff, tariff_id)
        if not t:
            return {"ok": True}
        used = (await session.execute(select(func.count(Order.id)).where(Order.tariff_id == tariff_id))).scalar() or 0
        if used > 0:
            t.is_active = False
            await session.commit()
            return {"ok": True, "archived": True}
        await session.delete(t)
        await session.commit()
        return {"ok": True, "archived": False}


@app.get("/api/admin/promos", dependencies=[Depends(verify_admin)])
async def admin_promos():
    async with async_session() as session:
        res = await session.execute(select(PromoCode).order_by(PromoCode.id.desc()))
        return [
            {
                "id": p.id, "code": p.code, "discount_percent": p.discount_percent,
                "valid_until": p.valid_until.strftime("%Y-%m-%d") if p.valid_until else "",
                "is_active": p.is_active,
                "target_audience": p.target_audience or "all",
                "tariff_ids": parse_tariff_ids(p.tariff_ids),
                "max_uses": p.max_uses,
                "used_count": p.used_count or 0,
            }
            for p in res.scalars().all()
        ]


@app.post("/api/admin/promos", dependencies=[Depends(verify_admin)])
async def admin_create_promo(data: PromoReq):
    code = data.code.strip().upper()
    if not code or not (1 <= data.discount_percent <= 100):
        raise HTTPException(status_code=400, detail="Укажите код и скидку от 1 до 100%")
    async with async_session() as session:
        existing = await session.execute(select(PromoCode).where(PromoCode.code == code))
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Такой промокод уже существует")
        promo = PromoCode(
            code=code, discount_percent=data.discount_percent,
            valid_until=parse_date_end(data.valid_until),
            target_audience=data.target_audience or "all",
            tariff_ids=",".join(str(x) for x in data.tariff_ids),
            max_uses=data.max_uses,
            used_count=data.used_count or 0,
        )
        session.add(promo)
        await session.commit()
        return {"ok": True, "id": promo.id}


@app.put("/api/admin/promos/{promo_id}", dependencies=[Depends(verify_admin)])
async def admin_update_promo(promo_id: int, data: PromoReq):
    code = data.code.strip().upper()
    if not code or not (1 <= data.discount_percent <= 100):
        raise HTTPException(status_code=400, detail="Укажите код и скидку от 1 до 100%")
    async with async_session() as session:
        promo = await session.get(PromoCode, promo_id)
        if not promo:
            raise HTTPException(status_code=404, detail="Промокод не найден")
        promo.code = code
        promo.discount_percent = data.discount_percent
        promo.valid_until = parse_date_end(data.valid_until)
        promo.target_audience = data.target_audience or "all"
        promo.tariff_ids = ",".join(str(x) for x in data.tariff_ids)
        promo.max_uses = data.max_uses
        promo.used_count = data.used_count or 0
        await session.commit()
        return {"ok": True}


@app.delete("/api/admin/promos/{promo_id}", dependencies=[Depends(verify_admin)])
async def admin_delete_promo(promo_id: int):
    async with async_session() as session:
        promo = await session.get(PromoCode, promo_id)
        if promo:
            await session.delete(promo)
            await session.commit()
        return {"ok": True}




@app.get("/api/admin/overstay", dependencies=[Depends(verify_admin)])
async def admin_overstay_list():
    async with async_session() as session:
        daily_price = await get_daily_tariff_price(session)
        res = await session.execute(
            select(Vehicle)
            .options(selectinload(Vehicle.user))
            .where(Vehicle.overstay_status.in_(["check", "debt"]))
            .order_by(Vehicle.debt_since.asc())
        )
        items = []
        for v in res.scalars().all():
            d_days, d_amt = calc_vehicle_debt(v, daily_price)
            items.append({
                "vehicle_id": v.id,
                "phone": v.user.phone if v.user else "",
                "plate": v.plate_number,
                "spot": v.spot_label or "—",
                "valid_until": v.valid_until.strftime("%d.%m.%Y %H:%M") if v.valid_until else "—",
                "status": v.overstay_status,
                "debt_days": d_days,
                "debt_amount": d_amt,
            })
        return items


@app.post("/api/admin/overstay/{vehicle_id}/stay", dependencies=[Depends(verify_admin)])
async def admin_overstay_stay(vehicle_id: int):
    async with async_session() as session:
        try:
            await mark_vehicle_overstay(session, vehicle_id, "stay")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True}


@app.post("/api/admin/overstay/{vehicle_id}/left", dependencies=[Depends(verify_admin)])
async def admin_overstay_left(vehicle_id: int):
    async with async_session() as session:
        try:
            await mark_vehicle_overstay(session, vehicle_id, "left")
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True}


@app.get("/api/admin/orders", dependencies=[Depends(verify_admin)])
async def admin_orders():
    async with async_session() as session:
        res = await session.execute(
            select(Order)
            .options(selectinload(Order.user).selectinload(User.vehicles), selectinload(Order.tariff), selectinload(Order.vehicle))
            .order_by(Order.id.desc())
            .limit(40)
        )
        return [
            {
                "id": o.id, "user_id": o.user_id, "phone": o.user.phone,
                "plates": o.vehicle.plate_number if o.vehicle else ", ".join([v.plate_number for v in o.user.vehicles]),
                "tariff_name": o.tariff.name, "amount": o.amount,
                "promo_code": o.promo_code, "discount_percent": o.discount_percent,
                "status": o.status, "created_at": o.created_at.strftime("%d.%m %H:%M"),
            }
            for o in res.scalars().all()
        ]


@app.post("/api/admin/orders/{order_id}/confirm", dependencies=[Depends(verify_admin)])
async def admin_confirm_order(order_id: int):
    async with async_session() as session:
        try:
            slot, user = await confirm_order(session, order_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    await notify_user_activated(user.telegram_id, slot.slot_number, slot.valid_until)
    return {"ok": True, "slot_number": slot.slot_number}


@app.post("/api/admin/orders/{order_id}/reject", dependencies=[Depends(verify_admin)])
async def admin_reject_order(order_id: int):
    async with async_session() as session:
        try:
            await reject_order(session, order_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.get("/api/admin/users", dependencies=[Depends(verify_admin)])
async def admin_users():
    async with async_session() as session:
        res = await session.execute(
            select(User).options(selectinload(User.vehicles), selectinload(User.slot)).order_by(User.id.desc())
        )
        users = res.scalars().all()
        return [
            {
                "id": u.id, "phone": u.phone, "full_name": u.full_name,
                "vehicles": [
                    {
                        "id": v.id,
                        "plate": v.plate_number,
                        "model": v.car_model,
                        "spot": v.spot_label,
                        "valid_until": v.valid_until.strftime("%d.%m.%Y %H:%M") if v.valid_until else None,
                    }
                    for v in u.vehicles
                ],
                "slot": {
                    "number": u.slot.slot_number,
                    "spot": u.slot.spot_label,
                    "status": u.slot.status,
                    "valid_until": u.slot.valid_until.strftime("%d.%m.%Y %H:%M") if u.slot.valid_until else None,
                } if u.slot else None,
            }
            for u in users
        ]


@app.put("/api/admin/vehicles/{vehicle_id}/spot", dependencies=[Depends(verify_admin)])
async def admin_set_vehicle_spot(vehicle_id: int, data: SpotUpdateReq):
    async with async_session() as session:
        try:
            v = await set_vehicle_spot(session, vehicle_id, data.spot)
            return {"ok": True, "spot": v.spot_label}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))


@app.put("/api/admin/users/{user_id}/spot", dependencies=[Depends(verify_admin)])
async def admin_set_user_spot(user_id: int, data: SpotUpdateReq):
    async with async_session() as session:
        try:
            slot = await set_user_spot(session, user_id, data.spot)
            return {"ok": True, "spot": slot.spot_label}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/admin/grant", dependencies=[Depends(verify_admin)])
async def admin_grant(data: GrantReq):
    async with async_session() as session:
        try:
            slot = await grant_access_days(session, data.user_id, data.days)
            return {"ok": True, "slot_number": slot.slot_number}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

class VehicleGrantReq(BaseModel):
    days: int


@app.post("/api/admin/vehicles/{vehicle_id}/grant", dependencies=[Depends(verify_admin)])
async def admin_grant_vehicle(vehicle_id: int, data: VehicleGrantReq):
    if data.days <= 0 or data.days > 3650:
        raise HTTPException(status_code=400, detail="Количество дней должно быть от 1 до 3650")
    async with async_session() as session:
        veh = await session.get(Vehicle, vehicle_id)
        if not veh:
            raise HTTPException(status_code=404, detail="Автомобиль не найден")
        now = datetime.now()
        base = veh.valid_until if (veh.valid_until and veh.valid_until > now) else now
        veh.valid_until = base + timedelta(days=data.days)
        # overstay_status — NOT NULL, поэтому сбрасываем в 'none', а не в None
        veh.overstay_status = "none"
        veh.debt_since = None
        await session.commit()
        try:
            slot = await grant_access_days(session, veh.user_id, data.days)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        # Синхронизируем общий срок слота по максимальному сроку среди всех машин клиента
        res = await session.execute(select(Vehicle).where(Vehicle.user_id == veh.user_id))
        dates = [v.valid_until for v in res.scalars().all() if v.valid_until]
        if dates and slot:
            slot.valid_until = max(dates)
            await session.commit()
        return {"ok": True, "valid_until": veh.valid_until.strftime("%d.%m.%Y %H:%M")}


@app.post("/api/admin/vehicles/{vehicle_id}/revoke", dependencies=[Depends(verify_admin)])
async def admin_revoke_vehicle(vehicle_id: int):
    async with async_session() as session:
        veh = await session.get(Vehicle, vehicle_id)
        if not veh:
            raise HTTPException(status_code=404, detail="Автомобиль не найден")
        uid = veh.user_id
        veh.valid_until = None
        veh.overstay_status = "none"
        veh.debt_since = None
        await session.commit()
        res = await session.execute(select(Vehicle).where(Vehicle.user_id == uid))
        now = datetime.now()
        active_dates = [v.valid_until for v in res.scalars().all() if v.valid_until and v.valid_until > now]
        if not active_dates:
            await revoke_access(session, uid)
        else:
            slot_res = await session.execute(select(RtuSlot).where(RtuSlot.user_id == uid))
            slot = slot_res.scalar_one_or_none()
            if slot:
                slot.valid_until = max(active_dates)
                await session.commit()
        return {"ok": True}



@app.post("/api/admin/revoke", dependencies=[Depends(verify_admin)])
async def admin_revoke(data: RevokeReq):
    async with async_session() as session:
        try:
            slot = await revoke_access(session, data.user_id)
            return {"ok": True, "slot_number": slot.slot_number}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/admin/extra-services", dependencies=[Depends(verify_admin)])
async def admin_get_extra_services():
    async with async_session() as session:
        res = await session.execute(select(ExtraService).order_by(ExtraService.id))
        return [{"id": x.id, "name": x.name, "price": x.price, "description": x.description or "", "is_active": x.is_active} for x in res.scalars().all()]


@app.post("/api/admin/extra-services", dependencies=[Depends(verify_admin)])
async def admin_create_extra_service(data: ExtraServiceReq):
    if not data.name.strip():
        raise HTTPException(status_code=400, detail="Укажите название услуги")
    async with async_session() as session:
        svc = ExtraService(name=data.name.strip(), price=max(0, data.price), description=data.description.strip(), is_active=data.is_active)
        session.add(svc)
        await session.commit()
        return {"ok": True, "id": svc.id}


@app.put("/api/admin/extra-services/{service_id}", dependencies=[Depends(verify_admin)])
async def admin_update_extra_service(service_id: int, data: ExtraServiceReq):
    if not data.name.strip():
        raise HTTPException(status_code=400, detail="Укажите название услуги")
    async with async_session() as session:
        svc = await session.get(ExtraService, service_id)
        if not svc:
            raise HTTPException(status_code=404, detail="Услуга не найдена")
        svc.name = data.name.strip()
        svc.price = max(0, data.price)
        svc.description = data.description.strip()
        svc.is_active = data.is_active
        await session.commit()
        return {"ok": True}


@app.delete("/api/admin/extra-services/{service_id}", dependencies=[Depends(verify_admin)])
async def admin_delete_extra_service(service_id: int):
    async with async_session() as session:
        svc = await session.get(ExtraService, service_id)
        if svc:
            await session.delete(svc)
            await session.commit()
        return {"ok": True}


@app.get("/api/admin/service-orders", dependencies=[Depends(verify_admin)])
async def admin_service_orders():
    async with async_session() as session:
        res = await session.execute(
            select(ServiceOrder)
            .options(selectinload(ServiceOrder.service))
            .order_by(ServiceOrder.id.desc())
            .limit(40)
        )
        return [
            {
                "id": o.id,
                "service_name": o.service.name if o.service else f"Услуга #{o.service_id}",
                "phone": o.phone,
                "spot": o.spot or "—",
                "comment": o.comment or "",
                "amount": o.amount,
                "status": o.status,
                "created_at": o.created_at.strftime("%d.%m %H:%M") if o.created_at else "",
            }
            for o in res.scalars().all()
        ]


@app.post("/api/admin/service-orders/{order_id}/confirm", dependencies=[Depends(verify_admin)])
async def admin_confirm_service_order(order_id: int):
    async with async_session() as session:
        o = await session.get(ServiceOrder, order_id)
        if not o:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        o.status = "paid"
        await session.commit()
        return {"ok": True}


@app.post("/api/admin/service-orders/{order_id}/reject", dependencies=[Depends(verify_admin)])
async def admin_reject_service_order(order_id: int):
    async with async_session() as session:
        o = await session.get(ServiceOrder, order_id)
        if not o:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        o.status = "rejected"
        await session.commit()
        return {"ok": True}


@app.get("/api/admin/queue", dependencies=[Depends(verify_admin)])
async def admin_queue():
    async with async_session() as session:
        res = await session.execute(select(SmsQueue).order_by(SmsQueue.id.desc()).limit(30))
        return [
            {
                "id": q.id, "slot": q.slot_number, "action": q.action,
                "command": q.command_text, "status": q.status,
                "error": q.error_msg, "created_at": q.created_at.strftime("%H:%M:%S"),
            }
            for q in res.scalars().all()
        ]


@app.post("/api/admin/queue/{task_id}/cancel", dependencies=[Depends(verify_admin)])
async def admin_cancel_sms(task_id: int):
    async with async_session() as session:
        q = await session.get(SmsQueue, task_id)
        if not q:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        if q.status == "pending":
            q.status = "cancelled"
            await session.commit()
        return {"ok": True}


@app.post("/api/admin/queue/clear-pending", dependencies=[Depends(verify_admin)])
async def admin_clear_pending_sms():
    async with async_session() as session:
        res = await session.execute(select(SmsQueue).where(SmsQueue.status == "pending"))
        items = res.scalars().all()
        for q in items:
            q.status = "cancelled"
        await session.commit()
        return {"ok": True, "cancelled": len(items)}


@app.get("/api/internal/sms/next", dependencies=[Depends(verify_worker)])
async def worker_next():
    was_alert = worker_state["alert_sent"]
    worker_state["last_ping"] = time.time()
    worker_state["alert_sent"] = False
    if was_alert:
        await notify_admins_text("Модем RX100-R4 снова в сети.")

    async with async_session() as session:
        task = await get_next_sms_task(session)
        if not task:
            return None
        return {"id": task.id, "command_text": task.command_text}


@app.post("/api/internal/sms/{task_id}/report", dependencies=[Depends(verify_worker)])
async def worker_report(task_id: int, data: SmsReportReq):
    async with async_session() as session:
        try:
            await report_sms_task(session, task_id, data.status, data.error_msg)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True}


@app.post("/api/internal/sms/incoming", dependencies=[Depends(verify_worker)])
async def worker_incoming(data: IncomingSmsReq):
    msg = f"{datetime.now().strftime('%H:%M')} от {data.sender}: {data.text}"
    worker_state["last_incoming_sms"] = msg
    logger.info(f"Входящая SMS на RX100-R4: {msg}")
    return {"ok": True}


@app.get("/requisites")
async def requisites_page():
    from fastapi.responses import HTMLResponse
    import html as _html
    async with async_session() as session:
        cfg = await get_app_settings(session)
    raw = (cfg.get("requisites_text") or "").strip() or "Реквизиты пока не заполнены в панели администратора."
    safe_text = _html.escape(raw)
    page = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Реквизиты — Лесная Парковка</title>
  <link rel="icon" type="image/png" href="/static/lesnaya_logo.png" />
  <style>
    :root {{ color-scheme: light dark; }}
    body {{
      margin: 0; padding: 24px 16px;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Inter", "Segoe UI", Roboto, sans-serif;
      background: #0f1712; color: #f5f5f7; line-height: 1.6;
    }}
    .box {{
      max-width: 720px; margin: 0 auto; padding: 24px;
      background: rgba(28, 28, 30, 0.88); border: 1px solid rgba(255,255,255,0.12);
      border-radius: 22px; box-shadow: 0 18px 40px rgba(0,0,0,0.4);
    }}
    h1 {{ margin: 0 0 16px; font-size: 22px; }}
    .body {{ white-space: pre-wrap; font-size: 14px; color: #e5e5ea; }}
    .back {{
      display: inline-block; margin-top: 20px; padding: 10px 18px;
      border-radius: 99px; background: #1f6b3b; color: #fff;
      text-decoration: none; font-weight: 600; font-size: 14px;
    }}
  </style>
</head>
<body>
  <div class="box">
    <h1>Реквизиты</h1>
    <div class="body">{safe_text}</div>
    <a class="back" href="/">← На главную</a>
  </div>
</body>
</html>"""
    return HTMLResponse(content=page)


@app.post("/api/payments/webhook/yookassa")
async def yookassa_webhook(request: dict):
    event = request.get("event")
    obj = request.get("object") or {}
    if event != "payment.succeeded":
        return {"ok": True}

    metadata = obj.get("metadata") or {}
    order_id_raw = metadata.get("order_id")
    if not order_id_raw:
        return {"ok": True}

    try:
        order_id = int(order_id_raw)
    except ValueError:
        return {"ok": True}

    async with async_session() as session:
        try:
            order = await confirm_order(session, order_id)
        except Exception as e:
            logger.error(f"YooKassa webhook confirm_order error for #{order_id}: {e}")
            return {"ok": True}

    await notify_admins_order(order)
    return {"ok": True}
