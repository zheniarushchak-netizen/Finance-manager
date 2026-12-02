import unicodedata
from datetime import date
from decimal import Decimal
from uuid import UUID
from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from webapp.analytics import dashboard
from webapp.domain import transaction_group

class Category(BaseModel):
    id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,80}$')
    name: str = Field(min_length=1,max_length=100)
    color: str = Field(default='#18796d',pattern=r'^#[0-9a-fA-F]{6}$')
    group: str = Field(default='Auto',pattern='^(Auto|Expense|Income|Transfer|Salary)$')
    parent_id: str | None = None
    aliases: list[str] = Field(default_factory=list,max_length=100)

class Budget(BaseModel):
    category_id: str
    month: str = Field(pattern=r'^\d{4}-(0[1-9]|1[0-2])$')
    currency: str = Field(pattern=r'^[A-Z]{3}$')
    amount: Decimal = Field(gt=0,max_digits=14,decimal_places=2)

class Rule(BaseModel):
    match_type: str = Field(default="exact_merchant", pattern="^(exact_merchant|keyword)$")
    id: str
    merchant: str = Field(min_length=1,max_length=200)
    category_id: str

class Subscription(BaseModel):
    id: str = Field(min_length=1,max_length=80)
    name: str = Field(min_length=1,max_length=100)
    merchant: str = Field(min_length=1,max_length=200)
    category_id: str | None = None
    amount: Decimal = Field(gt=0,max_digits=14,decimal_places=2)
    currency: str = Field(pattern=r'^[A-Z]{3}$')
    cycle: str = Field(default='monthly',pattern='^(weekly|monthly|yearly)$')
    status: str = Field(default='active',pattern='^(active|paused|cancelled)$')
    next_payment: date | None = None

class PlannedExpense(BaseModel):
    id: str = Field(min_length=1,max_length=80)
    title: str = Field(min_length=1,max_length=160)
    date: date
    amount: Decimal = Field(gt=0,max_digits=14,decimal_places=2)
    currency: str = Field(pattern=r'^[A-Z]{3}$')
    category_id: str | None = None
    status: str = Field(default='planned',pattern='^(planned|paid|cancelled)$')
    note: str = Field(default='',max_length=2000)

class View(BaseModel):
    period: str = Field(default_factory=lambda:date.today().strftime('%Y-%m'),pattern=r'^(19|20|21)\d{2}-(0[1-9]|1[0-2])$')
    mode: str = Field(default='month',pattern='^(month|quarter)$')
    currency: str = Field(default='PLN',pattern=r'^[A-Z]{3}$')
    search: str = Field(default='',max_length=200)
    category: str = Field(default='',max_length=250)
    pending: bool = False
    duplicates: bool = False
    day: str = Field(default='',pattern=r'^(|\d{4}-\d{2}-\d{2})$')
    chart: str = Field(default='balance',pattern='^(balance|days|categories)$')
    category_chart: str = Field(default='donut',pattern='^(donut|bars)$')
    statistics_category: str = Field(default='',max_length=250)
    selected: str | None = None
    section: str = Field(default='overview',pattern='^(overview|transactions|settings|subscriptions|calendar|statistics|limits)$')

class Config(BaseModel):
    planned_expenses: list[PlannedExpense] = Field(default_factory=list,max_length=3000)
    subscriptions: list[Subscription] = Field(default_factory=list,max_length=500)
    dismissed_subscriptions: list[str] = Field(default_factory=list,max_length=1000)
    categories: list[Category] = Field(default_factory=list,max_length=300)
    budgets: list[Budget] = Field(default_factory=list,max_length=2000)
    rules: list[Rule] = Field(default_factory=list,max_length=500)
    view: View = Field(default_factory=View)
    @model_validator(mode='after')
    def references(self):
        ids={c.id for c in self.categories}
        if len(ids)!=len(self.categories):raise ValueError('Duplicate category ID')
        if len({s.id for s in self.subscriptions}) != len(self.subscriptions):raise ValueError('Duplicate subscription ID')
        if len({(s.merchant.strip().casefold(),s.currency) for s in self.subscriptions}) != len(self.subscriptions):raise ValueError('Duplicate subscription merchant')
        if any(s.category_id and s.category_id not in ids for s in self.subscriptions):raise ValueError('Unknown subscription category')
        if any(not s.name.strip() or not s.merchant.strip() for s in self.subscriptions):raise ValueError('Empty subscription')
        if len({p.id for p in self.planned_expenses})!=len(self.planned_expenses):raise ValueError('Duplicate planned expense')
        if any(p.category_id and p.category_id not in ids for p in self.planned_expenses):raise ValueError('Unknown planned category')
        if any(not p.title.strip() for p in self.planned_expenses):raise ValueError('Empty planned title')
        names=[c.name.strip().casefold() for c in self.categories]
        if len(set(names))!=len(names) or '' in names:raise ValueError('Category names must be unique and nonempty')
        aliases=[a for c in self.categories for a in c.aliases]
        if len(set(aliases))!=len(aliases):raise ValueError('Category aliases overlap')
        for c in self.categories:
            if c.parent_id:
                parent=next((x for x in self.categories if x.id==c.parent_id),None)
                if parent is None or parent.parent_id or parent.id==c.id:raise ValueError('Only one subcategory level is supported')
        if any(x.category_id not in ids for x in [*self.budgets,*self.rules]):raise ValueError('Unknown category')
        if len({(b.category_id,b.month,b.currency) for b in self.budgets})!=len(self.budgets):raise ValueError('Duplicate budget')
        if any(not r.merchant.strip() for r in self.rules):raise ValueError('Empty rule')
        if len({(r.match_type, normalize_rule_text(r.merchant)) for r in self.rules})!=len(self.rules):raise ValueError('Duplicate rule')
        return self

class Save(BaseModel):
    version: int = Field(ge=0)
    config: Config

class Edit(BaseModel):
    category_id: str | None = None
    category: str = Field(min_length=1,max_length=200)
    note: str = Field(default='',max_length=4000)
    expected_updated_at: str | None = None

async def preferences(remote, auth):
    rows=await remote('GET','/rest/v1/finance_preferences',auth[0],params={'user_id':f'eq.{auth[1]}','select':'version,config'})
    return {'version':rows[0]['version'],'config':Config.model_validate(rows[0]['config']).model_dump(mode='json')} if rows else {'version':0,'config':Config().model_dump(mode='json')}


def category_group(category, amount):
    return category['group'] if category.get('group','Auto') != 'Auto' else transaction_group(next(iter(category.get('aliases',[])),category['name']),amount)


def normalize_rule_text(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value)).casefold().split())


def bank_values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from bank_values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from bank_values(item)
    elif value is not None:
        yield normalize_rule_text(value)


def rule_matches(row, rule):
    needle = normalize_rule_text(rule['merchant'])
    if not needle:
        return False
    if rule.get('match_type', 'exact_merchant') == 'keyword':
        # Original bank values include unnamed Excel columns, not generated categories.
        if row.get('status') != 'pending':
            return False
        original = [row.get(k) for k in ('merchant_name', 'recipient', 'sender', 'description', 'transaction_type')]
        original.append(row.get('raw_data', {}))
        return any(needle in value for value in bank_values(original))
    return normalize_rule_text(row.get('merchant_name') or '') == needle


def apply_rules(records, config):
    for row in records:
        if row['status']=='approved':continue
        rule=next((r for r in config['rules'] if rule_matches(row, r)),None)
        if rule:
            c=next(c for c in config['categories'] if c['id']==rule['category_id'])
            row.update(category_id=c['id'],category=c['name'],transaction_group=category_group(c,row['amount']),status='auto')
    return records


def install(app,remote,identity,load):
    @app.get('/api/preferences')
    async def get_preferences(auth=Depends(identity)):
        return await preferences(remote,auth)

    @app.put('/api/preferences')
    async def save_preferences(body:Save,auth=Depends(identity)):
        result=await remote('POST','/rest/v1/rpc/save_finance_preferences',auth[0],json={'expected_version':body.version,'new_config':body.config.model_dump(mode='json')})
        if not result:raise HTTPException(409,'Налаштування змінено в іншій вкладці. Оновіть сторінку перед повторним редагуванням.')
        return {'version':result[0]['version'],'config':result[0]['config']}

    @app.get('/api/dashboard')
    async def get_dashboard(period:str=Query(pattern=r'^(19|20|21)\d{2}-(0[1-9]|1[0-2])$'), mode:str=Query(default='month',pattern='^(month|quarter)$'),currency:str=Query(default='PLN',pattern='^[A-Z]{3}$'),auth=Depends(identity)):
        data=await load(auth)
        pref=await preferences(remote,auth)
        return dashboard(data['transactions'],pref['config'],period,mode,currency)

    @app.put('/api/transactions/{transaction_id}')
    async def edit(transaction_id:UUID,body:Edit,auth=Depends(identity)):
        params={'id':f'eq.{transaction_id}','user_id':f'eq.{auth[1]}'}
        rows=await remote('GET','/rest/v1/finance_transactions',auth[0],params=params)
        if not rows:raise HTTPException(404,'Операцію не знайдено.')
        category=body.category.strip()
        if not category or category=='Needs Review':raise HTTPException(422,'Вкажіть категорію.')
        if body.category_id:
            pref=await preferences(remote,auth)
            c=next((c for c in pref['config']['categories'] if c['id']==body.category_id),None)
            if not c:raise HTTPException(422,'Категорію не знайдено.')
            category=c['name']
        if body.expected_updated_at:params['updated_at']=f'eq.{body.expected_updated_at}'
        result=await remote('PATCH','/rest/v1/finance_transactions',auth[0],params=params,headers={'Prefer':'return=representation'},json={'category':category,'category_id':body.category_id,'note':body.note,'status':'approved','transaction_group':category_group(c,rows[0]['amount']) if body.category_id else transaction_group(category,rows[0]['amount'])})
        if not result:raise HTTPException(409,'Операцію вже змінено. Оновіть список.')
        return result[0]

    @app.post('/api/rules/apply')
    async def historical_rules(auth=Depends(identity)):
        pref=await preferences(remote,auth)
        rows=(await load(auth))['transactions']
        count=0
        for row in rows:
            if row['status']=='approved':continue
            original_status=row['status']
            original=(row.get('category_id'),row['category'])
            apply_rules([row],pref['config'])
            if original==(row.get('category_id'),row['category']):continue
            result=await remote('PATCH','/rest/v1/finance_transactions',auth[0],params={'id':f"eq.{row['id']}",'user_id':f'eq.{auth[1]}','status':f'eq.{original_status}','updated_at':f"eq.{row['updated_at']}"},headers={'Prefer':'return=representation'},json={k:row[k] for k in ['category_id','category','status','transaction_group']})
            count+=len(result)
        return {'updated':count}
