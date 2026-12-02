"""Same-origin HTML application. Every database request carries the user's JWT."""
import os
import json
from collections import defaultdict
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile, BadZipFile

import httpx
import pandas as pd
from fastapi import FastAPI, Depends, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from dotenv import load_dotenv

from financial import process_transactions
from webapp.domain import (DataError, amount_string, calculate_file_hash,
    classify_statement, prepare_transactions, transaction_group, is_unclassified)

ROOT = Path(__file__).parent
load_dotenv(ROOT / '.env')
app = FastAPI(title='Personal Finance', version='0.1.0')
app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')
MAX_UPLOAD = 20 * 1024 * 1024


@app.middleware('http')
async def headers(request, call_next):
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Content-Security-Policy'] = "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    return response


@app.exception_handler(DataError)
async def invalid_data(request, error):
    return JSONResponse({'detail': str(error)}, status_code=422)


def settings():
    url = os.getenv('SUPABASE_URL', '').rstrip('/')
    key = os.getenv('SUPABASE_PUBLISHABLE_KEY', '')
    # Require the new public key format to prevent accidental service-role use.
    if not url.startswith('https://') or not key.startswith('sb_publishable_'):
        raise HTTPException(503, 'Налаштуйте SUPABASE_URL та publishable key у webapp/.env.')
    return url, key


async def remote(method, path, token=None, **kwargs):
    url, key = settings()
    headers = {'apikey': key}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    headers.update(kwargs.pop('headers', {}))
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.request(method, url + path, headers=headers, **kwargs)
    except httpx.RequestError:
        raise HTTPException(503, 'Supabase тимчасово недоступний.') from None
    if response.status_code >= 400:
        print("SUPABASE STATUS:", response.status_code)
        print("SUPABASE ERROR:", response.text)

        code = 401 if response.status_code == 401 or path.startswith('/auth/') else 502

        raise HTTPException(
            code,
            'Перевірте дані входу або увійдіть знову.'
            if code == 401
            else 'Помилка бази даних. Перевірте налаштування таблиці та RLS.'
        )
    return json.loads(response.content, parse_float=str) if response.content else None


async def identity(authorization: str = Header(default='')):
    if not authorization.startswith('Bearer '):
        raise HTTPException(401, 'Увійдіть до акаунта.')
    token = authorization[7:]
    user = await remote('GET', '/auth/v1/user', token)
    return token, str(UUID(user['id']))


class Login(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class Review(BaseModel):
    category: str = Field(min_length=1, max_length=200)


@app.get('/')
def index():
    return FileResponse(ROOT / 'static/index.html')


@app.get('/api/health')
def health():
    return {'status': 'ok'}


@app.post('/api/login')
async def login(body: Login, request: Request, response: Response):
    result = await remote('POST', '/auth/v1/token?grant_type=password', json=body.model_dump())
    return session_result(result, request, response)


def session_result(result, request, response):
    response.set_cookie('finance_refresh', result['refresh_token'], httponly=True,
        secure=request.url.scheme == 'https', samesite='strict', path='/api', max_age=30*24*3600)
    return {'access_token': result['access_token'], 'expires_in': result['expires_in']}


@app.post('/api/session')
async def resume(request: Request, response: Response):
    # SameSite cookie plus a custom header blocks cross-origin form submissions.
    if request.headers.get('x-finance-session') != '1':
        raise HTTPException(403, 'Неприпустимий запит сесії.')
    refresh = request.cookies.get('finance_refresh')
    if not refresh: raise HTTPException(401, 'Увійдіть до акаунта.')
    result = await remote('POST', '/auth/v1/token?grant_type=refresh_token', json={'refresh_token': refresh})
    return session_result(result, request, response)


@app.post('/api/logout')
async def logout(response: Response, auth=Depends(identity)):
    response.delete_cookie('finance_refresh', path='/api')
    await remote('POST', '/auth/v1/logout', auth[0])
    return {'ok': True}


def parse_statement(content):
    if not content or len(content) > MAX_UPLOAD:
        raise DataError('Оберіть XLSX до 20 МБ.')
    try:
        with ZipFile(BytesIO(content)) as archive:
            if 'xl/workbook.xml' not in archive.namelist() or sum(i.file_size for i in archive.infolist()) > 100 * 1024 * 1024:
                raise DataError('Неприпустимий або завеликий XLSX.')
        frame = pd.read_excel(BytesIO(content), dtype=object)
    except (BadZipFile, ValueError, OSError, KeyError):
        raise DataError('Не вдалося прочитати XLSX.') from None
    required = {'Kwota', 'Waluta', 'Typ transakcji'}
    if not required.issubset(frame.columns) or not {'Data operacji', 'Data wykonania'}.intersection(frame.columns):
        raise DataError('Відсутні обов’язкові колонки виписки PKO.')
    if len(frame) > 20000:
        raise DataError('Ліміт: 20 000 операцій у файлі.')
    for name in ['Nazwa nadawcy', 'Nazwa odbiorcy', 'Merchant' if 'Merchant' in frame else 'Unnamed: 13']:
        if name not in frame:
            frame[name] = ''
        frame[name] = frame[name].fillna('').astype(str)
    frame['Typ transakcji'] = frame['Typ transakcji'].fillna('').astype(str)
    frame['Kwota'] = frame['Kwota'].map(lambda x: Decimal(amount_string(x)))
    return prepare_transactions(classify_statement(frame, process_transactions), calculate_file_hash(content))


@app.post('/api/import')
async def import_statement(request: Request, auth=Depends(identity)):

    # 1. Отримання файлу
    content = bytearray()

    async for chunk in request.stream():
        content.extend(chunk)

        if len(content) > MAX_UPLOAD:
            raise HTTPException(413, 'Ліміт файлу: 20 МБ.')

    # 2. Обробка виписки
    from starlette.concurrency import run_in_threadpool

    records = await run_in_threadpool(
        parse_statement,
        bytes(content)
    )

    # 3. Застосування правил категоризації
    from webapp.dashboard_api import preferences, apply_rules

    pref = await preferences(remote, auth)
    apply_rules(records, pref['config'])

    for row in records:
        row['user_id'] = auth[1]

    if not records:
        return {'processed':0,'inserted':0,'skipped':0}
    # Atomic merge: overlap is ignored, existing manual edits remain intact.
    return await remote('POST','/rest/v1/rpc/import_finance_transactions',auth[0],
                        json={'p_records':records})

@app.get('/api/transactions')
async def transactions(auth=Depends(identity)):
    rows = []
    offset = 0
    while True:
        page = await remote('GET', '/rest/v1/finance_transactions', auth[0], params={
            'select': '*', 'user_id': f'eq.{auth[1]}', 'order': 'transaction_date.desc,id.asc',
            'offset': offset, 'limit': 500})
        rows.extend(page)
        if not page:
            break
        offset += len(page)
    totals = defaultdict(lambda: {'income': Decimal(0), 'expense': Decimal(0), 'net': Decimal(0), 'transfer': Decimal(0)})
    for row in rows:
        amount = Decimal(str(row['amount']))
        row['amount'] = str(amount)
        summary = totals[row['currency']]
        summary['net'] += amount
        if row['transaction_group'] == 'Transfer':
            summary['transfer'] += amount
        elif amount > 0:
            summary['income'] += amount
        else:
            summary['expense'] -= amount
    return {'transactions': rows, 'totals': {c: {k: str(v) for k, v in t.items()} for c, t in totals.items()}}


@app.patch('/api/transactions/{transaction_id}')
async def review(transaction_id: UUID, body: Review, auth=Depends(identity)):
    category = body.category.strip()
    if is_unclassified(category):
        raise DataError('Вкажіть категорію для підтвердження.')
    params = {'id': f'eq.{transaction_id}', 'user_id': f'eq.{auth[1]}'}
    rows = await remote('GET', '/rest/v1/finance_transactions', auth[0], params=params)
    if not rows:
        raise HTTPException(404, 'Операцію не знайдено.')
    params['status'] = 'eq.pending'
    result = await remote('PATCH', '/rest/v1/finance_transactions', auth[0], params=params,
        headers={'Prefer': 'return=representation'}, json={'category': category, 'status': 'approved',
        'transaction_group': transaction_group(category, rows[0]['amount'])})
    if not result:
        raise HTTPException(409, 'Операцію вже перевірено. Оновіть список.')
    return result[0]

from webapp.dashboard_api import install
install(app, lambda *args, **kwargs: remote(*args, **kwargs), identity, transactions)


