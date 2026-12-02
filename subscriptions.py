"""Recurring-payment suggestions are evidence, not proof of an active contract."""
from collections import defaultdict
from datetime import date, timedelta, datetime
from decimal import Decimal
from calendar import monthrange
from statistics import median
from hashlib import sha256
from zoneinfo import ZoneInfo


def advance(day, cycle):
    if cycle == 'weekly': return day + timedelta(days=7)
    months = 12 if cycle == 'yearly' else 1
    index = day.year * 12 + day.month - 1 + months
    y,m = index//12,index%12+1
    return date(y,m,min(day.day,monthrange(y,m)[1]))


def subscription_overview(rows, config, today=None):
    today = today or datetime.now(ZoneInfo('Europe/Warsaw')).date()
    saved=config.get('subscriptions',[])
    excluded={(s['merchant'].strip().casefold(),s['currency']) for s in saved}
    groups=defaultdict(list)
    for r in rows:
        merchant=(r.get('merchant_name') or '').strip()
        if merchant and Decimal(str(r['amount']))<0 and r['transaction_group']!='Transfer' and r.get('transaction_type')!='Blokada':
            groups[(merchant.casefold(),r['currency'])].append(r)
    candidates=[]
    for (merchant,currency),items in groups.items():
        if (merchant,currency) in excluded:continue
        # One observation per date: overlapping imports must not create periodicity.
        by_date={r['transaction_date']:r for r in items}
        observations=[by_date[d] for d in sorted(by_date)][-8:]
        if len(observations)<3:continue
        dates=[date.fromisoformat(r['transaction_date']) for r in observations]
        gaps=[(b-a).days for a,b in zip(dates,dates[1:])]
        cycle=next((c for c,low,high in [('weekly',5,9),('monthly',25,35),('yearly',350,380)] if all(low<=g<=high for g in gaps)),None)
        amounts=[abs(Decimal(str(r['amount']))) for r in observations]
        average=median(amounts)
        if not cycle or max(amounts)-min(amounts)>max(Decimal('1'),average*Decimal('.1')):continue
        key=sha256((merchant+'|'+currency).encode()).hexdigest()[:24]
        if key in config.get('dismissed_subscriptions',[]):continue
        if (today-dates[-1]).days > {'weekly':18,'monthly':70,'yearly':760}[cycle]:continue
        last=observations[-1]
        candidates.append({'id':key,'name':last['merchant_name'],'merchant':last['merchant_name'],'category_id':last.get('category_id'), 'category':last['category'],'amount':str(amounts[-1]),'currency':currency,'cycle':cycle,'last_payment':dates[-1].isoformat(),'next_payment':advance(dates[-1],cycle).isoformat(),'evidence_count':len(observations)})
    totals=defaultdict(Decimal)
    active=[]
    for sub in saved:
        item=dict(sub)
        matched=groups.get((sub['merchant'].strip().casefold(),sub['currency']),[])
        last=max((r['transaction_date'] for r in matched),default=None)
        item['last_payment']=last
        due=sub.get('next_payment') or (advance(date.fromisoformat(last),sub['cycle']).isoformat() if last else None)
        item['next_payment']=due
        item['overdue']=bool(due and due<today.isoformat() and sub['status']=='active')
        if sub['status']=='active':
            amount=Decimal(str(sub['amount']))
            totals[sub['currency']]+=amount*Decimal(52)/12 if sub['cycle']=='weekly' else amount/12 if sub['cycle']=='yearly' else amount
        active.append(item)
    return {'items':active,'suggestions':candidates,'monthly_totals':{c:str(v.quantize(Decimal('.01'))) for c,v in totals.items()},'as_of':today.isoformat()}
