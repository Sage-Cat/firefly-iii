import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import monobank_sync as sync
from monobank_authorizations import PENDING_TAG, authorization, managed_pending
from test_monobank_sync import Ledger, asset, record, timestamp


class AuthorizationLedger(Ledger):
    def __init__(self, accounts):
        super().__init__(accounts)
        self.sequence = 0
        self.preconditions = []

    def request(self, method, path, data=None, **options):
        if options:
            self.preconditions.append((method, options))
            if len(options.get('bank_authorization_hash', '')) != 64:
                raise AssertionError('Authorization mutation must have a bound precondition')
        if method == 'DELETE':
            group = next(g for g in self.groups if g['id'] == path.split('/')[-1])
            assets = {a['id']: a['attributes'] for a in self.accounts}
            for own, value in sync.effects(group['attributes']['transactions'][0], assets).items():
                assets[own]['current_balance'] = sync.amount(sync.money(assets[own]['current_balance']) - value)
            self.groups.remove(group)
            return None
        result = super().request(method, path, data)
        if method == 'POST':
            group = self.groups[-1]
            self.sequence += 1
            group['id'] = str(1000 + self.sequence)
            j = group['attributes']['transactions'][0]
            j['transaction_journal_id'] = str(2000 + self.sequence)
            j.setdefault('source_id', '900')
            j.setdefault('destination_id', '901')
            j.setdefault('currency_code', 'UAH')
            result = {'data': copy.deepcopy(group)}
        return result


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.config = {'start_date': '2026-11-01', 'pending_authorizations': True,
                       'bindings': [{'bank_id': 'bank-a', 'firefly_id': '1', 'currency_code': 'UAH'}]}
        self.initial = record('initial', 10000, '2026-11-07T09:00:00', balance=10000, counterName='Customer')
        self.hold = record('hold', -1000, '2026-11-07T10:00:00', balance=9000,
                           hold=True, description='Glovo', counterName='Glovo')
        self.snapshot = {'client_info': {'request_started_at': timestamp('2026-11-08'),
                                        'data': {'accounts': [{'id': 'bank-a', 'currencyCode': 980, 'creditLimit': 0, 'balance': 10000}]}},
                         'statements': {sync.statement_file('bank-a'): {
                             'account_id': 'bank-a', 'fetched_at': timestamp('2026-11-08'),
                             'from': timestamp('2026-11-01'), 'refresh_from': timestamp('2026-11-01'),
                             'to': timestamp('2026-11-08'), 'items': [self.initial]}}}
        self.ledger = AuthorizationLedger([asset('1', 'UAH', '100.00')])
        self.apply()

    @property
    def items(self):
        return self.snapshot['statements'][sync.statement_file('bank-a')]['items']

    def balance(self, value):
        self.snapshot['client_info']['data']['accounts'][0]['balance'] = value

    def plan(self):
        frozen = sync.read_json(self.state/'baseline.json') if (self.state/'baseline.json').exists() else None
        return sync.plan_sync(self.config, self.snapshot, self.ledger.accounts, self.ledger.groups, frozen)

    def apply(self):
        planned = self.plan()
        return sync.apply_plan(self.ledger, planned, self.state, self.config)

    def pending(self):
        self.items.append(self.hold)
        self.balance(9000)
        self.assertEqual(self.apply()['create'], 1)
        return self.ledger.groups[-1]['attributes']['transactions'][0]

    def test_pending_spending_is_visible_and_repeat_does_not_duplicate(self):
        j = self.pending()
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'], '90.00')
        self.assertTrue(managed_pending(j))
        self.assertIn(PENDING_TAG, j['tags'])
        self.assertEqual(self.apply(), {'create': 0, 'update': 0, 'reuse': 2})
        self.assertEqual(len(self.ledger.groups), 2)
        self.assertFalse(self.plan()['openings'])

    def test_settlement_updates_same_row_and_clears_only_managed_status(self):
        j = self.pending()
        identifier = j['transaction_journal_id']
        self.hold['hold'] = False
        j.update(category_id='5', category_name='Chosen', budget_id='6', tags=j['tags']+['Manual'])
        notes = json.loads(j['notes']);notes['memo'] = 'Owner note';j['notes'] = json.dumps(notes)
        self.assertEqual(self.apply(), {'create': 0, 'update': 1, 'reuse': 1})
        self.assertEqual(j['transaction_journal_id'], identifier)
        self.assertEqual(authorization(j)['status'], 'settled')
        self.assertNotIn(PENDING_TAG, j['tags'])
        self.assertIn('Manual', j['tags'])
        self.assertEqual((j['category_id'], j['budget_id'], json.loads(j['notes'])['memo']), ('5','6','Owner note'))
        self.assertEqual(self.apply(), {'create': 0, 'update': 0, 'reuse': 2})

    def test_final_amount_correction_preserves_opening_and_category(self):
        j = self.pending();opening=self.ledger.accounts[0]['attributes']['opening_balance']
        self.hold.update(hold=False, amount=-950, balance=9050);self.balance(9050)
        j['category_name']='Chosen'
        self.assertEqual(self.apply()['update'], 1)
        self.assertEqual(j['amount'], '9.50')
        self.assertEqual(j['category_name'], 'Chosen')
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'], '90.50')
        self.assertEqual(self.ledger.accounts[0]['attributes']['opening_balance'], opening)

    def test_missing_pending_is_released_without_inventing_income(self):
        self.pending();self.items.remove(self.hold);self.balance(10000)
        planned=self.plan();self.assertEqual(len(planned['authorization_voids']), 1)
        self.assertEqual(self.apply()['void'], 1)
        self.assertEqual(len(self.ledger.groups), 1)
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'], '100.00')
        self.assertEqual(self.apply(), {'create':0,'update':0,'reuse':1})

    def test_zeroed_authorization_is_released(self):
        self.pending();self.hold.update(amount=0, balance=10000, hold=False);self.balance(10000)
        self.assertEqual(self.apply()['void'], 1)
        self.assertEqual(len(self.ledger.groups), 1)

    def test_missing_hold_outside_refreshed_coverage_is_not_deleted(self):
        self.pending();self.items.remove(self.hold);self.balance(10000)
        self.snapshot['statements'][sync.statement_file('bank-a')]['refresh_from']=timestamp('2026-11-07T11:00:00')
        with self.assertRaisesRegex(sync.Deferred, 'freshly covered'):
            self.plan()
        self.assertEqual(len(self.ledger.groups), 2)

    def test_settled_disappearance_is_never_automatically_deleted(self):
        self.pending();self.hold['hold']=False;self.apply()
        self.items.remove(self.hold);self.balance(10000)
        with self.assertRaisesRegex(sync.Deferred, 'predicted ledger'):
            self.plan()

    def test_missing_hold_requires_matching_account_and_source_capture(self):
        self.pending();self.items.remove(self.hold);self.balance(10000)
        envelope=self.snapshot['statements'][sync.statement_file('bank-a')]
        for field,value in [('account_id','other-bank'),('to',timestamp('2026-11-09')),('fetched_at',timestamp('2026-11-07'))]:
            old=envelope[field];envelope[field]=value
            with self.assertRaisesRegex(sync.Deferred,'coherent account-bound'):
                self.plan()
            envelope[field]=old

    def test_changed_bank_id_does_not_double_count_spending(self):
        old=self.pending();old_id=old['transaction_journal_id']
        old.update(category_id='5',category_name='Chosen',budget_id='6',bill_id='7',tags=old['tags']+['Manual'])
        notes=json.loads(old['notes']);notes['memo']='Owner note';old['notes']=json.dumps(notes)
        self.items.remove(self.hold);self.items.append(dict(self.hold,id='settled-new-id',hold=False))
        result=self.apply()
        self.assertEqual((result['void'],result['create']), (1,1))
        self.assertEqual(len(self.ledger.groups), 2)
        self.assertNotEqual(self.ledger.groups[-1]['attributes']['transactions'][0]['transaction_journal_id'],old_id)
        replacement=self.ledger.groups[-1]['attributes']['transactions'][0]
        self.assertEqual((replacement['category_name'],replacement['budget_id'],replacement['bill_id']),('Chosen','6','7'))
        self.assertEqual(json.loads(replacement['notes'])['memo'],'Owner note')
        self.assertIn('Manual',replacement['tags'])
        self.assertNotIn(PENDING_TAG,replacement['tags'])
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'90.00')
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2})

    def test_replacement_created_before_failed_delete_retains_owner_choices_on_retry(self):
        old=self.pending();old['category_name']='Chosen'
        self.items.remove(self.hold);self.items.append(dict(self.hold,id='settled-new-id',hold=False))
        native=self.ledger.request
        def fail_delete(method,path,data=None,**options):
            if method=='DELETE':raise sync.Deferred('Concurrent owner edit')
            return native(method,path,data,**options)
        with patch.object(self.ledger,'request',side_effect=fail_delete):
            with self.assertRaisesRegex(sync.Deferred,'Concurrent owner edit'):self.apply()
        self.assertEqual(len(self.ledger.groups),3)
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2,'void':1})
        self.assertEqual(self.ledger.groups[-1]['attributes']['transactions'][0]['category_name'],'Chosen')
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'90.00')

    def test_missing_release_after_a_later_settled_payment(self):
        self.pending()
        later=record('later',-500,'2026-11-07T11:00:00',balance=8500,counterName='Shop')
        self.items.append(later);self.balance(8500);self.apply()
        self.items.remove(self.hold);self.balance(9500)
        self.assertEqual(self.apply()['void'],1)
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'95.00')
        self.assertFalse(self.plan()['openings'])

    def test_replacement_retry_preserves_a_concurrent_owner_edit_for_review(self):
        old=self.pending();old['category_name']='First choice'
        self.items.remove(self.hold);self.items.append(dict(self.hold,id='settled-new-id',hold=False))
        native=self.ledger.request
        def fail_delete(method,path,data=None,**options):
            if method=='DELETE':raise sync.Deferred('Concurrent owner edit')
            return native(method,path,data,**options)
        with patch.object(self.ledger,'request',side_effect=fail_delete):
            with self.assertRaisesRegex(sync.Deferred,'Concurrent owner edit'):self.apply()
        old['category_name']='Latest owner choice'
        notes=json.loads(old['notes']);notes['memo']='New owner memo';old['notes']=json.dumps(notes)
        with self.assertRaisesRegex(sync.Deferred,'different owner metadata'):self.plan()
        self.assertIn(old,[g['attributes']['transactions'][0] for g in self.ledger.groups])
        self.assertEqual(json.loads(old['notes'])['memo'],'New owner memo')

    def test_release_guard_counts_only_holds_before_latest_remaining_row(self):
        self.pending()
        later=record('later',-500,'2026-11-07T11:00:00',balance=8500,counterName='Shop')
        last=dict(self.hold,id='new-hold',time=timestamp('2026-11-07T12:00:00'),amount=-200,balance=8300)
        self.items.extend([later,last]);self.balance(8300);self.apply()
        self.items.remove(self.hold);self.items.remove(last);self.balance(9500)
        for target in (9499,9501):
            self.balance(target)
            with self.assertRaisesRegex(sync.Deferred,'closing balance'):self.plan()
        self.balance(9500)
        self.assertEqual(self.apply()['void'],2)
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'95.00')

    def test_pending_tag_without_protocol_cannot_bypass_guard(self):
        j=self.pending();j['notes']='Owner replacement text';self.hold.update(hold=False,amount=-950,balance=9050);self.balance(9050)
        with self.assertRaisesRegex(sync.Deferred,'lost its protocol'):self.plan()
        self.assertEqual(j['amount'],'10.00')

    def test_ambiguous_id_replacement_leaves_category_for_owner_review(self):
        from bank_classification import plan
        old=self.pending();old['category_name']='Chosen'
        self.items.remove(self.hold)
        self.items.extend([dict(self.hold,id='settled-a',hold=False),dict(self.hold,id='settled-b',hold=False,balance=8000)])
        self.balance(8000)
        self.assertEqual(self.apply()['void'],1)
        replacements=[g['attributes']['transactions'][0] for g in self.ledger.groups[1:]]
        self.assertTrue(all(json.loads(j['notes'])['monobank_authorization_review'] for j in replacements))
        cfg={'version':1,'merchant_rules':[{'prefix':'Glovo','category':'Доставка їжі'}]}
        self.assertFalse(plan(cfg,self.ledger.groups,self.ledger.accounts,[],[])['updates'])

    def cancellation(self):
        return record('refund',1000,'2026-11-07T10:01:00',balance=10000,
                      description='Скасування. Glovo',counterName='Glovo')

    def test_explicit_refund_of_missing_pending_keeps_both_bank_legs(self):
        j=self.pending();self.items.remove(self.hold);self.items.append(self.cancellation());self.balance(10000)
        result=self.apply()
        self.assertEqual((result['create'],result['update']), (1,1))
        self.assertNotIn('void',result)
        self.assertEqual(len(self.ledger.groups),3)
        self.assertEqual(authorization(j)['status'],'settled')
        self.assertTrue(authorization(j)['cancelled_by'])
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'100.00')
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2})

    def test_explicit_refund_clears_pending_even_when_bank_keeps_hold_flag(self):
        j=self.pending();self.items.append(self.cancellation());self.balance(10000)
        self.assertEqual(self.apply()['update'],1)
        self.assertEqual(authorization(j)['status'],'settled')
        self.assertNotIn(PENDING_TAG,j['tags'])
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'100.00')

    def test_unexplained_bank_balance_difference_still_blocks_writes(self):
        self.pending();self.balance(9001)
        with self.assertRaisesRegex(sync.Deferred,'closing balance'):
            self.plan()

    def incoming_hold(self):
        row=record('income-hold',1000,'2026-11-07T10:00:00',balance=11000,hold=True,
                   description='Скасування. Glovo',counterName='Glovo')
        later=record('later',-500,'2026-11-07T11:00:00',balance=10500,counterName='Shop')
        self.items.extend([row,later]);self.balance(10500)
        return row

    def test_positive_pending_is_not_premature_income(self):
        self.incoming_hold()
        planned=self.plan()
        self.assertEqual(planned['targets'],{'1':'95.00'})
        self.assertEqual([leg['amount'] for leg in planned['awaiting_settlement'][0]['legs']],['10.00'])
        self.assertEqual(self.apply(),{'create':1,'update':0,'reuse':1})
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'95.00')
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2})
        self.assertFalse(self.plan()['openings'])

    def test_incoming_hold_is_imported_once_after_settlement(self):
        row=self.incoming_hold();self.apply()
        row['hold']=False
        self.assertEqual(self.apply(),{'create':1,'update':0,'reuse':2})
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'105.00')
        self.assertEqual(self.ledger.groups[-1]['attributes']['transactions'][0]['type'],'deposit')
        self.assertFalse(self.plan()['awaiting_settlement'])
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':3})

    def collect(self,items,balance,now='2026-11-09'):
        sync.save_json(self.state/'snapshot.json',self.snapshot)
        info={'accounts':[{'id':'bank-a','currencyCode':980,'creditLimit':0,'balance':balance}]}
        class Bank:
            def client_info(bank):return copy.deepcopy(info)
            def statement(bank,account,start,end):return [copy.deepcopy(i) for i in items if start<=i['time']<=end]
        with patch.object(sync.time,'time',return_value=timestamp(now)):
            self.snapshot=sync.collect(Bank(),self.config,self.state)

    def test_released_incoming_hold_needs_no_ledger_change(self):
        row=self.incoming_hold();self.apply()
        # The later row keeps its historical balance with the released hold.
        self.collect([i for i in self.items if i is not row],9500)
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2})
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'95.00')
        fresh=record('fresh',-100,'2026-11-09T12:00:00',balance=9400,counterName='Shop')
        self.collect(self.items+[fresh],9400,now='2026-11-10')
        self.assertFalse(self.snapshot['statements'][sync.statement_file('bank-a')]['released_holds'])
        self.assertEqual(self.apply(),{'create':1,'update':0,'reuse':2})

    def test_hold_released_around_a_later_row_is_explained(self):
        row=self.incoming_hold();self.apply()
        late=record('late',-200,'2026-11-08T12:00:00',balance=10300,counterName='Shop')
        self.collect([i for i in self.items if i is not row]+[late],9300)
        self.assertEqual(self.apply(),{'create':1,'update':0,'reuse':2})
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'93.00')

    def test_released_hold_explains_only_its_exact_amount(self):
        row=self.incoming_hold();self.apply()
        self.collect([i for i in self.items if i is not row],9499)
        with self.assertRaisesRegex(sync.Deferred,'closing balance'):
            self.plan()

    def test_incoming_hold_keeps_unexplained_differences_blocking(self):
        self.incoming_hold();self.balance(10501)
        with self.assertRaisesRegex(sync.Deferred,'closing balance'):
            self.plan()

    def test_managed_pending_cannot_turn_into_an_incoming_hold(self):
        self.pending();self.hold.update(amount=1000,balance=11000);self.balance(11000)
        with self.assertRaisesRegex(sync.Deferred,'contradicts'):
            self.plan()

    def test_posted_movement_returning_as_a_different_hold_blocks(self):
        row=self.incoming_hold();row['hold']=False;self.apply()
        row.update(hold=True,amount=800,balance=10800);self.items[-1]['balance']=10300;self.balance(10300)
        with self.assertRaisesRegex(sync.Deferred,'contradicts'):
            self.plan()

    def test_two_incoming_holds_wait_together(self):
        self.incoming_hold()
        second=record('income-hold-2',300,'2026-11-07T12:00:00',balance=10800,hold=True,
                      description='Скасування. Shop',counterName='Shop')
        self.items.append(second);self.balance(10800)
        planned=self.plan()
        self.assertEqual(planned['targets'],{'1':'95.00'})
        self.assertEqual(len(planned['awaiting_settlement']),2)

    def test_incoming_hold_settling_under_a_new_id_is_imported_once(self):
        row=self.incoming_hold();self.apply()
        settled=dict(row,id='settled-refund',hold=False)
        self.collect([i for i in self.items if i is not row]+[settled],10500)
        self.assertEqual(self.apply(),{'create':1,'update':0,'reuse':2})
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'105.00')

    def test_posted_movement_returning_as_the_same_hold_stays_posted(self):
        row=self.incoming_hold();row['hold']=False;self.apply()
        row['hold']=True
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2})
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'105.00')

    def test_incoming_hold_does_not_settle_its_pending_original(self):
        j=self.pending()
        self.items.append(dict(self.cancellation(),hold=True));self.balance(10000)
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2})
        self.assertTrue(managed_pending(j))
        self.assertEqual(self.ledger.accounts[0]['attributes']['current_balance'],'90.00')

    def test_plan_reports_holds_awaiting_settlement(self):
        self.incoming_hold();sync.save_json(self.state/'snapshot.json',self.snapshot)
        with patch.object(sync,'FireflyClient',return_value=self.ledger):
            result=sync.run('plan',cached=True,state_dir=self.state)
        self.assertEqual(result['awaiting_settlement'],1)

    def test_confirmed_merchant_rule_can_classify_a_managed_pending_payment(self):
        from bank_classification import plan
        j=self.pending()
        cfg={'version':1,'merchant_rules':[{'prefix':'Glovo','category':'Доставка їжі'}]}
        result=plan(cfg,self.ledger.groups,self.ledger.accounts,[],[])
        self.assertEqual(len(result['updates']),1)
        self.assertEqual(result['updates'][0]['journal_id'],j['transaction_journal_id'])
        self.assertEqual(result['updates'][0]['category'],'Доставка їжі')

    def test_collect_refreshes_the_oldest_authorization_beyond_seven_days(self):
        old=copy.deepcopy(self.snapshot);old['statements'][sync.statement_file('bank-a')]['items'].append(self.hold)
        old['statements'][sync.statement_file('bank-a')]['to']=timestamp('2026-11-19')
        sync.save_json(self.state/'snapshot.json',old)
        class Bank:
            def client_info(bank):return self.snapshot['client_info']['data']
            def statement(bank,account,start,end):
                bank.beginning=start
                return []
        bank=Bank()
        with patch.object(sync.time,'time',return_value=timestamp('2026-11-20')):
            result=sync.collect(bank,self.config,self.state)
        self.assertEqual(bank.beginning,self.hold['time'])
        self.assertEqual(result['statements'][sync.statement_file('bank-a')]['refresh_from'],self.hold['time'])

    def test_native_pending_retains_refresh_floor_after_source_changed_and_apply_failed(self):
        self.pending();self.items.remove(self.hold);self.balance(10000)
        old=copy.deepcopy(self.snapshot);old['statements'][sync.statement_file('bank-a')]['to']=timestamp('2026-11-19')
        sync.save_json(self.state/'snapshot.json',old)
        class Bank:
            MAX_STATEMENT_SECONDS=sync.BankClient.MAX_STATEMENT_SECONDS
            def client_info(bank):return self.snapshot['client_info']['data']
            def statement(bank,account,start,end):bank.beginning=start;return []
        bank=Bank()
        with patch.object(sync.time,'time',return_value=timestamp('2026-11-20')), \
                patch.object(sync,'BankClient',return_value=bank) as client,patch.object(sync,'FireflyClient',return_value=self.ledger):
            client.MAX_STATEMENT_SECONDS=bank.MAX_STATEMENT_SECONDS
            result=sync.run('plan',state_dir=self.state)
        self.assertEqual(bank.beginning,self.hold['time'])
        self.assertEqual(result['actions']['void'],1)
        self.assertEqual(len(self.ledger.groups),2)


class DeferredHoldTests(unittest.TestCase):
    """Holds without a managed protocol wait outside the ledger instead of stopping the import."""

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.state=Path(self.temp.name)
        self.config={'start_date':'2026-11-01','pending_authorizations':True,'self_names':['My Name'],
                     'approved_transfers':{},'own_ibans':{'UA000000000000000000000000003':'3'},
                     'bindings':[{'bank_id':'bank-a','firefly_id':'1','currency_code':'UAH'},
                                 {'bank_id':'bank-b','firefly_id':'2','currency_code':'UAH'}]}
        initial=record('initial',10000,'2026-11-07T09:00:00',balance=10000,counterName='Customer')
        self.snapshot={'client_info':{'request_started_at':timestamp('2026-11-08'),'data':{'accounts':[
            {'id':'bank-a','currencyCode':980,'creditLimit':0,'balance':10000},
            {'id':'bank-b','currencyCode':980,'creditLimit':0,'balance':0}]}},'statements':{}}
        for bank,items in (('bank-a',[initial]),('bank-b',[])):
            self.snapshot['statements'][sync.statement_file(bank)]={
                'account_id':bank,'fetched_at':timestamp('2026-11-08'),'from':timestamp('2026-11-01'),
                'refresh_from':timestamp('2026-11-01'),'to':timestamp('2026-11-08'),'items':items}
        self.ledger=AuthorizationLedger([asset('1','UAH','100.00'),asset('2','UAH','0'),asset('3','UAH','500.00')])
        self.apply()

    def items(self,bank):
        return self.snapshot['statements'][sync.statement_file(bank)]['items']

    def balances(self,a,b):
        accounts=self.snapshot['client_info']['data']['accounts']
        accounts[0]['balance'],accounts[1]['balance']=a,b

    def plan(self):
        return sync.plan_sync(self.config,self.snapshot,self.ledger.accounts,self.ledger.groups,
                              sync.read_json(self.state/'baseline.json') if (self.state/'baseline.json').exists() else None)

    def apply(self):
        return sync.apply_plan(self.ledger,self.plan(),self.state,self.config)

    def balance(self,account):
        return next(a['attributes']['current_balance'] for a in self.ledger.accounts if a['id']==account)

    def test_pending_own_transfer_waits_for_settlement(self):
        out=record('out',-1000,'2026-11-07T10:00:00',balance=9000,hold=True,description='На свою картку')
        incoming=record('in',1000,'2026-11-07T10:00:05',balance=1000,description='З чорної картки')
        self.config['approved_transfers']={sync.external_key('bank-a','out'):'2',sync.external_key('bank-b','in'):'1'}
        self.items('bank-a').append(out);self.items('bank-b').append(incoming);self.balances(9000,1000)
        planned=self.plan()
        self.assertEqual(planned['targets'],{'1':'100.00','2':'0.00'})
        self.assertEqual(len(planned['awaiting_settlement']),1)
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':1})
        out['hold']=False
        self.assertEqual(self.apply(),{'create':1,'update':0,'reuse':1})
        self.assertEqual(self.ledger.groups[-1]['attributes']['transactions'][0]['type'],'transfer')
        self.assertEqual((self.balance('1'),self.balance('2')),('90.00','10.00'))

    def test_transfer_already_posted_by_another_connector_covers_a_pending_leg(self):
        self.ledger.request('POST','/transactions',{'transactions':[{
            'type':'transfer','date':'2026-11-07T10:00:00+02:00','currency_id':'4','amount':'10.00',
            'source_id':'3','destination_id':'1','description':'Own card','external_id':'other-connector:1'}]})
        self.items('bank-a').append(record('in',1000,'2026-11-07T10:00:00',balance=11000,hold=True,
                                           counterIban='UA000000000000000000000000003'))
        self.balances(11000,0)
        planned=self.plan()
        self.assertEqual(planned['awaiting_settlement'][0]['existing_id'],self.ledger.groups[-1]['id'])
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':1})
        self.assertEqual((self.balance('1'),self.balance('3')),('110.00','490.00'))

    def test_posted_transfer_is_not_counted_for_a_second_pending_leg(self):
        self.ledger.request('POST','/transactions',{'transactions':[{
            'type':'transfer','date':'2026-11-07T10:00:00+02:00','currency_id':'4','amount':'10.00',
            'source_id':'3','destination_id':'1','description':'Own card','external_id':'other-connector:1'}]})
        iban='UA000000000000000000000000003'
        self.items('bank-a').extend([record('in',1000,'2026-11-07T10:00:00',balance=11000,counterIban=iban),
                                     record('in-2',1000,'2026-11-07T10:30:00',balance=12000,hold=True,counterIban=iban)])
        self.balances(12000,0)
        planned=self.plan()
        self.assertEqual(planned['awaiting_settlement'][0]['existing_id'],None)
        self.assertEqual(self.apply(),{'create':0,'update':0,'reuse':2})
        self.assertEqual(self.balance('1'),'110.00')

    def test_first_import_starts_without_a_deferred_hold(self):
        state=self.state/'first';state.mkdir()
        ledger=AuthorizationLedger([asset('1','UAH','100.00'),asset('2','UAH','0'),asset('3','UAH','500.00')])
        self.items('bank-a').append(record('in',1000,'2026-11-07T10:00:00',balance=11000,hold=True,
                                           description='Скасування. Shop',counterName='Shop'))
        self.balances(11000,0)
        planned=sync.plan_sync(self.config,self.snapshot,ledger.accounts,ledger.groups,None)
        self.assertEqual(planned['baseline']['accounts']['1'],'0.00')
        self.assertEqual(sync.apply_plan(ledger,planned,state,self.config),{'create':1,'update':0,'reuse':0})
        self.assertEqual(ledger.accounts[0]['attributes']['current_balance'],'100.00')


if __name__=='__main__':unittest.main()
