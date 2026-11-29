"""Self-check for reading the item a quest stage crafts from its name. Run: python tools/test_stage_items.py"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'api'))
from tasks import build_active_quests, craft_stage_item, name_index   # noqa: E402

items = {'1': 'Advanced Cart Wheel Set', '2': 'Advanced Cart Wheel Set Recipe', '3': 'Fine Ink', '4': 'Rough Ink',
         '5': "Expanded Automata's Heart I", '6': "Charged Automata's Heart II", '7': 'Windcatcher'}
index = name_index(items, {})

assert craft_stage_item('Craft a Windcatcher - First Clipper Upgrade', index) == ('7', 'item')    # exact name
assert craft_stage_item('Craft Cart Wheels - Cart III', index) == ('1', 'item')                  # one item holds it
assert craft_stage_item('Craft Ink', index) is None                                              # several tiers: no guess
assert craft_stage_item('Craft Expanded Heart Quest', index, ["Charged Automata's Heart II"]) == ('5', 'item')
assert craft_stage_item('Expand Heart Quest', index, []) is None
assert craft_stage_item('Go to Third Temple and Charge Heart Quest', index, ["Charged Automata's Heart II"]) is None

# a stage with only a knowledge condition still gets its crafted item
quests = {'quests': [{'questName': 'Reinventing the Wheel', 'currentStageName': 'Craft Cart Wheels - Cart III',
                      'currentStageConditions': [{'type': 'SecondaryKnowledge', 'value': 158487318}]}]}
needs = build_active_quests(quests, {}, {}, items, {})[0]['needs']
assert [(n['id'], n['from_name']) for n in needs] == [('1', True)], needs
print('ok')
