"""
Shared utilities for Traveler Tasks Assistant API functions.
"""

import collections
import json
import math
import os
import threading
import time
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import _relay

API_BASE = 'https://bitjita.com'
HEADERS = {
    'User-Agent':        'BitJita (Billard)',
    'x-app-identifier': 'BitcraftTasks',
    'Accept':            'application/json',
}


# ── BitJita rate limit ────────────────────────────────────────────────────────
# BitJita allows 250 requests a minute. Every call takes a slot first. With UPSTASH_REDIS_REST_URL and
# UPSTASH_REDIS_REST_TOKEN set (or KV_REST_API_URL / KV_REST_API_TOKEN, the names Vercel's Upstash
# integration uses), the count is shared by every function instance (a fixed one-minute window
# in Redis); without them each instance keeps its own count, which can't see the others.
RATE_LIMIT    = 240   # a little under BitJita's 250, for calls made outside this app's count
RATE_WINDOW_S = 60
RATE_WAIT_S   = 20    # longest a call waits for a slot before giving up
REDIS_URL     = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('KV_REST_API_URL') or '').rstrip('/')
REDIS_TOKEN   = os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('KV_REST_API_TOKEN') or ''


class RateLimited(Exception):
    pass


_local_calls, _local_lock = collections.deque(), threading.Lock()


def _slot_local():
    """Seconds to wait for a slot in this instance's own sliding window, or 0 having taken one."""
    now = time.time()
    with _local_lock:
        while _local_calls and now - _local_calls[0] >= RATE_WINDOW_S:
            _local_calls.popleft()
        if len(_local_calls) < RATE_LIMIT:
            _local_calls.append(now)
            return 0
        return RATE_WINDOW_S - (now - _local_calls[0]) + 0.05


def _slot_shared():
    """Same, counted in Redis for every instance: one INCR per call in a per-minute key."""
    now    = time.time()
    window = int(now // RATE_WINDOW_S)
    req    = urllib.request.Request(
        f'{REDIS_URL}/pipeline', method='POST',
        data=json.dumps([['INCR', f'bitjita:{window}'], ['EXPIRE', f'bitjita:{window}', str(RATE_WINDOW_S * 2)]]).encode(),
        headers={'Authorization': f'Bearer {REDIS_TOKEN}', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=5) as r:
        count = json.loads(r.read())[0]['result']
    return 0 if count <= RATE_LIMIT else (window + 1) * RATE_WINDOW_S - now + 0.05


def take_slot():
    """Wait for a free BitJita call slot; raises RateLimited if none frees up within RATE_WAIT_S."""
    deadline = time.time() + RATE_WAIT_S
    while True:
        try:
            wait = _slot_shared() if REDIS_URL and REDIS_TOKEN else _slot_local()
        except Exception:
            wait = _slot_local()   # Redis unreachable: fall back to this instance's own count
        if not wait:
            return
        if time.time() + wait > deadline:
            raise RateLimited(f'BitJita rate limit reached; try again in {math.ceil(wait)}s')
        time.sleep(wait)


def api_get(path, params=None):
    take_slot()
    url = f'{API_BASE}{path}'
    if params:
        url += '?' + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


# How long each warm function instance keeps BitJita lists that rarely change, so a page load doesn't
# spend the shared rate limit fetching them again
CATALOG_TTL = 6 * 3600   # items, cargo, quests, the task catalog, regions, recipes: change with game patches
CLAIMS_TTL  = 3600       # every claim's name and position
STALLS_TTL  = 120        # stall listings (the stock actually held is checked separately)


def cached_get(path, params=None, ttl=CATALOG_TTL):
    """api_get, kept for ttl seconds per warm instance."""
    return _relay._cached(('get', path, json.dumps(params, sort_keys=True)), lambda: api_get(path, params), ttl)


def send_json(handler, status, body, cache_s=0):
    """Write a JSON response from a BaseHTTPRequestHandler, with cors_headers."""
    payload = json.dumps(body).encode()
    handler.send_response(status)
    for k, v in cors_headers(status, body, cache_s).items():
        handler.send_header(k, v)
    handler.send_header('Content-Length', str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def cors_headers(status=200, body=None, cache_s=0):
    """
    cache_s > 0 lets Vercel's CDN keep a successful response that long (s-maxage), so repeat requests for
    the same URL skip the function. Errors and responses with warnings (a BitJita call failed) never are.
    Browsers always revalidate; the app adds a unique param when it needs fresh data.
    """
    cacheable = cache_s > 0 and status == 200 and not (isinstance(body, dict) and body.get('warnings'))
    return {
        'Access-Control-Allow-Origin':  '*',
        'Access-Control-Allow-Methods': 'GET, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type',
        'Content-Type':                 'application/json',
        'Cache-Control': f'public, s-maxage={cache_s}, stale-while-revalidate={cache_s}' if cacheable
                         else 'no-store',
    }


def get_player(username):
    """
    Two-step lookup: search by username → full profile for position.
    Returns {id, username, locationX, locationZ, regionId, regionName,
             nearestClaimName, nearestClaimId, nearestClaimDist, allClaims} or None.
    """
    data    = api_get('/api/players', {'q': username, 'limit': 5})
    players = data.get('players', [])
    match   = next((p for p in players if p.get('username', '').lower() == username.lower()), None)
    if not match and players:
        match = players[0]
    if not match:
        return None

    player_id = str(match['entityId'])
    profile   = api_get(f'/api/players/{player_id}')
    p         = profile.get('player', {})

    x         = p.get('locationX')
    z         = p.get('locationZ')
    region_id = p.get('regionId')

    with ThreadPoolExecutor(max_workers=3) as pool:
        claims_f  = pool.submit(get_claims, x, z, region_id) if x is not None else None
        towns_f   = pool.submit(get_market_towns, x, z, region_id) if x is not None else None
        regions_f = pool.submit(cached_get, '/api/regions') if region_id else None
        nearest, all_claims = claims_f.result() if claims_f else (None, [])
        # The ruined cities aren't in the claims list, so add them and re-pick the nearest
        listed = {c['id'] for c in all_claims}
        towns  = [t for t in (towns_f.result() if towns_f else []) if t['id'] not in listed]
        if towns:
            all_claims = sorted(all_claims + towns, key=lambda c: c['dist'])
            n = all_claims[0]
            nearest = {'entityId': n['id'], 'name': n['name'], 'distance': n['dist']}
        try:
            regions = regions_f.result() if regions_f else []
        except Exception:
            regions = []
    region_name = next((r.get('regionName') for r in regions if str(r.get('regionId')) == str(region_id)), None)

    return {
        'regionName':       region_name,
        'id':               player_id,
        'username':         p.get('username', username),
        'locationX':        x,
        'locationZ':        z,
        'regionId':         region_id,
        'nearestClaimName': nearest['name']     if nearest else None,
        'nearestClaimId':   nearest['entityId'] if nearest else None,
        'nearestClaimDist': nearest['distance'] if nearest else None,
        'allClaims':        all_claims,
    }


def get_claims(x, z, region_id):
    """
    Fetch all claims in the region, sorted by distance from (x, z).
    Returns (nearest_dict, all_claims_list).
    nearest_dict: {entityId, name, distance} or None.
    all_claims_list: [{id, name, dist}] in display units (raw / 3), sorted nearest-first.
    """
    try:
        PAGE_SIZE  = 100
        api_params = {'regionId': region_id, 'limit': PAGE_SIZE, 'page': 1} if region_id else {'limit': PAGE_SIZE, 'page': 1}
        first      = cached_get('/api/claims', api_params, CLAIMS_TTL)
        if isinstance(first, list):
            claims = list(first)
        else:
            claims      = list(first.get('claims') or first.get('data') or [])
            total_count = int(first.get('count', len(claims)))
            total_pages = math.ceil(total_count / PAGE_SIZE)
            if total_pages > 1:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    futs = {
                        pool.submit(cached_get, '/api/claims', {**api_params, 'page': p}, CLAIMS_TTL): p
                        for p in range(2, total_pages + 1)
                    }
                    for f in as_completed(futs):
                        try:
                            r = f.result()
                            claims.extend(r.get('claims') or r.get('data') or [])
                        except Exception:
                            pass

        with_dist = []
        for c in claims:
            cx  = c.get('locationX')
            cz  = c.get('locationZ')
            eid = c.get('entityId')
            nm  = c.get('name', '')
            if cx is None or cz is None or not eid or not nm:
                continue
            d = distance(x, z, cx, cz)
            with_dist.append({'_d': d, 'id': str(eid), 'name': nm, 'dist': round(d / 3), 'x': float(cx), 'z': float(cz)})

        with_dist.sort(key=lambda c: c['_d'])
        all_claims = [{'id': c['id'], 'name': c['name'], 'dist': c['dist'], 'x': c['x'], 'z': c['z']} for c in with_dist]

        if not all_claims:
            return None, []

        n = all_claims[0]
        nearest = {'entityId': n['id'], 'name': n['name'], 'distance': n['dist']}
        return nearest, all_claims
    except Exception:
        return None, []


def get_market_towns(x, z, region_id):
    """
    Claims with a market that /api/claims leaves out: the ruined cities (Emberfall, Amberfield, ...).
    Every ruined city has a market. On the relay they're the neutral claims without a position in their
    name (caves and dungeons are named like "Ferralith Cave (N: 2901, E: 6416)").
    Returns [{id, name, dist, x, z}] like get_claims, unsorted.
    """
    try:
        found, _ = _relay.markets([int(region_id)] if region_id else None)
    except Exception:
        return []
    towns = []
    for _orders, claims in found.values():
        for c in claims.values():
            if not c['neutral'] or '(N:' in c['name'] or c['x'] is None:
                continue
            towns.append({'id': c['id'], 'name': c['name'], 'dist': round(distance(x, z, c['x'], c['z']) / 3),
                          'x': c['x'], 'z': c['z']})
    return towns


def market_item(kind, item_id, claim_id=None):
    """
    An item's sell orders in BitJita's /api/market/{item|cargo}/{id} shape ({sellOrders, stats}), read off
    the relay (every region's orders in one read each, cached a minute) instead of a BitJita call per item.
    claim_id narrows it to one claim. Falls back to BitJita if any region can't be read.
    """
    kind = 'cargo' if kind == 'cargo' else 'item'
    found, failed = _relay.markets()
    if failed:
        params = {'claimEntityId': claim_id} if claim_id else None
        return api_get(f'/api/market/{kind}/{item_id}', params)
    orders = [o for orders, _claims in found.values() for o in orders.get((str(item_id), kind), [])]
    if claim_id:
        orders = [o for o in orders if o['claimEntityId'] == str(claim_id)]
    orders.sort(key=lambda o: o['priceThreshold'] or 0)
    return {'sellOrders': orders, 'stats': {'totalAvailableSell': sum(o['quantity'] or 0 for o in orders)}}


def nearest_markets(x, z, regions=None):
    """
    The market nearest to (x, z) in each region: {region_id_str: {id, name, x, z, dist}}, dist in raw units.
    Every market in a region shares the region's listings, so the nearest one sells all of them.
    A claim counts as a market when it holds a sell order, or is a ruined city (they all have one).
    """
    try:
        found, _ = _relay.markets([int(r) for r in regions] if regions else None)
    except Exception:
        return {}
    out = {}
    for region, (orders, claims) in found.items():
        selling = {o['claimEntityId'] for group in orders.values() for o in group}
        best = None
        for c in claims.values():
            if c['x'] is None or not (c['id'] in selling or (c['neutral'] and '(N:' not in c['name'])):
                continue
            d = distance(x, z, c['x'], c['z']) if x is not None and z is not None else 0
            if best is None or d < best[0]:
                best = (d, c)
        if best:
            d, c = best
            out[str(region)] = {'id': c['id'], 'name': c['name'], 'x': c['x'], 'z': c['z'],
                                'dist': d if x is not None and z is not None else None}
    return out


def get_skill_levels(username, player_id):
    """{skill_id_str: level} from the skills leaderboard (the player profile only has XP)."""
    data = api_get('/api/leaderboard/skills', {'search': username})
    me   = next((p for p in data.get('players', []) if str(p.get('entityId')) == str(player_id)), None)
    return (me or {}).get('skills', {})


def get_player_housing_items(player_id):
    """
    Fetch all housing storage for a player: from BitJita, else (it sometimes comes back empty or fails) off the
    live relay. Returns list of {label, container, claim, items: {item_id_str: qty}}.
    """
    try:
        return bitjita_housing_items(player_id) or relay_housing_items(player_id)
    except Exception:
        return []


def relay_housing_items(player_id):
    """
    get_player_housing_items read off the live relay: the player's house (player_housing_state, looked for in every
    region), its rooms (dimension_description_state) and every container inside them. Chests are named by their
    nickname; building names aren't on the relay.
    """
    pid = int(player_id)
    found, _ = _relay_each(lambda r: _relay.snapshot(r, [
        f'SELECT * FROM player_housing_state WHERE entity_id = {pid}',
        'SELECT dimension_description_state.* FROM dimension_description_state JOIN player_housing_state '
        'ON dimension_description_state.dimension_network_entity_id = player_housing_state.network_entity_id '
        f'WHERE player_housing_state.entity_id = {pid}',
    ]))
    storages = []
    for region, t in found.items():
        houses = t.get('player_housing_state') or []
        dims   = {d['dimension_id'] for d in t.get('dimension_description_state') or [] if d.get('dimension_id')}
        if not houses or not dims:
            continue
        queries = [f'SELECT claim_state.* FROM claim_state JOIN building_state ON claim_state.entity_id = building_state.claim_entity_id '
                   f'WHERE building_state.entity_id = {int(h["entrance_building_entity_id"])}' for h in houses]
        for d in dims:
            queries += [f'SELECT {tbl}.* FROM {tbl} JOIN location_state ON {tbl}.{col} = location_state.entity_id '
                        f'WHERE location_state.dimension = {int(d)}'
                        for tbl, col in (('inventory_state', 'owner_entity_id'), ('building_nickname_state', 'entity_id'))]
        inside = _relay.snapshot(region, queries)
        claim  = next((c.get('name') for c in inside.get('claim_state') or [] if c.get('name')), '')
        nick   = {str(n['entity_id']): n.get('nickname') for n in inside.get('building_nickname_state') or []}
        by_box = {}
        for inv in inside.get('inventory_state') or []:
            name  = nick.get(str(inv.get('owner_entity_id')))
            items = by_box.setdefault(f'House storage ({name})' if name else 'House storage', {})
            for pocket in inv.get('pockets') or []:
                c = pocket[1] if isinstance(pocket, list) and len(pocket) > 1 else None
                if isinstance(c, list) and c and c[0] == 0 and isinstance(c[1], list):   # [0, [item_id, qty, ...]] = some
                    iid, qty = str(c[1][0]), c[1][1]
                    if qty > 0:
                        items[iid] = items.get(iid, 0) + qty
        storages += [{'label': f'{box} @ {claim}' if claim else box, 'container': box, 'claim': claim, 'items': items}
                     for box, items in by_box.items() if items]
    return storages


def _relay_each(fetch):
    """fetch(region) for every region in parallel: ({region: result}, [regions that failed])."""
    out, failed = {}, []
    with ThreadPoolExecutor(max_workers=len(_relay.REGIONS)) as pool:
        futures = {r: pool.submit(fetch, r) for r in _relay.REGIONS}
        for r, f in futures.items():
            try:
                out[r] = f.result()
            except Exception:
                failed.append(r)
    return out, failed


def bitjita_housing_items(player_id):
    """get_player_housing_items from BitJita's /housing endpoints; [] if they fail or list nothing."""
    try:
        houses = api_get(f'/api/players/{player_id}/housing')
    except Exception:
        return []
    if not isinstance(houses, list) or not houses:
        return []

    def _fetch_house(house):
        house_id = house.get('buildingEntityId')
        if not house_id:
            return []
        try:
            detail = api_get(f'/api/players/{player_id}/housing/{house_id}')
        except Exception:
            return []
        claim_name = detail.get('claimName', '')
        results = []
        for inv in detail.get('inventories', []):
            b_name   = inv.get('buildingName') or 'Storage'
            nickname = inv.get('buildingNickname') or ''
            name_part = f"{b_name} ({nickname})" if nickname else b_name
            label     = f"{name_part} @ {claim_name}" if claim_name else name_part
            items = {}
            for slot in inv.get('inventory', []):
                c = slot.get('contents')
                if not c:
                    continue
                iid = str(c.get('item_id', ''))
                qty = c.get('quantity', 0)
                if iid and qty > 0:
                    items[iid] = items.get(iid, 0) + qty
            if items:
                results.append({'label': label, 'container': name_part, 'claim': claim_name, 'items': items})
        return results

    all_storages = []
    with ThreadPoolExecutor(max_workers=len(houses)) as pool:
        for storages in pool.map(_fetch_house, houses):
            all_storages.extend(storages)
    return all_storages


def build_inv_map(inv_data, container_entity_id=None):
    """
    Build {item_id_str: total_qty} from a player inventories response.
    If container_entity_id is given, only counts items in that specific
    container (matched by entityId) — used to check a specific stall building.
    Falls back to counting all bags if no matching container is found.
    """
    bags = inv_data.get('inventories', [])
    if container_entity_id:
        cid = str(container_entity_id)
        matched = [b for b in bags if str(b.get('entityId', '')) == cid]
        if matched:
            bags = matched
    totals = {}
    for bag in bags:
        for pocket in bag.get('pockets', []):
            c = pocket.get('contents')
            if not c:
                continue
            k = str(c['itemId'])
            totals[k] = totals.get(k, 0) + c.get('quantity', 0)
    return totals


def inventory_place(bag, region_names=None, home_region=None):
    """
    (container, place, elsewhere) for a player's container: ("Town Bank", "Jaruudsalem", False),
    ("Recovery Chest (R12) at N 7055, E 4035", None, False), ... place is the claim it's in, if any.
    Containers outside home_region are marked elsewhere and get the region name appended.
    """
    container = bag.get('inventoryName') or bag.get('buildingName') or 'Unnamed storage'
    place     = bag.get('claimName') or None
    rx, rz    = bag.get('recoveryLocationX'), bag.get('recoveryLocationZ')
    if not place and rx is not None and rz is not None:
        container = f"{container} at N {round(rz / 3)}, E {round(rx / 3)}"
    region    = bag.get('regionId')
    elsewhere = bool(region_names) and region is not None and str(region) != str(home_region)
    if elsewhere:
        suffix = f", {region_names.get(str(region)) or f'region {region}'}"
        if place:
            place += suffix
        else:
            container += suffix
    return container, place, elsewhere


def stored(qty, container, place, elsewhere=False):
    """One entry of an inventory detail map: "Town Bank @ Jaruudsalem" as label, plus its parts."""
    return {'qty': qty, 'label': f"{container} @ {place}" if place else container,
            'container': container, 'place': place, 'elsewhere': elsewhere}


def build_inv_detail_map(inv_data, region_names=None, home_region=None):
    """
    Build {item_id_str: [{qty, label, container, place, elsewhere}]} from a player inventories response,
    one entry per container, largest first. See inventory_place for the names.
    """
    totals = {}
    for bag in inv_data.get('inventories', []):
        where = inventory_place(bag, region_names, home_region)
        for pocket in bag.get('pockets', []):
            c = pocket.get('contents')
            if not c:
                continue
            per_place = totals.setdefault(str(c['itemId']), {})
            per_place[where] = per_place.get(where, 0) + c.get('quantity', 0)
    return {k: [stored(q, *where) for where, q in sorted(v.items(), key=lambda x: -x[1])]
            for k, v in totals.items()}


def merge_housing(inv_map, inv_detail, storages):
    """Add house storage (from get_player_housing_items) to an inventory map and its detail map."""
    for storage in storages:
        for iid, qty in storage['items'].items():
            inv_map[iid] = inv_map.get(iid, 0) + qty
            inv_detail.setdefault(iid, []).append(stored(qty, storage['container'], storage['claim'] or None))


def build_name_maps(items_data, cargo_data):
    """
    Build {id_str: name_str} maps from /api/items and /api/cargo responses.
    Handles both array [{id, name}] and dict {id: {name}} formats.
    Also handles the tasks-embedded catalog format {id: {name, ...}}.
    """
    def _parse(data):
        m = {}
        if not data:
            return m
        if isinstance(data, list):
            for it in data:
                if it and it.get('id') is not None:
                    m[str(it['id'])] = it.get('name', '')
        elif isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, dict) and v.get('name'):
                    m[str(k)] = v['name']
                elif isinstance(v, str):
                    m[str(k)] = v
        return m

    return _parse(items_data), _parse(cargo_data)


def get_craft_info(item_id, item_type, needed_qty, inv_map, items_map, cargo_map, levels=None):
    """
    Fetch crafting recipe and check inventory against ingredients.
    Returns {status: 'yes'|'partial'|'no'|'none', details: [...], building: str,
             levels: [{skill, level, have}]}: have is None when the player's levels are unknown.
    """
    endpoint = f'/api/cargo/{item_id}' if item_type == 'cargo' else f'/api/items/{item_id}'
    try:
        d = cached_get(endpoint)
    except Exception:
        return {'status': 'none', 'details': [], 'building': ''}

    recipes = d.get('craftingRecipes', [])
    makes   = [r for r in recipes if any(str(o.get('item_id')) == item_id for o in r.get('craftedItemStacks', []))]
    recipe  = pick_recipe({'craftingRecipes': makes or recipes})
    if not recipe:
        return {'status': 'none', 'details': [], 'building': ''}
    inputs = recipe.get('consumedItemStacks', [])
    if not inputs:
        return {'status': 'none', 'details': [], 'building': ''}

    out_qty = next(
        (o.get('quantity', 1) for o in recipe.get('craftedItemStacks', []) if str(o.get('item_id')) == item_id),
        recipe.get('outputQuantity', 1)
    ) or 1
    runs = math.ceil(needed_qty / out_qty)

    all_ok = True
    any_ok = False
    details = []
    for inp in inputs:
        ing_id  = str(inp.get('item_id', ''))
        ing_qty = (inp.get('quantity') or 1) * runs
        have    = inv_map.get(ing_id, 0)
        name    = items_map.get(ing_id) or cargo_map.get(ing_id) or inp.get('itemName') or inp.get('cargoName') or inp.get('name') or ing_id
        if have >= ing_qty:
            any_ok = True
        else:
            all_ok = False
        details.append({'id': ing_id, 'type': inp.get('item_type') or 'item', 'name': name, 'need': ing_qty, 'have': have})

    status = 'yes' if all_ok else ('partial' if any_ok else 'no')
    reqs = [{'skill': (r.get('skill') or {}).get('name') or f"Skill {r.get('skill_id')}", 'level': r.get('level') or 0,
             'have': int(levels.get(str(r.get('skill_id')), 0)) if levels else None}
            for r in recipe.get('levelRequirements') or []]
    return {'status': status, 'details': details, 'building': recipe.get('buildingName', ''), 'levels': reqs}


def pick_recipe(detail):
    """The recipe to craft an item with, or None. "Unpack ... Package" recipes need a package made from the
    item itself, and "Revert to Expanded Automata's Heart" needs the next heart up, so any other recipe comes first."""
    recipes = [r for r in (detail or {}).get('craftingRecipes') or [] if r.get('consumedItems')]
    return next((r for r in recipes if not (r.get('name') or '').startswith(('Unpack', 'Revert'))), recipes[0]) if recipes else None


def distance(x1, z1, x2, z2):
    return math.sqrt((x2 - x1) ** 2 + (z2 - z1) ** 2)
