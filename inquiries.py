"""Short tour inquiries. Separate table preserves existing bookings and exports."""
import json
import logging
import sqlite3
from datetime import datetime, date
import calendar
import time
from collections import defaultdict, deque
from zoneinfo import ZoneInfo
from pathlib import Path

SCHEDULE = json.loads(Path(__file__).with_name("schedule.json").read_text())

def booking_horizon(today):
    return today.replace(year=today.year+1, day=min(today.day, calendar.monthrange(today.year+1,today.month)[1]))

def scheduled_date_allowed(tour_id, day):
    today = datetime.now(ZoneInfo('Asia/Colombo')).date()
    if day < today or day > booking_horizon(today):
        return False
    if tour_id in SCHEDULE['weekly']:
        return (day.weekday()+1)%7 == SCHEDULE['weekly'][tour_id]
    if tour_id in SCHEDULE['dates'] and day.strftime('%Y-%m') in SCHEDULE['published_months']:
        return day.isoformat() in SCHEDULE['dates'][tour_id]
    return tour_id in TOURS


import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

TOURS = {'golden_ring': 'Золотое кольцо Шри-Ланки', 'treasure': 'Сокровище Цейлона', 'rafting': 'Рафтинг по горной реке', 'safari': 'Сафари', 'ella': 'Элла', 'ella_safari': 'Элла + Сафари', 'whales': 'Морская экскурсия к китам', 'kandy': 'Канди + Питомник слонов'}

class InquiryRequest(BaseModel):
    init_data: str = ''
    tour_id: str
    tour_date: str = ''
    adults: int = Field(ge=1, le=50)
    children: int = Field(default=0, ge=0, le=50)
    children_ages: list[int] = Field(default_factory=list, max_length=50)
    price_option: int = Field(default=0, ge=0, le=10)
    resort: str = Field(max_length=200)
    contact: str = Field(default='', max_length=100)
    source: str = Field(default='direct', max_length=200)


def register_inquiries(app, cfg, authenticate):
    with sqlite3.connect(cfg.db_path) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS inquiries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tour_id TEXT, tour_date TEXT,
            adults INTEGER, children INTEGER, resort TEXT, contact TEXT,
            tg_id INTEGER, username TEXT, source TEXT, created_at TEXT,
            notification_sent INTEGER DEFAULT 0)''')

        columns = {row[1] for row in conn.execute('PRAGMA table_info(inquiries)')}
        if 'children_ages' not in columns:
            conn.execute("ALTER TABLE inquiries ADD COLUMN children_ages TEXT DEFAULT '[]'")
        if 'price_option' not in columns:
            conn.execute('ALTER TABLE inquiries ADD COLUMN price_option INTEGER DEFAULT 0')

    public_attempts = defaultdict(deque)

    @app.post('/api/inquiry')
    async def inquiry(payload: InquiryRequest, request: Request):
        if payload.init_data:
            user = authenticate(payload.init_data)
        else:
            # Browser inquiries require an explicit contact, with a small per-IP limit.
            now = time.monotonic()
            for key in list(public_attempts):
                if not public_attempts[key] or now-public_attempts[key][-1] >= 600:
                    del public_attempts[key]
            ip = request.client.host if request.client else 'unknown'
            attempts = public_attempts[ip]
            while attempts and now-attempts[0]>=600:
                attempts.popleft()
            if len(attempts)>=5:
                raise HTTPException(429, 'Слишком много запросов. Повторите через 10 минут.')
            attempts.append(now)
            user = {'id': 0, 'username': ''}
        if payload.init_data and not user.get('id'):
            raise HTTPException(400, 'Не удалось определить пользователя Telegram')
        if payload.tour_id not in TOURS:
            raise HTTPException(400, 'Выберите экскурсию из каталога')
        if payload.tour_date:
            try:
                day = date.fromisoformat(payload.tour_date)
            except ValueError:
                raise HTTPException(400, 'Неверный формат даты')
            if day < datetime.now(ZoneInfo('Asia/Colombo')).date():
                raise HTTPException(400, 'Дата уже прошла')
            if not scheduled_date_allowed(payload.tour_id, day):
                raise HTTPException(400, 'Эта дата недоступна для выбранной экскурсии')
        if len(payload.children_ages) != payload.children or any(age < 0 or age > 17 for age in payload.children_ages):
            raise HTTPException(400, 'Укажите возраст каждого ребёнка от 0 до 17 лет')
        if payload.tour_id == 'rafting' and payload.children:
            raise HTTPException(400, 'Рафтинг доступен только с 18 лет')
        if not payload.resort.strip():
            raise HTTPException(400, 'Укажите курорт или «Пока не знаю»')
        if not payload.contact.strip() and not user.get('username'):
            raise HTTPException(400, 'Укажите Telegram или телефон для ответа')
        with sqlite3.connect(cfg.db_path) as conn:
            cur = conn.execute('''INSERT INTO inquiries
                (tour_id,tour_date,adults,children,resort,contact,tg_id,username,source,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)''', (
                payload.tour_id, payload.tour_date, payload.adults, payload.children,
                payload.resort.strip(), payload.contact.strip(), user['id'],
                user.get('username',''), payload.source, datetime.now(ZoneInfo('UTC')).isoformat()))
            inquiry_id = cur.lastrowid
            conn.execute('UPDATE inquiries SET children_ages=?, price_option=? WHERE id=?', (json.dumps(payload.children_ages), payload.price_option, inquiry_id))
        text = (
            f'Новый запрос №{inquiry_id} — не подтверждённая бронь\n'
            f'Тур: {TOURS[payload.tour_id]}\n'
            f'Дата: {payload.tour_date or "Пока не определился"}\n'
            f'Статус даты: {"по расписанию" if payload.tour_date and (payload.tour_id in SCHEDULE["weekly"] or (payload.tour_id in SCHEDULE["dates"] and payload.tour_date[:7] in SCHEDULE["published_months"])) else "по согласованию"}\n'
            f'Взрослые: {payload.adults}; дети: {payload.children}\n'
            f'Возраст детей: {payload.children_ages}\n'
            f'Вариант тарифа: {payload.price_option + 1}\n'
            f'Курорт: {payload.resort.strip()}\n'
            f'Контакт: {payload.contact.strip() or "@" + user.get("username", "")}\n'
            f'Telegram ID: {user["id"]}\nИсточник: {payload.source}'
        )
        notified = False
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    f'https://api.telegram.org/bot{cfg.bot_token}/sendMessage',
                    json={'chat_id': cfg.admin_chat_id, 'text': text})
                notified = response.status_code == 200 and response.json().get('ok') is True
        except Exception:
            logging.getLogger(__name__).warning('Inquiry %s saved; notification failed', inquiry_id)
        if notified:
            with sqlite3.connect(cfg.db_path) as conn:
                conn.execute('UPDATE inquiries SET notification_sent=1 WHERE id=?', (inquiry_id,))
        return {'ok': True, 'id': inquiry_id, 'notification_sent': notified}
