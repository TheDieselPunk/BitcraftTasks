"""Self-check for the claim recommendation's buying math and task credit resets. Run: python tools/test_recommend.py"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'api'))
import _lib                                    # noqa: E402
from recommend import buy_task, plan_claim     # noqa: E402
from tasks import CREDIT_PERIOD, build_credits  # noqa: E402

KEY = ('10', 'item')


def task(qty, reward, traveler='Svim'):
    return {'traveler': traveler, 'reward': reward, 'items': [{'key': KEY, 'name': 'Plank', 'qty': qty}]}


def stall(units, bundle, cost, claim='c1'):
    return {'claim': claim, 'price': cost / bundle, 'units': units, 'bundle': bundle, 'cost': cost,
            'stall': {'label': 'Stall', 'stand': False}}


# a stall sells whole bundles: 7 units from bundles of 5 for 30 each costs 2 bundles
offer = stall(10, 5, 30)
stock = {KEY: [[offer['price'], offer['units'], 'c1', 0, offer]]}
b = buy_task(task(7, 100), stock, {}, False)
assert b['spend'] == 60, b

# what the player owns is used first: owning 3 leaves 4 to buy, still one bundle short of 5 -> 1 bundle
assert buy_task(task(7, 100), stock, {'10': 3}, False)['spend'] == 30

# not enough for sale: None
assert buy_task(task(11, 100), stock, {}, False) is None

# two tasks share 5 units of market stock: only the better one is planned, the other is outbid
market = {'claim': 'c1', 'price': 2, 'units': 5, 'bundle': 1, 'cost': 2, 'stall': None}
plan = plan_claim(['c1'], [task(5, 50), task(5, 80, 'Brico')], {'c1': {KEY: [market]}}, {})
assert [t['reward'] for t in plan['tasks']] == [80] and len(plan['costly']) == 1, plan
assert plan['profit'] == 80 - 10, plan

# a task that costs more than it pays isn't planned
plan = plan_claim(['c1'], [task(5, 10)], {'c1': {KEY: [market]}}, {})
assert not plan['tasks'] and plan['costly'], plan

# credits: a reset that has passed since lastReset refills them to the weekly cap
now = time.time()
tasks_data = {'weeklyCredits': [{'traveler_type': 'Svim', 'weekly_task_credits': 6}],
              'taskCredits': {'2': {'credits': 1, 'lastReset': now - CREDIT_PERIOD - 60},
                              '5': {'credits': 2, 'lastReset': now - 60}}}
by = {c['traveler']: c for c in build_credits(tasks_data)}
assert by['Svim']['credits'] == 6 and by['Svim']['next_reset'] > now, by
assert by['Brico']['credits'] == 2 and abs(by['Brico']['next_reset'] - (now - 60 + CREDIT_PERIOD)) < 1, by

# crafting status skips an "Unpack ... Package" recipe when the item has a real one
unpack = {'name': 'Unpack {1}', 'consumedItems': [1], 'craftedItemStacks': [{'item_id': 10, 'quantity': 1}],
          'consumedItemStacks': [{'item_id': 11, 'quantity': 1}]}
real   = {'name': 'Saw {0}', 'consumedItems': [1], 'craftedItemStacks': [{'item_id': 10, 'quantity': 1}],
          'consumedItemStacks': [{'item_id': 12, 'quantity': 2}]}
_lib.cached_get = lambda path, *a: {'craftingRecipes': [unpack, real]}
info = _lib.get_craft_info('10', 'item', 3, {'12': 6}, {}, {})
assert info['status'] == 'yes' and info['details'][0]['id'] == '12' and info['details'][0]['need'] == 6, info
print('ok')
