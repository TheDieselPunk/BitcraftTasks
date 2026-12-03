"""
GET /api/tasks?player_id=X&region_id=R&x=X&z=Z

Returns all incomplete traveler tasks for a player, enriched with:
- Item names (from /api/items + /api/cargo catalogs)
- Player inventory counts per item
- Crafting status per item (yes/partial/no/none)
- Market price in the player's region (every market in a region shares its listings), at the market
  nearest the player (x, z)
- Skill level requirement per task
Plus per-traveler weekly task credits, the reroll cost, the quests that unlock more task tiers, every
quest the player has active (with what its current stage asks for), the player's crafts in progress (what
they'll make: it counts toward quests until collected), and
each traveler's task pool (every task they can hand the player, for the weekly stock estimate).
Optional: username=Name (needed to check quest level requirements), region_id=R (the player's region,
for market prices; storage elsewhere is labelled with its region).
"""

import json
import math
import sys
import os
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(__file__))
from recommend import pages, read_tasks, task_pool, unlocked_tiers
import _relay
import _travelers
CACHE_S = 60   # seconds Vercel's CDN may serve this response from cache

from _lib import api_get, build_inv_map, build_inv_detail_map, build_name_maps, get_craft_info, get_player_housing_items, get_skill_levels, merge_housing, cors_headers, \
    distance, market_item, nearest_markets


TRAVELERS = {
    1: 'Rumbagh',
    2: 'Svim',
    3: 'Heimlich',
    5: 'Brico',
    6: 'Alesi',
    7: 'Ramparte',
}

# weeklyCredits names some travelers by role instead of by name
TRAVELER_TYPE = {'Alesi': 'Tamer', 'Ramparte': 'Slayer'}

SKILL_NAMES = {
    13: 'Cooking',
    15: 'Construction',
    17: 'Taming',
    18: 'Slayer',
    19: 'Merchanting',
    21: 'Sailing',
}

CREDIT_PERIOD = 7 * 24 * 3600   # task credits refill weekly (Thursdays ~14:46 UTC)

# Keyword in an "Unlock ... Tasks" reward name → the traveler whose tasks it unlocks
UNLOCK_TRAVELER = {
    'Construction': 'Brico',
    'Cooking':      'Heimlich',
    'Merchanting':  'Rumbagh',
    'Rumbagh':      'Rumbagh',
    'Sailor':       'Svim',
    'Tamer':        'Alesi',
    'Slayer':       'Ramparte',
}
QUEST_STATUS_ORDER = {'in_progress': 0, 'ready': 1, 'next': 2, 'locked': 3}


def get_quest_catalog():
    first  = api_get('/api/quests', {'limit': 100, 'page': 1})
    quests = list(first.get('quests', []))
    for page in range(2, (first.get('totalPages') or 1) + 1):
        quests += api_get('/api/quests', {'limit': 100, 'page': page}).get('quests', [])
    return quests


def build_quests(catalog, player_quests, levels, inv_map, inv_detail, items_map, cargo_map):
    """
    Quests that unlock more traveler tasks: ones in progress, ones ready to start, ones that come next
    (the player's levels are high enough and every earlier quest is in progress, ready or next), and for
    travelers with none of those, the next locked one.
    Returns [{name, traveler, unlocks, status, needs: [{id, type, name, qty, have, where}], requires: [str], after: [str]}].
    where = [{qty, label, container, place, elsewhere}]: the containers holding what the player has.
    requires = what a locked quest still needs; after = the earlier quests a next quest waits on.
    """
    by_id     = {q.get('id'): q for q in catalog}
    mine      = {q.get('questChainDescId'): q for q in player_quests}
    completed = {qid for qid, q in mine.items() if q.get('completed')}

    def item_name(c):
        iid = str(c.get('item_id', ''))
        if str(c.get('item_type', '')).lower() == 'cargo':
            return cargo_map.get(iid) or iid
        return items_map.get(iid) or iid

    def needs(conds):
        return [{'id': str(c.get('item_id')), 'type': 'cargo' if str(c.get('item_type', '')).lower() == 'cargo' else 'item',
                 'name': item_name(c), 'qty': c.get('quantity', 1), 'have': inv_map.get(str(c.get('item_id')), 0),
                 'where': inv_detail.get(str(c.get('item_id')), [])}
                for c in conds if c.get('type') == 'ItemStack']

    found = []
    for q in catalog:
        if q.get('id') in completed or q.get('unstartable'):
            continue
        unlocks = [n for n in (item_name(r) for r in q.get('rewards', []) if r.get('type') == 'ItemStack')
                   if n.startswith('Unlock ') and n.endswith(' Tasks')]
        if not unlocks:
            continue
        label    = unlocks[0][len('Unlock '):]
        traveler = next((t for k, t in UNLOCK_TRAVELER.items() if k in label), '?')
        started  = mine.get(q.get('id'))
        low, prev = [], []   # unmet level requirements, unfinished earlier quests
        if not started:
            for r in q.get('requirements', []):
                if r.get('type') == 'Level' and int(levels.get(str(r.get('skill_id')), 0)) < r.get('level', 0):
                    low.append(f"{SKILL_NAMES.get(r.get('skill_id'), 'Skill')} {r.get('level')}")
                elif r.get('type') == 'QuestChain' and r.get('value') not in completed:
                    prev.append(r.get('value'))
        if started:
            status, conds = 'in_progress', started.get('currentStageConditions') or []
        else:
            status = 'locked' if low or prev else 'ready'
            conds  = [c for s in q.get('stageDetails', []) for c in s.get('completionConditions', [])]
        found.append({
            'name':     q.get('name', ''),
            'traveler': traveler,
            'unlocks':  label,
            'status':   status,
            'needs':    needs(conds),
            '_id':      q.get('id'),
            '_low':     low,
            '_prev':    prev,
            '_level':   max((r.get('level', 0) for r in q.get('requirements', []) if r.get('type') == 'Level'), default=0),
        })

    # A locked quest comes next when the levels are met and each earlier quest is already on the way
    by_quest = {f['_id']: f for f in found}
    changed  = True
    while changed:
        changed = False
        for f in found:
            if f['status'] == 'locked' and not f['_low'] and \
                    all(p in by_quest and by_quest[p]['status'] != 'locked' for p in f['_prev']):
                f['status'] = 'next'
                changed = True

    def quest_name(qid):
        return (by_id.get(qid) or {}).get('name') or 'an earlier quest'

    active = {f['traveler'] for f in found if f['status'] != 'locked'}
    shown  = [f for f in found if f['status'] != 'locked']
    for trav in sorted({f['traveler'] for f in found} - active):
        shown.append(min((f for f in found if f['traveler'] == trav), key=lambda f: f['_level']))
    shown.sort(key=lambda f: (QUEST_STATUS_ORDER[f['status']], f['traveler'], f['_level']))
    for f in shown:
        f['requires'] = f['_low'] + [quest_name(p) for p in f['_prev']] if f['status'] == 'locked' else []
        f['after']    = [quest_name(p) for p in f['_prev']] if f['status'] == 'next' else []
        for k in ('_id', '_low', '_prev', '_level'):
            del f[k]
    return shown


CRAFT_VERBS = ('craft', 'make', 'cook', 'brew', 'forge', 'build', 'construct', 'smelt', 'refine')


def name_index(items_map, cargo_map):
    """{lowercased name: (id, type)} for every item and cargo, to find the item a stage names."""
    index = {}
    for typ, names in (('cargo', cargo_map), ('item', items_map)):   # items win a name both have
        for iid, name in names.items():
            if name:
                index[name.lower()] = (iid, typ)
    return index


HEART_TIERS = ('I', 'II', 'III', 'IV', 'V', 'VI')
NOT_CRAFTED = (' recipe', ' knowledge', ' unlock', ' scroll', ' output')   # names of items that aren't the thing made


def craft_stage_item(stage_name, index, reward_names=()):
    """
    The item a "Craft Reinforced Skiff Hull - First Skiff Upgrade" stage asks the player to make, as (id, type),
    or None. Stages like this list no items in the quest data (the game checks the craft itself), so the item is
    read from the name: the words after the verb as an item's exact name, else the one item name that holds
    them ("Craft Cart Wheels" makes an Advanced Cart Wheel Set).
    Heart stages ("Expand Heart Quest", "Upgrade Heart Fourth Time Quest") name no item: they make the Expanded
    Automata's Heart one tier below the Charged Heart the quest rewards (reward_names).
    """
    base  = stage_name.split(' - ')[0].strip()
    if base.lower().endswith(' dialogue'):
        return None
    if base.lower().endswith(' quest'):
        base = base[:-len(' quest')]
    words = base.split()
    if len(words) < 2:
        return None
    verb = words[0].lower()
    if 'heart' in base.lower() and verb in ('craft', 'expand', 'upgrade'):
        for r in reward_names:
            tier = r.rsplit(' ', 1)[-1]
            if r.lower().startswith("charged automata's heart ") and tier in HEART_TIERS[1:]:
                return index.get(f"expanded automata's heart {HEART_TIERS[HEART_TIERS.index(tier) - 1]}".lower())
        return None
    if verb not in CRAFT_VERBS:
        return None
    rest  = ' '.join(w for w in words[1:] if w.lower() not in ('a', 'an', 'the')).lower()
    forms = [n for n in (rest, rest[:-1] if rest.endswith('s') else None, rest[:-2] if rest.endswith('es') else None) if n]
    for name in forms:
        if name in index:
            return index[name]
    for form in forms:
        hits = [n for n in index if f' {form} ' in f' {n} ' and not n.endswith(NOT_CRAFTED)]
        if len(hits) == 1:   # several ("Craft Ink": every tier's ink) would be a guess
            return index[hits[0]]
    return None


def build_active_quests(my_quests, inv_map, inv_detail, items_map, cargo_map):
    """
    Every quest the player has started and not finished, with what its current stage asks for.
    Returns [{id, name, stage_id, stage, stage_index, total_stages, tracked, needs, other, rewards}].
    needs = [{id, type, name, qty, have, where, consumed, from_name}] for the stage's item conditions;
            from_name = a stage with no item conditions that names an item to craft ("Craft Reinforced Skiff Hull"):
            1 of that item, read from the stage name
    other = how many of the stage's conditions aren't items (go somewhere, learn something: done in game).
    """
    names  = {str(k): v.get('name') for k, v in (my_quests.get('items') or {}).items() if isinstance(v, dict)}
    skills = {str(k): v for k, v in (my_quests.get('skills') or {}).items()}
    index  = name_index(items_map, cargo_map)

    def name_of(iid, cargo):
        return (cargo_map.get(iid) if cargo else items_map.get(iid)) or names.get(iid) or iid

    out = []
    for q in my_quests.get('quests') or []:
        if q.get('completed'):
            continue
        conds = q.get('currentStageConditions') or []
        needs = []
        for c in conds:
            if c.get('type') != 'ItemStack':
                continue
            iid   = str(c.get('item_id'))
            cargo = str(c.get('item_type', '')).lower() == 'cargo'
            needs.append({'id': iid, 'type': 'cargo' if cargo else 'item', 'name': name_of(iid, cargo),
                          'qty': c.get('quantity', 1), 'have': inv_map.get(iid, 0), 'where': inv_detail.get(iid, []),
                          'consumed': bool(c.get('is_consumed', True))})
        if not needs:   # no items listed, maybe only a knowledge check ("Craft Cart Wheels - Cart III")
            reward_names = [name_of(str(r.get('item_id')), str(r.get('item_type', '')).lower() == 'cargo')
                            for r in (q.get('rewards') or []) + (q.get('implicitRewards') or []) if r.get('type') == 'ItemStack']
            made = craft_stage_item(q.get('currentStageName') or '', index, reward_names)
            if made:
                iid, typ = made
                needs.append({'id': iid, 'type': typ, 'name': name_of(iid, typ == 'cargo'), 'qty': 1,
                              'have': inv_map.get(iid, 0), 'where': inv_detail.get(iid, []), 'consumed': False,
                              'from_name': True})
        rewards = []
        for r in (q.get('rewards') or []) + (q.get('implicitRewards') or []):
            if r.get('type') == 'Experience':
                rewards.append(f"{r.get('quantity', 0):,} {skills.get(str(r.get('skill_id'))) or 'skill'} XP")
            elif r.get('type') == 'ItemStack':
                iid = str(r.get('item_id'))
                qty = r.get('quantity', 1)
                rewards.append(f"{qty}× {name_of(iid, str(r.get('item_type', '')).lower() == 'cargo')}" if qty != 1
                               else name_of(iid, str(r.get('item_type', '')).lower() == 'cargo'))
        out.append({
            'id':           q.get('questChainDescId'),
            'name':         q.get('questName') or '',
            'stage_id':     str(q.get('stageId') or ''),   # the relay's quest_chain_state.stage_id, to spot a stage moving on
            'stage':        q.get('currentStageName') or '',
            'stage_index':  q.get('currentStageIndex') or 0,
            'total_stages': q.get('totalStages') or len(q.get('stages') or []),
            'tracked':      bool(q.get('tracked')),
            'needs':        needs,
            'other':        sum(1 for c in conds if c.get('type') != 'ItemStack'),
            'rewards':      rewards,
        })
    out.sort(key=lambda q: (not q['tracked'], q['name'].lower()))
    return out


_output_of = {}   # "... Output" item id -> (item id, type, name) it becomes when collected, per warm instance


def collected_as(iid, name):
    """What a passive craft's output item turns into when it's collected: a "Sturdy Tanned Pelt Output" is
    a roll on a list that almost always gives a Sturdy Tanned Pelt. Other items are themselves."""
    if not name.endswith(' Output'):
        return None
    if iid not in _output_of:
        try:
            rolls = api_get(f'/api/items/{iid}').get('itemListPossibilities') or []
        except Exception:
            return None
        odds = {}
        for r in rolls:
            t = r.get('targetItem') or {}
            k = (str(r.get('targetId')), 'cargo' if r.get('isCargo') else 'item', t.get('name') or '')
            odds[k] = odds.get(k, 0) + (r.get('chance') or 0)
        _output_of[iid] = max(odds, key=odds.get) if odds else None
    return _output_of[iid]


def build_pending_crafts(crafts, passive, items_map, cargo_map):
    """
    What the player's crafts will hand them: crafts in progress at stations and passive crafts (refining,
    tanning...) that are running or waiting to be collected. Their ingredients are already used up, so the
    output counts toward quests until it's collected into storage.
    Returns (crafts, recipes):
      crafts  = [{key, kind: 'craft' | 'passive', recipe_id, count, building, claim, done}]
      recipes = {recipe_id: {building, outputs: [{id, type, name, qty}]}}: what one craft makes, so the page
                can read crafts the relay reports by their recipe
    """
    listed = {(str(i.get('id')), typ): i.get('name') for resp in (crafts, passive)
              for field, typ in (('items', 'item'), ('cargos', 'cargo')) for i in (resp or {}).get(field) or []}

    def name_of(iid, typ):
        return (cargo_map.get(iid) if typ == 'cargo' else items_map.get(iid)) or listed.get((iid, typ)) or iid

    def outputs(row):
        out = []
        for c in row.get('craftedItem') or []:
            iid, typ = str(c.get('item_id')), 'cargo' if str(c.get('item_type', '')).lower() == 'cargo' else 'item'
            name = name_of(iid, typ)
            real = collected_as(iid, name) if typ == 'item' else None
            if real:
                iid, typ, name = real[0], real[1], real[2] or name_of(real[0], real[1])
            out.append({'id': iid, 'type': typ, 'name': name, 'qty': c.get('quantity') or 1})
        return out

    pending, recipes = [], {}
    for kind, rows in (('craft', (crafts or {}).get('craftResults') or []), ('passive', (passive or {}).get('craftResults') or [])):
        for row in rows:
            rid = str(row.get('recipeId'))
            if rid not in recipes:
                recipes[rid] = {'building': row.get('buildingName') or '', 'outputs': outputs(row)}
            pending.append({
                'key':       str(row.get('entityId')),
                'kind':      kind,
                'recipe_id': rid,
                'count':     row.get('craftCount') or 1 if kind == 'craft' else 1,
                'building':  row.get('buildingName') or '',
                'claim':     row.get('claimName') or '',
                'done':      row.get('completed') if kind == 'craft' else row.get('status') == 'complete',
            })
    return pending, recipes


def relay_player_state(player_id, region_id, catalog, quest_catalog):
    """
    The player's tasks, task credits and quests read off the live relay, in the shape of BitJita's
    /players/{id}/traveler-tasks and /players/{id}/quests. BitJita sometimes answers with none at all (while its
    relay reloads), so these stand in. The relay only has ids: names, items and stages come from the catalogs.
    catalog = (task rows, first page) from /api/traveler-tasks; quest_catalog = /api/quests rows.
    Returns (tasks_data, my_quests), either None if the relay has nothing for the player.
    """
    pid = int(player_id)
    t = _relay.snapshot(int(region_id), [
        f'SELECT * FROM traveler_task_state WHERE player_entity_id = {pid}',
        f'SELECT * FROM traveler_task_credit_state WHERE player_entity_id = {pid}',
        f'SELECT * FROM quest_chain_state WHERE player_entity_id = {pid}',
    ])

    def secs(v):   # a SpacetimeDB timestamp may come as a number or wrapped
        if isinstance(v, dict):
            v = next(iter(v.values()), 0)
        if isinstance(v, list):
            v = v[-1] if v else 0
        v = int(v or 0)
        return v // 1_000_000 if v > 10**12 else v

    rows, first = catalog or ([], {})
    by_task = {r.get('id'): r for r in rows}
    tasks = [{**by_task[r['task_id']], 'taskId': r['task_id'], 'travelerId': r['traveler_id'],
              'entityId': r['entity_id'], 'completed': bool(r.get('completed'))}
             for r in t.get('traveler_task_state') or [] if r.get('task_id') in by_task]
    credits = {str(r['traveler_id']): {'credits': r.get('credits', 0), 'lastReset': secs(r.get('last_reset'))}
               for r in t.get('traveler_task_credit_state') or []}
    tasks_data = {'tasks': tasks, 'taskCredits': credits, 'items': first.get('items') or {},
                  'cargo': first.get('cargo') or {}} if tasks or credits else None

    by_quest = {q.get('id'): q for q in quest_catalog or []}
    quests = []
    for r in t.get('quest_chain_state') or []:
        q = by_quest.get(r.get('quest_chain_desc_id'))
        if not q:
            continue
        stages  = q.get('stages') or []
        details = {s.get('id'): s for s in q.get('stageDetails') or []}
        stage   = details.get(r.get('stage_id')) or {}
        quests.append({
            'questChainDescId':        q.get('id'),
            'questName':               q.get('name') or '',
            'completed':               bool(r.get('completed')),
            'tracked':                 bool(r.get('tracked')),
            'stageId':                 r.get('stage_id'),
            'currentStageName':        stage.get('name') or '',
            'currentStageIndex':       stages.index(r.get('stage_id')) if r.get('stage_id') in stages else 0,
            'totalStages':             len(stages),
            'currentStageConditions':  stage.get('completionConditions') or [],
            'rewards':                 q.get('rewards') or [],
            'implicitRewards':         q.get('implicitRewards') or [],
        })
    my_quests = {'quests': quests, 'items': {}, 'skills': {str(k): v for k, v in SKILL_NAMES.items()}} if quests else None
    return tasks_data, my_quests


def build_credits(tasks_data):
    """
    Per-traveler task credits from the traveler-tasks response.
    Returns [{traveler, credits, weekly, next_reset}] sorted by traveler name.
    The reset is global, but lastReset only advances when the player is active,
    so the next reset is the first weekly step from lastReset that is still ahead.
    """
    weekly = {w.get('traveler_type'): w.get('weekly_task_credits') for w in tasks_data.get('weeklyCredits') or []}
    now = time.time()
    credits = []
    for tid, c in (tasks_data.get('taskCredits') or {}).items():
        name   = (TRAVELERS.get(int(tid)) if str(tid).isdigit() else None) or str(tid)
        last   = c.get('lastReset')
        cap    = weekly.get(TRAVELER_TYPE.get(name, name))
        amount = c.get('credits', 0)
        next_reset = None
        if last:
            periods    = max(1, math.ceil((now - last) / CREDIT_PERIOD))
            next_reset = last + periods * CREDIT_PERIOD
            if periods > 1 and cap is not None:
                amount = cap   # a reset has passed since lastReset, so credits are full again
        credits.append({
            'traveler':   name,
            'traveler_id': int(tid) if str(tid).isdigit() else None,
            'credits':    amount,
            'weekly':     cap,
            'next_reset': next_reset,
        })
    credits.sort(key=lambda c: c['traveler'])
    return credits


def build_pool(catalog_rows, catalog_first, held_raw, quests, my_quests, levels, inv_map, items_map, cargo_map):
    """
    Every task each traveler can give the player (the tiers they've unlocked), as
    {traveler: [{id, reward, items: [{id, type, name, qty, have}]}]}.
    """
    catalog = read_tasks({**catalog_first, 'tasks': catalog_rows})
    if not catalog:
        return {}
    held     = read_tasks(held_raw)
    gated, unlocked = unlocked_tiers(quests, my_quests, items_map)
    pool = {}
    for t in task_pool(catalog, held, gated, unlocked, levels):
        items = [{'id': iid, 'type': typ, 'qty': i['qty'], 'have': inv_map.get(iid, 0),
                  'name': (cargo_map if typ == 'cargo' else items_map).get(iid) or i['name']}
                 for i in t['items'] for iid, typ in [i['key']]]
        pool.setdefault(t['traveler'], []).append({'id': t['id'], 'reward': t['reward'], 'items': items})
    return pool


def build_tasks(tasks_data, inv_map, inv_detail, items_map, cargo_map):
    tasks = []
    for task in tasks_data.get('tasks', []):
        if task.get('completed'):
            continue

        traveler_id = task.get('travelerId')
        traveler    = TRAVELERS.get(traveler_id) or (task.get('description') or '').split(' ')[0] or '?'
        reward   = next(
            (r.get('quantity', 0) for r in task.get('rewardedItems', []) if r.get('item_id') == 1),
            0
        )

        items = []
        for req in task.get('requiredItems', []):
            is_cargo = req.get('item_type') == 'cargo'
            catalog  = tasks_data.get('cargo' if is_cargo else 'items', {})
            info     = catalog.get(req['item_id']) or catalog.get(str(req['item_id'])) or {}
            id_str   = str(req['item_id'])
            name     = info.get('name') or (cargo_map if is_cargo else items_map).get(id_str) or id_str
            qty      = req.get('quantity', 1)
            have     = inv_map.get(id_str, 0)

            items.append({
                'id':           id_str,
                'name':         name,
                'type':         req.get('item_type', 'item'),
                'qty':          qty,
                'inv_have':     have,
                'inv_locations': inv_detail.get(id_str, []),
            })

        if not items:
            continue

        exp      = task.get('rewardedExperience') or {}
        level    = task.get('levelRequirement') or {}
        skill_id = level.get('skill_id') or exp.get('skill_id')
        tasks.append({
            'id':          task.get('taskId'),
            'entity_id':   str(task.get('entityId') or ''),   # matches the live relay's traveler_task_state rows
            'traveler':    traveler,
            'traveler_id': traveler_id,
            'description': task.get('description', ''),
            'reward':      reward,
            'exp_qty':     exp.get('quantity', 0),
            'exp_skill_id': str(exp.get('skill_id', '')),
            'skill_name':  SKILL_NAMES.get(skill_id, traveler),
            'min_level':   level.get('min_level'),
            'max_level':   level.get('max_level'),
            'items':       items,
        })

    return tasks


def nearest_order_claim(order_lists, px, pz):
    """Fallback market when the relay can't list the region's markets: the nearest claim with an order."""
    best = None
    for orders in order_lists:
        for o in orders:
            x, z = o.get('claimLocationX'), o.get('claimLocationZ')
            if x is None or z is None:
                continue
            d = distance(px, pz, float(x), float(z)) if px is not None else 0
            if best is None or d < best['dist']:
                best = {'id': str(o.get('claimEntityId', '')), 'name': o.get('claimName', ''), 'dist': d}
    if best and px is None:
        best['dist'] = None
    return best


def region_price(orders, qty, hub):
    """[{claimId, claimName, price, available, distance}] for the region's cheapest order, sold at the hub
    market, or [] if the region doesn't list qty units. distance is raw units from the player."""
    prices = []
    for o in orders:
        try:
            prices.append(int(o['priceThreshold']))
        except (KeyError, TypeError, ValueError):
            continue
    available = sum(int(o.get('quantity') or 0) for o in orders)
    if not prices or available < qty:
        return []
    return [{'claimId': (hub or {}).get('id', ''), 'claimName': (hub or {}).get('name', ''), 'price': min(prices),
             'available': available, 'distance': (hub or {}).get('dist')}]


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self._send(200, {})

    def do_GET(self):
        params    = parse_qs(urlparse(self.path).query)
        player_id = params.get('player_id', [''])[0].strip()
        username  = params.get('username',  [''])[0].strip()
        region_id = params.get('region_id', [''])[0].strip() or None

        try:   # the player's position, for the nearest market
            px = float(params.get('x', [''])[0])
            pz = float(params.get('z', [''])[0])
        except ValueError:
            px = pz = None

        if not player_id:
            self._send(400, {'error': 'player_id parameter is required'})
            return

        try:
            # Fetch all data in parallel
            results = {}
            warnings = []
            _warn_names = {
                'tasks':   'traveler tasks',
                'inv':     'player inventory',
                'items':   'item catalog',
                'cargo':   'cargo catalog',
                'housing': 'housing storage',
                'quests':  'quest list',
                'my_quests': 'player quests',
                'levels':  'skill levels',
                'regions': 'region names',
                'catalog': 'task catalog',
                'crafts':  'crafts in progress',
                'passive': 'passive crafts',
                'knowledge': 'your traveler knowledge',
                'trades':  'traveler trades',
            }
            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = {
                    pool.submit(api_get, f'/api/players/{player_id}/traveler-tasks'): 'tasks',
                    pool.submit(api_get, f'/api/players/{player_id}/inventories'):    'inv',
                    pool.submit(api_get, '/api/items'):                               'items',
                    pool.submit(api_get, '/api/cargo'):                               'cargo',
                    pool.submit(get_player_housing_items, player_id):                 'housing',
                    pool.submit(get_quest_catalog):                                   'quests',
                    pool.submit(api_get, f'/api/players/{player_id}/quests'):         'my_quests',
                    pool.submit(api_get, '/api/regions'):                             'regions',
                    pool.submit(pages, '/api/traveler-tasks', 'tasks'):               'catalog',
                    pool.submit(api_get, f'/api/players/{player_id}/crafts'):         'crafts',
                    pool.submit(api_get, f'/api/players/{player_id}/passive-crafts'): 'passive',
                }
                if username:
                    futures[pool.submit(get_skill_levels, username, player_id)] = 'levels'
                    futures[pool.submit(_travelers.player_knowledge, player_id, region_id)] = 'knowledge'
                    futures[pool.submit(_travelers.static_data, region_id)] = 'trades'
                for f in as_completed(futures):
                    key = futures[f]
                    try:
                        results[key] = f.result()
                    except Exception:
                        results[key] = {} if key in ('tasks', 'inv', 'my_quests', 'levels', 'crafts', 'passive') else ([], {}) if key == 'catalog' else []
                        warnings.append(f'Could not load {_warn_names.get(key, key)} from BitJita')

            # BitJita sometimes has no tasks or quests for a player at all (while its relay reloads): read
            # them off the live relay instead
            if region_id and (not (results.get('tasks') or {}).get('tasks') or not (results.get('my_quests') or {}).get('quests')):
                try:
                    live_tasks, live_quests = relay_player_state(player_id, region_id, results.get('catalog'),
                                                                 results.get('quests'))
                except Exception:
                    live_tasks = live_quests = None
                if live_tasks and not (results.get('tasks') or {}).get('tasks'):
                    results['tasks'] = {**(results.get('tasks') or {}), **live_tasks}
                if live_quests and not (results.get('my_quests') or {}).get('quests'):
                    results['my_quests'] = live_quests

            # The list includes finished tasks too, so an empty one is a gap in the data, not "all done":
            # say so (which also keeps the CDN from caching it)
            if not (results.get('tasks') or {}).get('tasks') and not any('traveler tasks' in w for w in warnings):
                warnings.append('BitJita returned no traveler tasks for you right now; try Refresh in a minute')

            tasks_data   = results.get('tasks', {})
            inv_data     = results.get('inv', {})
            items_raw    = results.get('items', {})
            cargo_raw    = results.get('cargo', {})
            housing_items = results.get('housing', []) or []
            items_data = items_raw.get('items',  items_raw) if isinstance(items_raw, dict) else items_raw
            cargo_data = cargo_raw.get('cargos', cargo_raw) if isinstance(cargo_raw, dict) else cargo_raw

            inv_map              = build_inv_map(inv_data)
            region_names         = {str(r.get('regionId')): r.get('regionName') for r in results.get('regions') or []}
            inv_detail           = build_inv_detail_map(inv_data, region_names, region_id)
            items_map, cargo_map = build_name_maps(items_data, cargo_data)

            merge_housing(inv_map, inv_detail, housing_items)

            tasks = build_tasks(tasks_data, inv_map, inv_detail, items_map, cargo_map)

            # Tasks no longer expire on a timer; travelers have weekly credits instead
            meta = {
                'credits':     build_credits(tasks_data),
                'reroll_cost': tasks_data.get('rerollCreditCost'),
                # each container's item counts, so the page can swap in live counts for the ones the relay sees
                'inv_bags':    {str(b.get('entityId')): build_inv_map({'inventories': [b]})
                                for b in inv_data.get('inventories', []) if b.get('entityId')},
                'quests':      build_quests(results.get('quests') or [], (results.get('my_quests') or {}).get('quests', []),
                                            results.get('levels') or {}, inv_map, inv_detail, items_map, cargo_map),
                'active_quests': build_active_quests(results.get('my_quests') or {}, inv_map, inv_detail, items_map, cargo_map),
                **dict(zip(('pending_crafts', 'craft_recipes'),
                           build_pending_crafts(results.get('crafts'), results.get('passive'), items_map, cargo_map))),
                'pool':       build_pool(*results.get('catalog') or ([], {}), tasks_data, results.get('quests') or [],
                                          (results.get('my_quests') or {}).get('quests', []), results.get('levels') or {},
                                          inv_map, items_map, cargo_map),
                'warnings':    warnings,
            }
            # What leveling each traveler's skill still unlocks; left out when levels or trades are unknown
            if results.get('levels') and results.get('trades'):
                meta['level_unlocks'] = _travelers.level_unlocks(
                    results['levels'], results.get('knowledge') or None,
                    lambda i, ty: (cargo_map if ty == 'cargo' else items_map).get(i, f'item {i}'), region_id)

            if not tasks:
                self._send(200, {'tasks': [], **meta})
                return

            # Enrich crafting info — one API call per unique item, in parallel
            seen = {}
            unique = []
            for t in tasks:
                for item in t['items']:
                    k = f"{item['id']}|{item['type']}"
                    if k not in seen:
                        seen[k] = None
                        unique.append(item)

            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = {
                    pool.submit(get_craft_info, it['id'], it['type'], it['qty'], inv_map, items_map, cargo_map, results.get('levels')): f"{it['id']}|{it['type']}"
                    for it in unique
                }
                for f in as_completed(futures):
                    k = futures[f]
                    try:
                        seen[k] = f.result()
                    except Exception:
                        seen[k] = {'status': 'none', 'details': [], 'building': ''}

            # Attach craft_info back to items
            for t in tasks:
                for item in t['items']:
                    k = f"{item['id']}|{item['type']}"
                    item['craft_info'] = seen.get(k, {'status': 'none', 'details': [], 'building': ''})

            # Market prices: every market in a region shares the region's listings, so take the region's
            # cheapest order and point at the market nearest the player
            if region_id:
                unique_items = {(item['id'], item['type']) for t in tasks for item in t['items']}
                # plus the ingredients still missing, so crafting from bought ingredients can be priced
                unique_items |= {(d['id'], d['type']) for ci in seen.values() if ci for d in ci['details'] if d['have'] < d['need']}
                with ThreadPoolExecutor(max_workers=10) as pool:
                    hub_f   = pool.submit(nearest_markets, px, pz, [region_id])
                    futures = {pool.submit(market_item, itype, iid): iid for iid, itype in unique_items}
                    orders  = {}
                    for f in as_completed(futures):
                        try:
                            orders[futures[f]] = [o for o in f.result().get('sellOrders', [])
                                                  if str(o.get('regionId')) == region_id]
                        except Exception:
                            orders[futures[f]] = []
                            warnings.append(f'Could not load market orders for item {futures[f]}')
                    hub = hub_f.result().get(region_id) or nearest_order_claim(orders.values(), px, pz)
                for t in tasks:
                    for item in t['items']:
                        item['market_prices'] = region_price(orders.get(item['id'], []), item['qty'], hub)
                        # market_price = lowest for backward-compat cost calculation
                        item['market_price'] = item['market_prices'][0]['price'] if item['market_prices'] else None
                for ci in seen.values():
                    for d in (ci or {}).get('details', []):
                        if d['have'] < d['need']:
                            mp = region_price(orders.get(d['id'], []), d['need'] - d['have'], hub)
                            d['market_price'] = mp[0]['price'] if mp else None
                            d['market_claim'] = mp[0]['claimName'] if mp else ''

            self._send(200, {'tasks': tasks, **meta})

        except Exception as e:
            self._send(500, {'error': str(e)})

    def _send(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        for k, v in cors_headers(status, body, CACHE_S).items():
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass
