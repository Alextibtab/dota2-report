#!/usr/bin/env python3
"""Regenerate bot_network.xlsx + players.csv + matches.csv from site data.
Run with the project venv:  .venv/bin/python make_spreadsheets.py

Columns reflect current bot-detection semantics:
  bot_games / bot_hours       - verified lobby participations + archived bot-signature games
  archived_bot_games          - archived (Dotabuff) matches matching the bot build signature
"""
import json
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter
from detection import has_build_evidence, is_bot_build

net = json.load(open('site/src/data/network.json'))
camps = json.load(open('site/src/data/campaigns.json'))['campaigns']
pl = json.load(open('site/src/data/players.json'))
pl_by_id = {d['account_id']: d for d in pl}
reg = {e['account_id']: e for e in net['players']}

camp_of = {}
for c in camps:
    for a in c['accounts']:
        camp_of.setdefault(a['account_id'], []).append(c['id'])


def archived_stats(aid):
    """(total, bot-signature, wins) over the account's archive."""
    e = reg.get(aid) or {}
    total = e.get('own_matches') or 0
    wins = e.get('own_wins') or 0
    pdir = f'data/players/{aid}/parsed/matches.json'
    bot_n = 0
    try:
        for m in json.load(open(pdir)):
            if has_build_evidence(m.get('items') or [], m.get('duration')) and is_bot_build(m.get('items') or []):
                bot_n += 1
    except FileNotFoundError:
        pass
    return total, bot_n, wins


wb = Workbook()

# ---------------- Players ----------------
ws = wb.active
ws.title = "Players"
cols = ["account_id", "name", "bot_games", "bot_hours", "archived_matches",
        "archived_bot_games", "archive_wins",
        "win_rate_pct", "rank", "first_seen", "last_seen",
        "archive_first", "archive_last", "has_dossier", "campaigns"]
ws.append(cols)
for e in net['players']:
    aid = e['account_id']
    total, bot_n, wins = archived_stats(aid)
    d = pl_by_id.get(aid) or {}
    wr = (e.get('own_matches') and round(100 * wins / e['own_matches'], 1)) or None
    ws.append([
        aid,
        (e.get('names') or [""])[0],
        e.get('bot_games') or 0,
        e.get('bot_hours') or 0,
        total, bot_n, wins, wr,
        (d.get('overview') or {}).get('rank'),
        e.get('first_seen'), e.get('last_seen'),
        e.get('own_first'), e.get('own_last'),
        bool(e.get('has_dossier')),
        ";".join(str(c) for c in sorted(camp_of.get(aid, []))),
    ])
for i, w in enumerate([13, 24, 10, 10, 16, 19, 12, 12, 16, 12, 12, 12, 12, 11, 11], 1):
    ws.column_dimensions[get_column_letter(i)].width = w
ws.freeze_panes = "A2"

# ---------------- Matches ----------------
ws2 = wb.create_sheet("Matches")
cols2 = ["match_id", "date", "campaign", "region", "lobby", "mode", "duration",
         "winner", "radiant_win", "bot_side_players", "anonymous_slots",
         "verified_5v5", "has_opendota", "roster_account_ids"]
ws2.append(cols2)
camp_of_match = {}
for c in camps:
    for m in c['matches']:
        camp_of_match[m['match_id']] = c['id']
for m in net['matches']:
    if not m.get('bot_sides'):
        continue
    bots = [p for p in m['roster'] if p.get('bot_side')]
    ids = ";".join(str(p['account_id']) for p in bots if p.get('account_id'))
    anon = sum(1 for p in bots if not p.get('account_id'))
    parties = m.get('parties') or []
    v5 = m.get('has_opendota') and len(parties) >= 2 and all(len(p['members']) == 5 for p in parties)
    ws2.append([
        m['match_id'], (m.get('date') or "")[:19], camp_of_match.get(m['match_id']),
        m.get('region'), m.get('lobby'), m.get('mode'), m.get('duration'),
        m.get('winner'), m.get('radiant_win'), len(bots), anon,
        bool(v5), bool(m.get('has_opendota')), ids,
    ])
for i, w in enumerate([13, 20, 10, 12, 14, 14, 10, 16, 12, 16, 16, 12, 12, 60], 1):
    ws2.column_dimensions[get_column_letter(i)].width = w
ws2.freeze_panes = "A2"

wb.save("bot_network.xlsx")

import csv
with open('players.csv', 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.writer(f)
    w.writerow(cols)
    for row in ws.iter_rows(min_row=2, values_only=True):
        w.writerow(row)
with open('matches.csv', 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.writer(f)
    w.writerow(cols2)
    for row in ws2.iter_rows(min_row=2, values_only=True):
        w.writerow(row)
print(f"players: {ws.max_row - 1} rows | matches: {ws2.max_row - 1} rows")
