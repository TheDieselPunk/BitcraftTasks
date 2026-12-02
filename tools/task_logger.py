"""
Task logger: records every traveler task board change in the game, to learn which task really replaces
a handed-in one (the app's stock estimate assumes an even random pick; this is the data to check it).

Local tool, not deployed. Run from the repo root and leave it running:

    python tools/task_logger.py                  # every region, forever
    python tools/task_logger.py --regions 8 --minutes 5

Keeps one live relay connection per region, subscribed to every player's task slots and task credits.
Each change to a player's board for one traveler is a line in tools/task_log/YYYY-MM-DD.jsonl (UTC):

    {"ts": "...", "region": 8, "player": "...", "traveler": 2,
     "changes": [[slot, old task, new task]], "board": [tasks after], "credits": [before, after]}

A hand-in shows as one slot getting a new task (the game reuses the slot) and credits going down; a
reroll or the weekly reset look different, so lines are kept raw and sorted out when analysed.
"connected" / "dropped" lines mark where a region wasn't watched, so gaps aren't read as no hand-ins.
"""

import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'api'))

import _relay  # noqa: E402

RELAYS   = [('relay.bitcraftsync.app', 3000), ('relay.bitjita.com', None)]   # bitcraftsync first, as the live page
QUERIES  = ['SELECT * FROM traveler_task_state', 'SELECT * FROM traveler_task_credit_state']
IDLE_S   = 300   # no message for this long: the connection is dead, reconnect
OUT_DIR  = os.path.join(HERE, 'task_log')
_write_lock = threading.Lock()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def write(out_dir, line):
    with _write_lock:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, datetime.now(timezone.utc).strftime('%Y-%m-%d') + '.jsonl')
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(line, separators=(',', ':')) + '\n')


class Boards:
    """One region's task boards: {(player, traveler): {slot: task}} and credits {(player, traveler): credits}."""

    def __init__(self):
        self.boards, self.credits = {}, {}

    def load(self, tables):
        self.boards, self.credits = {}, {}
        self.apply(tables)

    def apply(self, tables):
        """Apply a relay update ({table: [(deletes, inserts)]} as rows) and return the boards it changed."""
        before = {}

        def touch(key):
            if key not in before:
                before[key] = (dict(self.boards.get(key, {})), self.credits.get(key))

        for name, updates in tables.items():
            for deletes, inserts in updates:
                for op, rows in (('del', deletes), ('ins', inserts)):
                    for r in rows:
                        key = (str(r['player_entity_id']), int(r['traveler_id']))
                        touch(key)
                        if name == 'traveler_task_state':
                            board, slot = self.boards.setdefault(key, {}), str(r['entity_id'])
                            if op == 'del':
                                board.pop(slot, None)
                            elif not r.get('completed'):   # a finished task no longer sits on the board
                                board[slot] = int(r['task_id'])
                        elif op == 'del':
                            self.credits.pop(key, None)
                        else:
                            self.credits[key] = r['credits']

        out = []
        for key, (old, cb) in before.items():
            new, ca = self.boards.get(key, {}), self.credits.get(key)
            if old == new and cb == ca:
                continue   # deleted and put back as it was
            out.append({'player': key[0], 'traveler': key[1],
                        'changes': [[s, old.get(s), new.get(s)] for s in sorted(set(old) | set(new)) if old.get(s) != new.get(s)],
                        'board': sorted(new.values()), 'credits': [cb, ca]})
        return out


def read_tables(msg):
    """{table: [(deletes, inserts)]} from an InitialSubscription or a (light) transaction update, else None."""
    db = (msg.get('InitialSubscription', {}).get('database_update')
          or msg.get('TransactionUpdateLight', {}).get('update')
          or msg.get('TransactionUpdate', {}).get('status', {}).get('Committed'))
    if not db:
        return None
    out = {}
    for t in db.get('tables') or []:
        name = t['table_name']
        out.setdefault(name, []).extend(
            ([_relay._row(name, r) for r in u.get('deletes') or []], [_relay._row(name, r) for r in u.get('inserts') or []])
            for u in t.get('updates') or [])
    return out


def watch(region, host, port_base, out_dir, stats):
    """Follow one region on one relay until the connection drops. Returns True if it got data."""
    ws = _relay._Socket(_relay._url(host, port_base, region), 'v1.json.spacetimedb', IDLE_S)
    boards, got = Boards(), False
    try:
        ws.send_text(json.dumps({'Subscribe': {'query_strings': QUERIES, 'request_id': 1}}))
        while True:
            msg = json.loads(ws.recv_text())
            if 'SubscriptionError' in msg:
                raise _relay.RelayError(msg['SubscriptionError'].get('error') or 'subscription refused')
            tables = read_tables(msg)
            if tables is None:
                continue
            if 'InitialSubscription' in msg:
                boards.load(tables)
                got = True
                write(out_dir, {'ts': now_iso(), 'region': region, 'event': 'connected', 'relay': host,
                                'players': len({p for p, _ in boards.boards})})
                continue
            for ev in boards.apply(tables):
                write(out_dir, {'ts': now_iso(), 'region': region, **ev})
                stats[region] = stats.get(region, 0) + 1
    except Exception as e:   # a drop is expected now and then; the caller reconnects
        print(f'region {region}: {host}: {e}', flush=True)
    finally:
        ws.close()
    if got:
        write(out_dir, {'ts': now_iso(), 'region': region, 'event': 'dropped'})
    return got


def follow(region, out_dir, stats, stop):
    wait = 5
    while not stop.is_set():
        for host, port_base in RELAYS:
            try:
                if watch(region, host, port_base, out_dir, stats):
                    wait = 5
                    break
            except Exception as e:   # refused or unreachable: try the next relay
                print(f'region {region}: {host}: {e}', flush=True)
        stop.wait(wait)
        wait = min(wait * 2, 120)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--regions', default=','.join(map(str, _relay.REGIONS)), help='regions to watch (default all)')
    ap.add_argument('--minutes', type=float, default=0, help='stop after this many minutes (default: run forever)')
    ap.add_argument('--out', default=OUT_DIR, help='where the daily .jsonl files go (default tools/task_log)')
    args = ap.parse_args()

    regions, stats, stop = [int(r) for r in args.regions.split(',') if r.strip()], {}, threading.Event()
    for r in regions:
        threading.Thread(target=follow, args=(r, args.out, stats, stop), daemon=True).start()
    print(f'Logging task boards in regions {", ".join(map(str, regions))} to {args.out}  (Ctrl+C to stop)', flush=True)
    end = time.time() + args.minutes * 60 if args.minutes else None
    try:
        while not end or time.time() < end:
            time.sleep(max(0, min(600, end - time.time())) if end else 600)
            print(f'{datetime.now():%H:%M} board changes so far: '
                  + ', '.join(f'{r}: {stats.get(r, 0)}' for r in regions), flush=True)
    except KeyboardInterrupt:
        pass
    stop.set()


if __name__ == '__main__':
    main()
