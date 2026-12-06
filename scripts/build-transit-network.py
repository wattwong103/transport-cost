#!/usr/bin/env python3
"""
Build data/transit-network.json — the compact, route-level network the
browser uses for journey planning and reach maps (js/graph.js).

Every bus route, boat service and rail line keeps its identity, so the
client charges a fare each time a passenger boards and applies the mode's
fare table per leg.

Inputs
  data/rail-network.json      rail lines and stations (scripts/build-rail-network.py)
  National GTFS feed           Office of Transport and Traffic Policy and Planning
                               (OTP, "namtang"), CC BY 4.0. Downloaded to
                               .cache/namtang-gtfs.zip; pass --refresh to fetch again.

Output schema
  stops:   [[lat, lng, kind, nameEn, nameTh]]   kind: r=rail station, b=bus stop, o=pier
  codes:   {stopIdx: "BL13"}                    official code for rail stations
  routes:  [{k, f, id, n, d?, dTh?, c?, h?, s:[stopIdx]}]
           k=kind, f=fare id (transport-modes.json), n=route name/number,
           d/dTh=description EN/TH, h=typical headway in minutes, s=stop sequence
  railTransfers: [[a, b, walk_m]]
  interchanges: [{name, nameTh, lat, lng, codes, busRoutes}]
"""

import csv
import io
import json
import math
import os
import re
import sys
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAIL_PATH = os.path.join(REPO, 'data', 'rail-network.json')
OUT_PATH = os.path.join(REPO, 'data', 'transit-network.json')
FEED_URL = 'https://namtang-api.otp.go.th/download/namtang-gtfs.zip'
FEED_CACHE = os.path.join(REPO, '.cache', 'namtang-gtfs.zip')

BBOX = (13.45, 14.10, 100.25, 100.95)   # lat min/max, lng min/max
IN_BBOX_SHARE = 0.8                      # share of a route's stops that must be in BBOX
INTERCHANGE_RADIUS_M = 300
EXCLUDE_AGENCIES = {'TTA'}               # Saen Saep Minburi electric boat: stopped 30 Sep 2025

# Boat services by route name (first match wins) -> fare id
BOAT_FARES = [
    (r'ธงแดง', 'cp_red'),
    (r'ธงเขียวเหลือง', 'cp_green'),
    (r'ธงเหลือง', 'cp_yellow'),
    (r'ธงส้ม', 'cp_orange'),
    (r'ไม่มีธง', 'cp_local'),
    (r'แสนแสบ', 'khlong'),
    (r'ผดุงกรุงเกษม', 'khlong_padung'),
    (r'ภาษีเจริญ', 'khlong_phasi'),
    (r'ข้ามฟาก', 'ferry'),
]


def hav_m(a, b):
    R = 6371000
    dlat = math.radians(b[0] - a[0])
    dlng = math.radians(b[1] - a[1])
    h = (math.sin(dlat / 2) ** 2 + math.cos(math.radians(a[0])) *
         math.cos(math.radians(b[0])) * math.sin(dlng / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(h))


def split_name(s):
    """Feed names are 'Thai;English'. Returns (en, th)."""
    parts = [p.strip() for p in (s or '').split(';', 1)]
    th = parts[0]
    en = parts[1] if len(parts) > 1 else ''
    return en, th


def get_feed(refresh):
    if refresh or not os.path.exists(FEED_CACHE):
        os.makedirs(os.path.dirname(FEED_CACHE), exist_ok=True)
        print(f'downloading {FEED_URL} ...')
        tmp = FEED_CACHE + '.part'
        with urllib.request.urlopen(FEED_URL, timeout=300) as r, open(tmp, 'wb') as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        os.replace(tmp, FEED_CACHE)
    return zipfile.ZipFile(FEED_CACHE)


def rows(z, name):
    with z.open(name) as fh:
        yield from csv.DictReader(io.TextIOWrapper(fh, encoding='utf-8-sig'))


PLACEHOLDER_NAMES = {'visual stop', 'จุดขึ้นลง', ''}
NEAR_NAME_M = 400


def is_placeholder(row):
    return row[2] != 'r' and row[3].strip().lower() in PLACEHOLDER_NAMES and row[4].strip() in PLACEHOLDER_NAMES


def hhmm(t):
    h, m, *_ = (int(x) for x in t.split(':'))
    return h * 60 + m


class Stops:
    def __init__(self):
        self.rows = []

    def add(self, lat, lng, kind, en, th):
        self.rows.append([round(lat, 6), round(lng, 6), kind, en or '', th or ''])
        return len(self.rows) - 1


def main():
    z = get_feed('--refresh' in sys.argv)
    feed_info = next(rows(z, 'feed_info.txt'), {})
    stops = Stops()
    routes = []

    # ---------------- rail (curated, from OSM) ----------------
    rail = json.load(open(RAIL_PATH, encoding='utf-8'))
    code_idx = {}
    for code, s in rail['stations'].items():
        code_idx[code] = stops.add(s['lat'], s['lng'], 'r', s['name'], s['nameTh'])
    codes = {i: c for c, i in code_idx.items()}
    for line in rail['lines']:
        routes.append({'k': 'r', 'f': line['fare'], 'id': line['id'], 'n': line['name'],
                       'dTh': line['nameTh'], 'c': line['color'],
                       's': [code_idx[c] for c in line['stations']]})
    rail_transfers = [[code_idx[t['a']], code_idx[t['b']], t['walk_m']] for t in rail['transfers']]
    print(f"rail: {len(code_idx)} stations, {len(rail['lines'])} lines")

    # ---------------- bus + boat (national GTFS) ----------------
    gstops = {r['stop_id']: r for r in rows(z, 'stops.txt')}
    groutes = {r['route_id']: r for r in rows(z, 'routes.txt') if r['route_type'] in ('3', '4')}
    trips = {}
    for t in rows(z, 'trips.txt'):
        if t['route_id'] in groutes:
            trips[t['trip_id']] = t
    seqs = defaultdict(list)
    for st in rows(z, 'stop_times.txt'):
        if st['trip_id'] in trips:
            seqs[st['trip_id']].append((int(st['stop_sequence']), st['stop_id']))
    headways = defaultdict(list)
    for f in rows(z, 'frequencies.txt'):
        if f['trip_id'] in trips:
            headways[f['trip_id']].append((hhmm(f['start_time']), hhmm(f['end_time']), int(f['headway_secs']) / 60))

    def in_bbox(sid):
        s = gstops.get(sid)
        if not s:
            return False
        lat, lng = float(s['stop_lat']), float(s['stop_lon'])
        return BBOX[0] <= lat <= BBOX[1] and BBOX[2] <= lng <= BBOX[3]

    # longest trip per (route, direction)
    best = {}
    for tid, seq in seqs.items():
        t = trips[tid]
        key = (t['route_id'], t.get('direction_id') or '0')
        if key not in best or len(seq) > len(seqs[best[key]]):
            best[key] = tid

    stop_idx = {}
    counts = defaultdict(int)
    skipped = defaultdict(int)
    for (rid, direction), tid in sorted(best.items()):
        r = groutes[rid]
        if r['agency_id'] in EXCLUDE_AGENCIES:
            skipped['excluded agency'] += 1
            continue
        seq = [sid for _, sid in sorted(seqs[tid])]
        if len(seq) < 2 or sum(map(in_bbox, seq)) / len(seq) < IN_BBOX_SHARE:
            skipped['outside Bangkok'] += 1
            continue
        if r['route_type'] == '3':
            kind, fare = 'b', ('bus_tsb' if r['agency_id'] == 'TSB' else 'bus')
        else:
            kind = 'o'
            if r['agency_id'].startswith('TSB'):
                fare = 'smart_ferry'
            else:
                text = r['route_short_name'] + ' ' + r['route_long_name']
                fare = next((f for pat, f in BOAT_FARES if re.search(pat, text)), None)
            if not fare:
                skipped['unclassified boat'] += 1
                print('  skip boat:', r['route_short_name'], r['route_long_name'][:60])
                continue
        idxs = []
        for sid in seq:
            if sid not in stop_idx:
                s = gstops[sid]
                en, th = split_name(s['stop_name'])
                stop_idx[sid] = stops.add(float(s['stop_lat']), float(s['stop_lon']), kind, en, th)
            i = stop_idx[sid]
            if not idxs or idxs[-1] != i:
                idxs.append(i)
        en, th = split_name(r['route_long_name'])
        h = None
        if headways.get(tid):
            hw = headways[tid]
            peak = [x for x in hw if x[0] <= 8 * 60 < x[1]]
            h = round((peak or sorted(hw, key=lambda x: x[2]))[0][2])
        route = {'k': kind, 'f': fare, 'id': f'g{rid}-{direction}',
                 'n': r['route_short_name'].strip(), 'd': en, 'dTh': th, 's': idxs}
        if h:
            route['h'] = h
        routes.append(route)
        counts[fare] += 1
    print('gtfs routes kept:', dict(counts))
    print('gtfs routes skipped:', dict(skipped))

    # ---------------- unnamed hail-and-ride stops ----------------
    # The feed labels ~40% of stops "visual stop / จุดขึ้นลง". Name them after
    # the nearest named stop within NEAR_NAME_M, otherwise leave them blank
    # (the client shows "Bus stop").
    named_cell = defaultdict(list)
    for i, row in enumerate(stops.rows):
        if not is_placeholder(row):
            named_cell[(int(row[0] / 0.005), int(row[1] / 0.005))].append(i)
    renamed = blanked = 0
    for row in stops.rows:
        if not is_placeholder(row):
            continue
        best_i, best_d = None, NEAR_NAME_M
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                for j in named_cell[(int(row[0] / 0.005) + dr, int(row[1] / 0.005) + dc)]:
                    d = hav_m(row[:2], stops.rows[j][:2])
                    if d < best_d:
                        best_i, best_d = j, d
        if best_i is None:
            row[3], row[4] = '', ''
            blanked += 1
        else:
            ref = stops.rows[best_i]
            row[3] = 'near ' + (ref[3] or ref[4]) if (ref[3] or ref[4]) else ''
            row[4] = 'ใกล้ ' + ref[4] if ref[4] else ''
            renamed += 1
    print(f'placeholder stops: {renamed} named after a nearby stop, {blanked} left unnamed')

    # ---------------- interchanges ----------------
    bus_routes_at = defaultdict(set)
    for r in routes:
        if r['k'] == 'b':
            for s in r['s']:
                bus_routes_at[s].add(r['n'])
    cell = defaultdict(list)
    for i, row in enumerate(stops.rows):
        if row[2] == 'b':
            cell[(int(row[0] / 0.005), int(row[1] / 0.005))].append(i)
    groups = {}
    for code, i in code_idx.items():
        lat, lng, _, name, th = stops.rows[i]
        served = set()
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                for b in cell[(int(lat / 0.005) + dr, int(lng / 0.005) + dc)]:
                    if hav_m((lat, lng), stops.rows[b][:2]) <= INTERCHANGE_RADIUS_M:
                        served |= bus_routes_at[b]
        g = groups.setdefault(name, {'name': name, 'nameTh': th, 'lat': lat, 'lng': lng,
                                     'codes': [], 'busRoutes': set()})
        g['codes'].append(code)
        g['busRoutes'] |= served
    interchanges = []
    for g in groups.values():
        if g['busRoutes']:
            g['busRoutes'] = sorted(g['busRoutes'])
            interchanges.append(g)
    interchanges.sort(key=lambda g: -len(g['busRoutes']))
    print('interchanges:', len(interchanges), '; top:',
          ', '.join(f"{g['name']}({len(g['busRoutes'])})" for g in interchanges[:8]))

    out = {
        'meta': {
            'built': date.today().isoformat(),
            'feedVersion': feed_info.get('feed_version', ''),
            'sources': [
                'Rail stations and lines: OpenStreetMap contributors (ODbL)',
                'Bus and boat routes, stops and headways: Office of Transport and Traffic '
                'Policy and Planning (OTP) national GTFS feed, CC BY 4.0, version '
                + feed_info.get('feed_version', '?'),
            ],
        },
        'stops': stops.rows,
        'codes': codes,
        'routes': routes,
        'railTransfers': rail_transfers,
        'interchanges': interchanges,
    }
    with open(OUT_PATH, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
    n_nodes = len(stops.rows) + sum(len(r['s']) for r in routes)
    print(f"wrote {OUT_PATH} ({os.path.getsize(OUT_PATH) / 1024:.0f} KB): "
          f"{len(stops.rows)} stops, {len(routes)} routes, ~{n_nodes} graph nodes")


if __name__ == '__main__':
    main()
