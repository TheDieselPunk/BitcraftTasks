"""
GET /api/quest_prices?items=ID:TYPE:QTY,...&regionId=R&x=X&z=Z&username=Name&player_id=P

Cheapest way to buy QTY of each quest item in the player's region, from claim markets, from
stalls that sell for Hex Coin and from travelers' Hex Coin trades (Rumbagh's sandpaper: travelers are
everywhere, so these have no place; trades the player hasn't unlocked are left out). Every market in a region shares the region's listings, so market
orders are bought at that region's market nearest the player. Stall stock is checked against what the stall actually holds.
For items the region can't supply in full, how to craft the rest: the recipe, the ingredients the
player still needs (player_id gives what they have) and where to buy those in the region.

Returns:
  - items: {id: {buy, cost, short, picks: [{units, cost, unit, claim, source, seller, stand, dist}], craft?}}
    short = units that can't be bought in the region; dist is in display units (raw / 3)
    source = 'market' | 'stall' | 'traveler'
    seller = the market order's owner, the traveler, or the stall to look for, like "sfmason's Sturdy Barter Stall (Rumbagh T1 5)"
    stand = sold from a Trader Stand, which can be moved or packed away, so it may not be at the claim
    craft = {recipe, building, crafts, makes, per_craft, levels: [{skill, level, have}],
             ingredients: [{id, type, name, per, qty, have, where, buy, cost, short, picks}]}
    per_craft = units one craft makes; per = how many of the ingredient one craft uses
    an ingredient that isn't for sale has its own craft (same shape), up to CRAFT_DEPTH levels deep
    where = [{qty, label, container, place, elsewhere}]: the player's containers holding the ingredient
  - offers: {id: [{claim, region, region_id, x, z, price, bundle, units, source, seller, stand}]}: for the items
    and the crafting ingredients priced, every offer within ROUTE_RADIUS of the player in any region, for planning
    a shopping route, plus every region's market orders (at that region's market nearest the player), for quests
    the player's region can't supply: one trip to another region's market (price is per bundle)
  - travelers: {id: [{traveler, price, bundle}]}: travelers' Hex Coin trades for the items and ingredients priced
  - region: region name
"""

import json
import sys
import os
import math
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(__file__))
import _travelers
CACHE_S = 120   # seconds Vercel's CDN may serve this response from cache

from _lib import api_get, distance, cors_headers, get_claims, build_inv_map, build_inv_detail_map, get_player_housing_items, \
    get_skill_levels, market_item, merge_housing, nearest_markets

INFINITE_STOCK = 2_000_000_000
HEX_COIN_ID    = '1'
ROUTE_RADIUS   = 3000   # how far (display units) to look for shopping-route stops, in any region
CRAFT_DEPTH    = 3      # recipe levels to follow for ingredients that aren't for sale

# Recipes rarely change, so the ones quests can need are stored: {"item:ID" | "cargo:ID": {craftingRecipes}}.
# Refresh with: python tools/build_quest_recipes.py
try:
    with open(os.path.join(os.path.dirname(__file__), 'quest_recipes.json'), encoding='utf-8') as f:
        STORED_RECIPES = json.load(f).get('recipes', {})
except (OSError, ValueError):
    STORED_RECIPES = {}
_fetched_recipes = {}   # recipes looked up on BitJita for items the stored file doesn't have


def dist_h(px, pz, x, z):
    if None in (px, pz, x, z):
        return None
    return round(distance(px, pz, float(x), float(z)) / 3)


def fetch(path):
    try:
        return api_get(path)
    except Exception:
        return None


def get_all_stalls():
    """All stalls (every page). Returns (stalls, failed_page_count)."""
    first  = api_get('/api/stalls', {'limit': 100, 'page': 1})
    stalls = list(first.get('stalls', []))
    failed = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = [pool.submit(api_get, '/api/stalls', {'limit': 100, 'page': p})
                 for p in range(2, (first.get('totalPages') or 1) + 1)]
        for f in pages:
            try:
                stalls += f.result().get('stalls', [])
            except Exception:
                failed += 1
    return stalls, failed


def player_items(player_id, home_region):
    """({item_id: qty}, {item_id: [{qty, label, container, place, elsewhere}]}) across the player's inventories,
    banks and house storage."""
    with ThreadPoolExecutor(max_workers=3) as pool:
        inv_f     = pool.submit(api_get, f'/api/players/{player_id}/inventories')
        houses_f  = pool.submit(get_player_housing_items, player_id)
        regions_f = pool.submit(fetch, '/api/regions')
        inv_data, houses, regions = inv_f.result(), houses_f.result(), regions_f.result() or []
    names = {str(r.get('regionId')): r.get('regionName') for r in regions}
    have, where = build_inv_map(inv_data), build_inv_detail_map(inv_data, names, home_region)
    merge_housing(have, where, houses)
    return have, where


def stall_offers(stalls, wanted, me):
    """Hex Coin offers for wanted (id, type) keys: [{key, stall, bundle, price, trades}]."""
    offers = []
    for st in stalls:
        if not st.get('claimName') or (st.get('ownerName') or '').lower() == me:
            continue
        for o in st.get('orders', []):
            req   = o.get('requiredItems') or []
            stock = o.get('remainingStock', 0)
            if o.get('requiredCargo') or len(req) != 1 or str(req[0].get('itemId')) != HEX_COIN_ID \
                    or req[0].get('quantity', 0) <= 0 or stock == 0:
                continue
            for field, typ in (('offerItems', 'item'), ('offerCargo', 'cargo')):
                for off in o.get(field) or []:
                    key = (str(off.get('itemId') or off.get('cargoId') or ''), typ)
                    if key in wanted:
                        offers.append({'key': key, 'stall': st, 'bundle': max(off.get('quantity', 1), 1),
                                       'price': req[0]['quantity'],
                                       'trades': None if stock >= INFINITE_STOCK else stock})
    return offers


def stall_buildings(st, claim_inv):
    """The claim buildings that are this stall. Deployable stands aren't buildings, so they have none."""
    return [b for b in (claim_inv or {}).get('buildings', []) if str(b.get('entityId')) == str(st.get('entityId'))]


def stall_label(st, claim_inv):
    """How to spot a stall in town: its owner, type and nickname, or a deployable stand's own name."""
    owner     = st.get('ownerName') or ''
    buildings = stall_buildings(st, claim_inv)
    if not buildings:
        return st.get('nickname') or owner
    name, nick = buildings[0].get('buildingName') or 'Stall', buildings[0].get('buildingNickname')
    name = f'{name} ({nick})' if nick else name
    return f"{owner}'s {name}" if owner else name


def stall_stock(offer, claim_inv, owner_inv):
    """Units of the item the stall actually holds, or None if the stall's container wasn't found."""
    st, iid = offer['stall'], offer['key'][0]
    buildings = stall_buildings(st, claim_inv)
    if buildings:
        return sum((s.get('contents') or {}).get('quantity', 0) for b in buildings for s in b.get('inventory', [])
                   if str((s.get('contents') or {}).get('item_id')) == iid)
    bags = [b for b in (owner_inv or {}).get('inventories', []) if str(b.get('entityId')) == str(st.get('entityId'))]
    if bags:
        return sum((p.get('contents') or {}).get('quantity', 0) for b in bags for p in b.get('pockets', [])
                   if str((p.get('contents') or {}).get('itemId')) == iid)
    return None


def cheapest(need, sources):
    """Buy `need` units from the cheapest sources first."""
    left, cost, picks = need, 0, []
    for s in sorted(sources, key=lambda s: (s['price'] / s['bundle'], s['dist'] if s['dist'] is not None else math.inf)):
        if left <= 0:
            break
        trades = min(math.ceil(left / s['bundle']), s['units'] // s['bundle'])
        if trades <= 0:
            continue
        units = trades * s['bundle']
        cost += trades * s['price']
        left -= units
        picks.append({'units': units, 'cost': trades * s['price'], 'unit': round(s['price'] / s['bundle']),
                      'claim': s['claim'], 'source': s['source'], 'seller': s['seller'], 'stand': s['stand'], 'dist': s['dist']})
    return {'buy': need, 'cost': cost, 'short': max(0, left), 'picks': picks}


def pick_recipe(detail):
    """The recipe to craft an item with, or None. "Unpack ... Package" recipes need a package made from the
    item itself, and "Revert to Expanded Automata's Heart" needs the next heart up, so any other recipe comes first."""
    recipes = [r for r in (detail or {}).get('craftingRecipes') or [] if r.get('consumedItems')]
    return next((r for r in recipes if not (r.get('name') or '').startswith(('Unpack', 'Revert'))), recipes[0]) if recipes else None


def slim_recipe(r):
    """Just the recipe fields craft_plan reads, for the stored recipe file."""
    return {
        'name':              r.get('name', ''),
        'buildingName':      r.get('buildingName', ''),
        'outputQuantity':    r.get('outputQuantity'),
        'craftedItems':      [{'id': o.get('id'), 'quantity': o.get('quantity'), 'name': o.get('name')} for o in r.get('craftedItems') or []],
        'consumedItems':     [{'id': c.get('id'), 'quantity': c.get('quantity'), 'itemType': c.get('itemType'),
                               'name': c.get('name')} for c in r.get('consumedItems') or []],
        'levelRequirements': [{'skill_id': l.get('skill_id'), 'level': l.get('level'),
                               'skill': {'name': (l.get('skill') or {}).get('name')}} for l in r.get('levelRequirements') or []],
    }


def detail_path(key):
    return f'/api/{"cargo" if key[1] == "cargo" else "items"}/{key[0]}'


def recipe_detail(key):
    """{craftingRecipes: [recipe]} for an (id, type) key: from the stored recipe file (tools/build_quest_recipes.py
    writes it for every quest item and their ingredients), else from BitJita, kept for the warm instance."""
    k = f'{key[1]}:{key[0]}'
    if k in STORED_RECIPES:
        return STORED_RECIPES[k]
    if k not in _fetched_recipes:
        detail = fetch(detail_path(key))
        if detail is None:
            return None   # failed: try again next time
        _fetched_recipes[k] = {'craftingRecipes': [slim_recipe(r) for r in detail.get('craftingRecipes') or []]}
    return _fetched_recipes[k]


def recipe_name(recipe, key, fallback=None):
    """The recipe's name with the item filled in: the game's names are templates like "Craft {0}" (some
    sources leave just "Craft"), so "Craft {0}" for Simple Timber reads "Craft Simple Timber"."""
    name = recipe.get('name') or ''
    item = next((o.get('name') for o in recipe.get('craftedItems') or [] if str(o.get('id')) == key[0] and o.get('name')), None) \
        or fallback
    if not item:
        return name.replace('{0}', '').replace('{1}', '').strip()
    if '{0}' in name or '{1}' in name:
        return name.replace('{0}', item).replace('{1}', item)
    return name if item.lower() in name.lower() or len(name.split()) > 1 else f'{name} {item}'.strip()


def craft_plan(key, units, detail, have, where, levels, name=None):
    """How to craft `units` of an item: its recipe and the ingredients still needed. None without a recipe."""
    recipe = pick_recipe(detail)
    if not recipe:
        return None
    makes  = next((o.get('quantity') for o in recipe.get('craftedItems', []) if str(o.get('id')) == key[0]), None) \
        or recipe.get('outputQuantity') or 1
    crafts = math.ceil(units / makes)
    ingredients = []
    for c in recipe['consumedItems']:
        iid = str(c.get('id'))
        qty = (c.get('quantity') or 1) * crafts
        got = have.get(iid, 0)
        ingredients.append({'id': iid, 'type': 'cargo' if c.get('itemType') == 1 else 'item', 'name': c.get('name') or iid,
                            'per': c.get('quantity') or 1, 'qty': qty, 'have': got, 'buy': max(0, qty - got), 'where': where.get(iid, []) if got else []})
    return {
        'recipe':      recipe_name(recipe, key, name),
        'building':    recipe.get('buildingName', ''),
        'crafts':      crafts,
        'makes':       units,
        'per_craft':   makes,
        'levels':      [{'skill': (r.get('skill') or {}).get('name') or f"Skill {r.get('skill_id')}", 'level': r.get('level'),
                         'have': int(levels.get(str(r.get('skill_id')), 0))} for r in recipe.get('levelRequirements') or []],
        'ingredients': ingredients,
    }


class Sources:
    """Offers near the player for each (id, type) key: claim market orders and Hex Coin stall trades."""

    def __init__(self, region_id, me, px, pz, stalls, claims, hubs):
        self.region_id, self.me, self.px, self.pz = region_id, me, px, pz
        self.hubs        = hubs   # {region_id: the market nearest the player}
        self.stalls      = [s for s in stalls if self.keep(s.get('regionId'), s.get('locationX'), s.get('locationZ'))[0]]
        self.claim_at    = {(c['name'], round(c['x']), round(c['z'])): c['id'] for c in claims}
        self.claim_named = {c['name']: c['id'] for c in claims}
        self.claim_inv   = {}
        self.owner_inv   = {}
        self.region      = ''
        self.by_key      = {}

    def keep(self, region_of, x, z, hub=False):
        """In the player's region (for prices), close enough for a shopping route, or a region's market (hub)."""
        in_region = not self.region_id or str(region_of) == self.region_id
        d = dist_h(self.px, self.pz, x, z)
        return in_region or hub or (d is not None and d <= ROUTE_RADIUS), in_region, d

    def add(self, key, in_region, d, region, region_id=None, **source):
        if in_region:
            self.region = self.region or region
        self.by_key.setdefault(key, []).append({**source, 'dist': d, 'region': region, 'in_region': in_region,
                                                'region_id': None if region_id is None else str(region_id)})

    def add_market(self, key, orders):
        # Every market in a region shares the region's listings, so buy at the region's market nearest the player
        for o in orders:
            hub = self.hubs.get(str(o.get('regionId')))
            if hub:
                o = {**o, 'claimName': hub['name'], 'claimLocationX': hub['x'], 'claimLocationZ': hub['z']}
            ok, in_region, d = self.keep(o.get('regionId'), o.get('claimLocationX'), o.get('claimLocationZ'), bool(hub))
            if not ok or (o.get('ownerUsername') or '').lower() == self.me:
                continue
            try:
                price, units = int(o['priceThreshold']), int(o['quantity'])
            except (KeyError, TypeError, ValueError):
                continue
            self.add(key, in_region, d, o.get('regionName') or '', o.get('regionId'), bundle=1, price=price, units=units,
                     claim=o.get('claimName', ''), source='market', seller=o.get('ownerUsername') or '', stand=False,
                     x=o.get('claimLocationX'), z=o.get('claimLocationZ'))

    def claim_id(self, st):
        # Claim names can repeat across regions, so match on position too (a stall's position is its claim's)
        x, z = st.get('locationX'), st.get('locationZ')
        at = (st['claimName'], round(float(x)), round(float(z))) if x is not None and z is not None else None
        return self.claim_at.get(at) or self.claim_named.get(st['claimName'])

    def add_stalls(self, keys):
        """Stall offers for these keys, keeping only stock the stall actually holds: building stalls sit in the
        claim's buildings, deployable stands in their owner's inventories."""
        offers = stall_offers(self.stalls, set(keys), self.me)
        cids   = {self.claim_id(o['stall']) for o in offers} - {None} - set(self.claim_inv)
        owners = {str(o['stall'].get('ownerEntityId')) for o in offers if o['stall'].get('ownerEntityId')} - set(self.owner_inv)
        with ThreadPoolExecutor(max_workers=10) as pool:
            self.claim_inv.update(zip(cids, pool.map(lambda c: fetch(f'/api/claims/{c}/inventories'), cids)))
            self.owner_inv.update(zip(owners, pool.map(lambda e: fetch(f'/api/players/{e}/inventories'), owners)))
        for o in offers:
            st        = o['stall']
            claim_inv = self.claim_inv.get(self.claim_id(st))
            held = stall_stock(o, claim_inv, self.owner_inv.get(str(st.get('ownerEntityId'))))
            caps = [u for u in (held, None if o['trades'] is None else o['trades'] * o['bundle']) if u is not None]
            if not caps or min(caps) <= 0:
                continue
            _, in_region, d = self.keep(st.get('regionId'), st.get('locationX'), st.get('locationZ'))
            self.add(o['key'], in_region, d, st.get('regionName') or '', st.get('regionId'), bundle=o['bundle'], price=o['price'],
                     units=min(caps), claim=st['claimName'], source='stall',
                     seller=stall_label(st, claim_inv), stand=bool(st.get('nickname')),   # only Trader Stands have one
                     x=st.get('locationX'), z=st.get('locationZ'))

    def add_travelers(self, keys, trades):
        """Travelers' Hex Coin trades for these keys. Travelers are everywhere, so these have no place or
        distance: any copy of the traveler sells them. trades = _travelers.coin_trades()."""
        for key in keys:
            for t in trades.get(key, []):
                self.add(key, True, None, '', bundle=t['bundle'], price=t['price'], units=t['units'],
                         claim=f"any {t['traveler']}", source='traveler', seller=t['traveler'], stand=False, x=None, z=None)

    def in_region(self, key, units):
        return cheapest(units, [s for s in self.by_key.get(key, []) if s['in_region']])


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self._send(200, {})

    def do_GET(self):
        params    = parse_qs(urlparse(self.path).query)
        region_id = params.get('regionId', [''])[0].strip()
        username  = params.get('username', [''])[0].strip()
        player_id = params.get('player_id', [''])[0].strip()
        try:
            px = float(params.get('x', [''])[0])
            pz = float(params.get('z', [''])[0])
        except ValueError:
            px = pz = None

        # items: comma-separated "id:type:qty" (qty = units still needed)
        need = {}
        for part in params.get('items', [''])[0].split(','):
            bits = part.split(':')
            if len(bits) == 3 and bits[0] and bits[2].isdigit() and int(bits[2]) > 0:
                need[(bits[0], 'cargo' if bits[1] == 'cargo' else 'item')] = int(bits[2])
        if not need:
            self._send(400, {'error': 'items parameter is required'})
            return

        try:
            warnings = []

            def market(pool, keys):
                return {k: pool.submit(market_item, k[1], k[0]) for k in keys}

            def add_markets(futures):
                for k, f in futures.items():
                    try:
                        src.add_market(k, f.result().get('sellOrders', []))
                    except Exception:
                        warnings.append(f'Could not load market orders for item {k[0]}')

            with ThreadPoolExecutor(max_workers=12) as pool:
                markets  = market(pool, need)
                stalls_f = pool.submit(get_all_stalls)
                claims_f = pool.submit(get_claims, px, pz, None) if px is not None else None
                have_f   = pool.submit(player_items, player_id, region_id) if player_id else None
                levels_f = pool.submit(get_skill_levels, username, player_id) if player_id and username else None
                hubs_f   = pool.submit(nearest_markets, px, pz)
                know_f   = pool.submit(_travelers.player_knowledge, player_id, region_id) if player_id else None

                try:
                    stalls, failed = stalls_f.result()
                    if failed:
                        warnings.append(f'Quest prices may miss some stalls — {failed} page(s) failed to load')
                except Exception:
                    stalls = []
                    warnings.append('Could not load stalls for quest prices')
                src = Sources(region_id, username.lower(), px, pz, stalls, claims_f.result()[1] if claims_f else [],
                              hubs_f.result())
                add_markets(markets)
                try:
                    have, where = have_f.result() if have_f else ({}, {})
                except Exception:
                    have, where = {}, {}
                    warnings.append('Could not load your inventory for crafting ingredients')
                try:
                    levels = levels_f.result() if levels_f else {}
                except Exception:
                    levels = {}
                try:
                    knowledge = know_f.result() if know_f else None
                    trades    = _travelers.coin_trades(knowledge, levels, region_id or None)
                except Exception:
                    trades = {}
                    warnings.append('Could not load traveler trades for quest prices')

            src.add_stalls(need)
            src.add_travelers(need, trades)
            items = {k[0]: src.in_region(k, n) for k, n in need.items()}

            # Crafting what the region can't supply: recipes, then where to buy the missing ingredients. An
            # ingredient that isn't for sale either gets its own recipe, down to CRAFT_DEPTH levels.
            # pending = [(key, the dict that gets the 'craft', the items above it in the recipe tree)]
            pending = [(k, items[k[0]], {k}) for k in need if items[k[0]]['short']]
            details = {}
            priced  = set(need)
            for _ in range(CRAFT_DEPTH):
                if not pending:
                    break
                todo = list({k for k, _, _ in pending} - set(details))
                with ThreadPoolExecutor(max_workers=10) as pool:
                    details.update(zip(todo, pool.map(recipe_detail, todo)))
                plans = []
                for k, holder, above in pending:
                    p = craft_plan(k, holder['short'], details.get(k), have, where, levels, holder.get('name'))
                    if p:
                        holder['craft'] = p
                        plans.append((p, above))
                # every ingredient, even ones the player has enough of: quests that share them may run short
                extra = {(i['id'], i['type']) for p, _ in plans for i in p['ingredients']} - priced
                if extra:
                    with ThreadPoolExecutor(max_workers=10) as pool:
                        add_markets(market(pool, extra))
                    src.add_stalls(extra)
                    src.add_travelers(extra, trades)
                    priced |= extra
                pending = []
                for p, above in plans:
                    for ing in p['ingredients']:
                        ik = (ing['id'], ing['type'])
                        ing.update(src.in_region(ik, ing['buy']) if ing['buy'] else {'cost': 0, 'short': 0, 'picks': []})
                        if ing['short'] and ik not in above:   # no recipe loops
                            pending.append((ik, ing, above | {ik}))

            route_fields = ('claim', 'region', 'region_id', 'x', 'z', 'price', 'bundle', 'units', 'source', 'seller', 'stand')
            self._send(200, {
                'items':    items,
                'offers':   {k[0]: [{f: s[f] for f in route_fields} for s in src.by_key.get(k, [])
                                    if s['source'] == 'market' and s['x'] is not None
                                    or s['dist'] is not None and s['dist'] <= ROUTE_RADIUS] for k in priced},
                'travelers': {k[0]: [{'traveler': t['traveler'], 'price': t['price'], 'bundle': t['bundle']}
                                     for t in trades.get(k, [])] for k in priced if trades.get(k)},
                'region':   src.region,
                'warnings': warnings,
            })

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
