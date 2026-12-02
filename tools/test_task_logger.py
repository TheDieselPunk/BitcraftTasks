"""Self-check for the task logger's board diffing. Run: python tools/test_task_logger.py"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from task_logger import Boards, read_tables   # noqa: E402


def task(slot, task_id, player='p1', trav=2, done=False):
    return {'entity_id': slot, 'player_entity_id': player, 'traveler_id': trav, 'task_id': task_id, 'completed': done}


def credit(credits, player='p1', trav=2):
    return {'entity_id': 900, 'player_entity_id': player, 'traveler_id': trav, 'credits': credits, 'last_reset': 0}


b = Boards()
b.load({'traveler_task_state': [([], [task(1, 10), task(2, 20), task(3, 30), task(4, 40), task(5, 50, trav=3)])],
        'traveler_task_credit_state': [([], [credit(42)])]})

# a hand-in: the slot gets the next task and credits go down
ev = b.apply({'traveler_task_state': [([task(1, 10)], [task(1, 11)])],
              'traveler_task_credit_state': [([credit(42)], [credit(41)])]})
assert ev == [{'player': 'p1', 'traveler': 2, 'changes': [['1', 10, 11]], 'board': [11, 20, 30, 40], 'credits': [42, 41]}], ev

# a row deleted and put back unchanged is no change
assert b.apply({'traveler_task_state': [([task(2, 20)], [task(2, 20)])]}) == []

# a finished task leaves the board
ev = b.apply({'traveler_task_state': [([task(3, 30)], [task(3, 30, done=True)])]})
assert ev[0]['changes'] == [['3', 30, None]] and ev[0]['board'] == [11, 20, 40], ev

# another traveler's board is reported on its own
ev = b.apply({'traveler_task_state': [([task(5, 50, trav=3)], [task(5, 51, trav=3)])]})
assert [(e['traveler'], e['changes']) for e in ev] == [(3, [['5', 50, 51]])], ev

# relay messages: rows as JSON strings (arrays from BitJita's relay, objects from bitcraftsync's)
msg = {'TransactionUpdateLight': {'update': {'tables': [{'table_name': 'traveler_task_state', 'updates': [
    {'deletes': ['[7,1,2,99,false]'], 'inserts': ['{"entity_id":7,"player_entity_id":1,"traveler_id":2,"task_id":98,"completed":false}']}]}]}}}
t = read_tables(msg)
assert t['traveler_task_state'][0][0][0]['task_id'] == 99 and t['traveler_task_state'][0][1][0]['task_id'] == 98, t
assert read_tables({'IdentityToken': {}}) is None
print('ok')
