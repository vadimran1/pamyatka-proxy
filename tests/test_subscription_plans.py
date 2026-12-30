"""Run locally: python -m unittest discover -s tests -p test_subscription_plans.py.
No external payment, user records, or database are used. The cursor verifies the
SQL contract and simulates its effects; PostgreSQL integration is a separate check.
"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api import auth

UID = '123456789012345678'
TX = '12345678-1234-1234-1234-123456789abc'
TX2 = '22345678-1234-1234-1234-123456789abc'
OID = 'abcdef1234567890abcdef12'
NOW = 1770000000


class FakePG:
    def __init__(self):
        self.orders = {}
        self.payments = {}
        self.subs = {}
        self.links = {}
        self.result = None
        self.rowcount = 0

    def __call__(self, fn, *args):
        return fn(self, *args)

    def fetchone(self):
        return self.result

    def execute(self, query, args=()):
        self.result = None
        self.rowcount = 0
        if query.startswith('SELECT COUNT(*) FROM pm_orders'):
            uid, after = args
            self.result = (sum(o['uid'] == uid and o['created'] > after for o in self.orders.values()),)
        elif query.startswith('INSERT INTO pm_orders'):
            oid, uid, rub, created, days = args
            self.orders[oid] = dict(uid=uid, rub=rub, created=created, days=days, tx=None)
        elif query.startswith('UPDATE pm_orders SET tx'):
            tx, oid, *rest = args
            if oid in self.orders and (not rest or self.orders[oid]['tx'] in (None,tx)):
                self.orders[oid]['tx'] = tx
                self.rowcount = 1
        elif query.startswith('SELECT uid, rub, days FROM pm_orders WHERE tx'):
            row = next((o for o in self.orders.values() if o['tx'] == args[0]), None)
            if row:
                self.result = (row['uid'], row['rub'], row['days'])
        elif query.startswith('SELECT uid, rub, days, tx FROM pm_orders'):
            oid, uid = args
            row = self.orders.get(oid)
            if row and row['uid'] == uid:
                self.result = (row['uid'], row['rub'], row['days'], row['tx'])
        elif query.startswith('SELECT dc FROM pm_links'):
            if args[0] in self.links:
                self.result = (self.links[args[0]],)
        elif query.startswith('INSERT INTO pm_payments'):
            tx, uid, rub, at, days = args
            if tx not in self.payments:
                self.payments[tx] = dict(uid=uid, rub=rub, at=at, days=days, status='CONFIRMED', until=None)
                self.result = (tx,)
        elif query.startswith('SELECT status FROM pm_payments'):
            if args[0] in self.payments:
                self.result = (self.payments[args[0]]['status'],)
        elif query.startswith('INSERT INTO pm_subs'):
            uid, init_until, now, compare, other_now, inc, updated = args
            self.subs[uid] = max(now, self.subs.get(uid, 0)) + inc
            self.result = (self.subs[uid],)
        elif query.startswith('SELECT until FROM pm_subs'):
            if args[0] in self.subs:
                self.result = (self.subs[args[0]],)
        elif query.startswith('UPDATE pm_payments SET until'):
            until, tx = args
            self.payments[tx]['until'] = until
        elif query.startswith("UPDATE pm_payments SET status = 'CHARGEBACKED'"):
            row = self.payments.get(args[0])
            if row and row['status'] == 'CONFIRMED':
                row['status'] = 'CHARGEBACKED'
                self.result = (row['uid'], row['days'])
        elif query.startswith('UPDATE pm_subs SET until = until -'):
            seconds, now, uid = args
            self.subs[uid] -= seconds
        else:
            raise AssertionError('Unexpected SQL: ' + query)

    def put_order(self, rub, days, tx=TX, uid=UID):
        self.orders[OID] = dict(uid=uid, rub=rub, days=days, tx=tx, created=NOW)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.pg = FakePG()
        p = patch.multiple(auth, pg=self.pg, PRICE=150, DAYS=30, EXTRA_PLANS=True,
                           PAY_READY=True, TG_LINKS={}, CLOSED=False)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(auth.time, 'time', return_value=NOW)
        p.start(); self.addCleanup(p.stop)

    def provider(self, amount, status='CONFIRMED', payload=None, currency='RUB'):
        return patch.object(auth, 'platega', return_value={'status':status,
            'paymentDetails':{'amount':amount,'currency':currency},
            'payload':payload if payload is not None else 'pm2:'+UID+':'+OID})

    def test_feature_flag_and_exact_tiers(self):
        self.assertEqual([(p['rub'],p['days']) for p in auth.subscription_plans().values()], [(150,30),(399,90),(1490,365)])
        for config in ({'EXTRA_PLANS':False}, {'PAY_READY':False}):
            with patch.multiple(auth, **config):
                self.assertEqual(list(auth.subscription_plans()), ['month'])
                self.assertIsNone(auth.selected_plan('year'))
        self.assertIsNone(auth.selected_plan('1-ruble'))

    def test_order_created_with_server_price_and_duration(self):
        for tier, rub, days in [('month',150,30),('quarter',399,90),('year',1490,365)]:
            with self.subTest(tier=tier), patch.object(auth, 'platega', return_value={'transactionId':TX,'url':'https://payment.platega.com/example'}) as p:
                self.assertEqual(auth.new_order(UID,tier),'https://payment.platega.com/example')
                method,path,body=p.call_args.args
                self.assertEqual((method,path),('POST','/v2/transaction/process'))
                self.assertEqual(body['paymentDetails'],{'amount':rub,'currency':'RUB'})
                self.assertEqual(self.pg.orders[body['orderId']]['days'], days)
                self.assertEqual(self.pg.orders[body['orderId']]['tx'], TX)
                self.assertEqual(body['payload'], 'pm2:'+UID+':'+body['orderId'])
        with patch.object(auth,'platega') as p:
            with self.assertRaises(ValueError): auth.new_order(UID,'invalid')
            p.assert_not_called()

    def test_exact_credit_and_duplicate_all_tiers(self):
        for rub,days in [(150,30),(399,90),(1490,365)]:
            self.pg.orders.clear(); self.pg.payments.clear(); self.pg.subs.clear()
            self.pg.put_order(rub,days)
            # Renew from remaining time instead of restarting expiry.
            self.pg.subs[UID]=NOW+10*86400
            with self.provider(rub):
                self.assertEqual(auth.settle(TX),('ok',UID,NOW+(10+days)*86400))
                self.assertEqual(auth.settle(TX),('duplicate',UID,NOW+(10+days)*86400))
            self.assertEqual(self.pg.payments[TX]['days'],days)

    def test_reject_insufficient_or_unconfirmed_amount(self):
        self.pg.put_order(1490,365)
        for amount,status,currency,expected in [(150,'CONFIRMED','RUB','too-little'),('NaN','CONFIRMED','RUB','too-little'),(1490,'PENDING','RUB','pending'),(1490,'CONFIRMED','USD','too-little')]:
            with self.subTest(expected=expected), self.provider(amount,status,currency=currency):
                self.assertEqual(auth.settle(TX)[0],expected)
                self.assertEqual(self.pg.payments,{})

    def test_chargeback_and_disable_after_order(self):
        self.pg.put_order(1490,365)
        with patch.object(auth,'EXTRA_PLANS',False), self.provider(1490):
            self.assertEqual(auth.settle(TX)[0],'ok')
        self.pg.subs[UID]+=30*86400
        with self.provider(1490,'CHARGEBACKED'):
            self.assertEqual(auth.settle(TX),('chargeback',UID,0))
            self.assertEqual(auth.settle(TX)[0],'chargeback-noop')
        self.assertEqual(self.pg.subs[UID],NOW+30*86400)
        with self.provider(1490):
            self.assertEqual(auth.settle(TX)[0],'chargeback-noop')
        self.assertEqual(self.pg.subs[UID],NOW+30*86400)

    def test_payment_and_chargeback_follow_linked_account(self):
        dc='876543210987654321';self.pg.put_order(399,90)
        self.pg.links[UID]=dc
        with self.provider(399): self.assertEqual(auth.settle(TX)[0],'ok')
        self.assertEqual(self.pg.subs[dc],NOW+90*86400)
        with self.provider(399,'CHARGEBACKED'):self.assertEqual(auth.settle(TX)[0],'chargeback')
        self.assertEqual(self.pg.subs[dc],NOW)

    def test_legacy_paid_order_without_days(self):
        self.pg.put_order(150,None)
        with self.provider(150,payload='pm1:'+UID):
            self.assertEqual(auth.settle(TX),('ok',UID,NOW+30*86400))
        self.assertEqual(self.pg.payments[TX]['days'],30)

    def test_legacy_chargeback_without_days(self):
        self.pg.subs[UID]=NOW+30*86400
        self.pg.payments[TX]=dict(uid=UID,rub=150,days=None,status='CONFIRMED')
        with self.provider(150,'CHARGEBACKED',payload='pm1:'+UID):
            self.assertEqual(auth.settle(TX)[0],'chargeback')
        self.assertEqual(self.pg.subs[UID],NOW)

    def test_callback_before_tx_persisted_and_unknown_order(self):
        self.pg.put_order(399,90,tx=None)
        with self.provider(399): self.assertEqual(auth.settle(TX)[0],'ok')
        self.assertEqual(self.pg.orders[OID]['tx'],TX)
        # A different transaction with same order payload cannot credit or replace the linked order.
        with self.provider(1490): self.assertEqual(auth.settle(TX2)[0],'unknown-order')
        self.assertNotIn(TX2,self.pg.payments)
        self.pg.orders.clear()
        with self.provider(1490):self.assertEqual(auth.settle(TX2)[0],'unknown-order')

    def test_legacy_yoomoney_default_credit(self):
        self.assertEqual(auth._pg_credit(self.pg,'ym:test',UID,Decimal('150')),('ok',NOW+30*86400))

    def request(self, path):
        h=object.__new__(auth.handler); h.path=path; h.headers={}
        h._go=lambda url:('redirect',url)
        h._html=lambda status,title,body:('html',status,title,body)
        h._send=lambda *args:('response',*args)
        h._tg_begin=lambda st:('tg',st)
        return h.do_GET()

    def test_choose_plan_on_legacy_client_and_confirm_explicit_choice(self):
        result=self.request('/auth?step=pay&uid='+UID)
        self.assertEqual(result[0:2],('response',200))
        self.assertIn('399 ₽',result[2]);self.assertIn('1490 ₽',result[2]);self.assertIn('plan=year',result[2])
        with patch.object(auth,'new_order',return_value='https://payment.example/ok') as p:
            self.assertEqual(self.request('/auth?step=pay&uid='+UID+'&plan=year')[0],'redirect')
            p.assert_called_once_with(UID,'year')
            self.assertEqual(self.request('/auth?step=pay&uid='+UID+'&plan=cheap')[0:2],('html',400))
        with patch.object(auth,'EXTRA_PLANS',False), patch.object(auth,'new_order',return_value='https://payment.example/ok') as p:
            self.assertEqual(self.request('/auth?step=pay&uid='+UID)[0],'redirect')
            p.assert_called_once_with(UID,'month')
            self.assertEqual(self.request('/auth?step=pay&uid='+UID+'&plan=year')[0:2],('html',400))

    def test_web_login_preserves_plan_in_both_flows(self):
        with patch.object(auth,'_who',return_value=(None,None)):
            result=self.request('/auth?step=buy&plan=quarter')
            self.assertEqual(parse_qs(urlparse(result[1]).query)['plan'],['quarter'])
        with patch.multiple(auth,TG_READY=True, CLIENT_ID='fake', CLIENT_SECRET='fake'):
            result=self.request('/auth?step=start&web=1&next=buy&plan=quarter')
            self.assertIn('plan=quarter',result[2])
            st=self.request('/auth?step=tg_start&web=1&next=buy&plan=quarter')[1]
            self.assertEqual(st['plan'],'quarter')
            discord=self.request('/auth?step=dc&web=1&next=buy&plan=year')
            state=auth.verify(parse_qs(urlparse(discord[1]).query)['state'][0])
            self.assertEqual(state['plan'],'year')
            self.assertEqual(parse_qs(urlparse(auth._web_return(state)).query)['plan'],['year'])
        with patch.object(auth,'_who',return_value=({'uid':UID},None)):
            result=self.request('/auth?step=buy&plan=year')
            self.assertEqual(parse_qs(urlparse(result[1]).query)['plan'],['year'])

if __name__ == '__main__': unittest.main()
