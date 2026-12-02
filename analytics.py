"""Pure Decimal analytics; no database or UI dependencies."""
from collections import defaultdict, Counter
from datetime import date, timedelta
from decimal import Decimal
import pandas as pd
from webapp.domain import amount_string
from webapp.subscriptions import subscription_overview


def category_label(row, categories):
    for c in categories:
        if row.get('category_id') == c['id'] or (not row.get('category_id') and row['category'] in c.get('aliases', [])):
            parent = next((p['name'] for p in categories if p['id'] == c.get('parent_id')), None)
            return f"{parent} / {c['name']}" if parent else c['name']
    return row['category']


def bounds(period, mode):
    y, m = map(int, period.split('-'))
    if mode == 'quarter':
        m = ((m-1)//3)*3+1
    start = date(y, m, 1)
    width = 3 if mode == 'quarter' else 1
    end_index = y*12+m-1+width
    end = date(end_index//12, end_index%12+1, 1)
    prev_index = y*12+m-1-width
    return start.isoformat(), end.isoformat(), date(prev_index//12,prev_index%12+1,1).isoformat()


def sums(rows):
    income = sum((Decimal(str(r['amount'])) for r in rows if Decimal(str(r['amount'])) > 0 and r['transaction_group'] != 'Transfer'), Decimal(0))
    expense = -sum((Decimal(str(r['amount'])) for r in rows if Decimal(str(r['amount'])) < 0 and r['transaction_group'] != 'Transfer'), Decimal(0))
    return {'income': str(income), 'expense': str(expense), 'savings': str(income-expense),
            'rate': str(((income-expense)/income*100).quantize(Decimal('.1'))) if income else None}


def balance_history(rows, period, currency):
    """Bank balances, not cumulative expenses. Keep ambiguous daily closes out."""
    records, skipped = [], 0
    for row in rows:
        if row.get('currency') != currency or row.get('transaction_type') == 'Blokada':
            continue
        raw = row.get('raw_data') or {}
        value = raw.get('Saldo po transakcji') if isinstance(raw, dict) else None
        try:
            if value is None or str(value).strip() == '':
                raise ValueError()
            records.append({'date': date.fromisoformat(row['transaction_date']).isoformat(),
                'balance': Decimal(amount_string(value)), 'amount': Decimal(amount_string(row['amount'])),
                'source': row.get('source_hash') or 'unknown', 'order': int(row.get('source_row', 0))})
        except (ValueError, TypeError, ArithmeticError):
            skipped += 1
    balance_df = pd.DataFrame(records, columns=['date', 'balance', 'amount', 'source', 'order'])
    candidates, ambiguous = [], set()
    for source, frame in balance_df.groupby('source'):
        sequence = frame.sort_values('order').to_dict('records')
        # Infer source direction using bank balance continuity, including same-day rows.
        def score(items):
            return sum(a['balance'] + b['amount'] == b['balance'] and a['date'] <= b['date']
                       for a, b in zip(items, items[1:]))
        forward, reverse = score(sequence), score(sequence[::-1])
        known = source != 'unknown' and max(forward, reverse) > 0 and forward != reverse
        if reverse > forward:
            sequence.reverse()
        by_date = defaultdict(list)
        for item in sequence:
            by_date[item['date']].append(item)
        for day, items in by_date.items():
            if len(items) == 1 or known or len({i['balance'] for i in items}) == 1:
                candidates.append(items[-1])
            else:
                ambiguous.add(day)
    by_date = defaultdict(set)
    for item in candidates:
        by_date[item['date']].add(item['balance'])
    points = []
    for day, balances in sorted(by_date.items()):
        if len(balances) != 1 or day in ambiguous:
            ambiguous.add(day)
            continue
        points.append({'date': day, 'balance': str(next(iter(balances)))})
    return {'month': [p for p in points if p['date'].startswith(period)], 'all': points,
            'skipped': skipped, 'ambiguous_days': len(ambiguous), 'currency': currency, 'period': period}


def category_history(rows, categories, year, currency):
    grouped = defaultdict(lambda: [Decimal(0) for _ in range(12)])
    for row in rows:
        if row['currency'] != currency or not row['transaction_date'].startswith(year) or row['transaction_group']=='Transfer':continue
        amount=Decimal(str(row['amount']))
        if amount>=0:continue
        grouped[category_label(row,categories)][int(row['transaction_date'][5:7])-1] -= amount
    return [{'name':name,'total':str(sum(values)), 'months':[{'period':f'{year}-{i+1:02}','amount':str(v)} for i,v in enumerate(values)]} for name,values in sorted(grouped.items())]


def daily_breakdown(rows, categories, start, end):
    amounts = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        amount = Decimal(str(row['amount']))
        if amount < 0 and row['transaction_group'] != 'Transfer':
            amounts[row['transaction_date']][category_label(row, categories)] -= amount
    result = []
    day = date.fromisoformat(start)
    while day.isoformat() < end:
        values = amounts[day.isoformat()]
        result.append({'date': day.isoformat(), 'total': str(sum(values.values(), Decimal(0))),
                       'categories': [{'name': name, 'amount': str(value)} for name, value in values.items()]})
        day += timedelta(days=1)
    return result


def dashboard(rows, config, period, mode, currency):
    start, end, prev = bounds(period, mode)
    currency_rows = [r for r in rows if r['currency'] == currency]
    current = [r for r in currency_rows if start <= r['transaction_date'] < end]
    previous = sums([r for r in currency_rows if prev <= r['transaction_date'] < start])
    total = sums(current)
    delta = Decimal(total['expense'])-Decimal(previous['expense'])
    by_category, by_day = defaultdict(Decimal), defaultdict(Decimal)
    for r in current:
        if Decimal(str(r['amount'])) < 0 and r['transaction_group'] != 'Transfer':
            by_category[category_label(r,config['categories'])] -= Decimal(str(r['amount']))
            by_day[r['transaction_date']] -= Decimal(str(r['amount']))
    months=[]
    for month in range(1,13):
        key=f'{period[:4]}-{month:02}'
        months.append({'period':key,**sums([r for r in currency_rows if r['transaction_date'].startswith(key)])})
    quarters=[]
    for q in range(4):
        subset=[r for r in currency_rows if r['transaction_date'][:4]==period[:4] and (int(r['transaction_date'][5:7])-1)//3==q]
        quarters.append({'period':f'{period[:4]}-{q*3+1:02}', 'label':f'Q{q+1}', **sums(subset)})
    budgets=[]
    for b in config['budgets']:
        if b['currency']!=currency or b['month'][:4]!=period[:4]:continue
        children={c['id'] for c in config['categories'] if c.get('parent_id')==b['category_id']}
        allowed=children|{b['category_id']}
        aliases={a for c in config['categories'] if c['id'] in allowed for a in c.get('aliases',[])}
        spent=-sum((Decimal(str(r['amount'])) for r in currency_rows if r['transaction_date'].startswith(b['month']) and Decimal(str(r['amount']))<0 and r['transaction_group']!='Transfer' and (r.get('category_id') in allowed or (not r.get('category_id') and r['category'] in aliases))),Decimal(0))
        name=next((c['name'] for c in config['categories'] if c['id']==b['category_id']), 'Категорія')
        budgets.append({**b,'name':name,'spent':str(spent),'remaining':str(Decimal(str(b['amount']))-spent)})
    goal_history = budgets
    budgets = [b for b in goal_history if start[:7] <= b['month'] < end[:7]]
    keys=Counter((r['transaction_date'],str(Decimal(str(r['amount']))),r['currency'],r.get('recipient'),r.get('sender'),r.get('merchant_name')) for r in rows)
    duplicates=[r['id'] for r in rows if keys[(r['transaction_date'],str(Decimal(str(r['amount']))),r['currency'],r.get('recipient'),r.get('sender'),r.get('merchant_name'))]>1]
    return {'goal_history':goal_history, 'day_breakdown':daily_breakdown(current, config['categories'], start, end), 'category_history':category_history(rows,config['categories'],period[:4],currency),'subscriptions':subscription_overview(rows,config),'balance':balance_history(rows, period, currency),'totals':total,'previous':previous,'expense_delta':str(delta),'categories':[{'name':k,'amount':str(v),'percent':str((v/Decimal(total['expense'])*100).quantize(Decimal('.1'))) if Decimal(total['expense']) else '0'} for k,v in sorted(by_category.items(),key=lambda x:-x[1])], 'days':[{'name':k,'amount':str(v)} for k,v in sorted(by_day.items())], 'months':months,'quarters':quarters,'budgets':budgets,'duplicate_ids':duplicates,'pending':sum(r['status']=='pending' for r in rows),'start':start,'end':end,'top':sorted([r for r in current if Decimal(str(r['amount']))<0 and r['transaction_group']!='Transfer'],key=lambda r:Decimal(str(r['amount'])))[:5]}

