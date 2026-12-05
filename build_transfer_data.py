# Builds transfer_data.json, the static half of the transfers page:
# which stops are close enough to each other to transfer between, and
# which routes serve each stop.
#
# The MBTA's own transfers.txt only covers moves between platforms
# inside stations, not "get off the 1 and walk to the 47 stop across
# the street", so we work out transfer points ourselves: two stops
# count if they share a parent station or are within WALK_METERS of
# each other (for stations, measured from the nearest entrance or
# platform).
#
# The GTFS feed changes a few times a year.  Stop ids are quite stable,
# so stale data mostly means a new or rerouted route doesn't show up as
# a transfer option, but rerun this after each schedule change:
#
#   curl -LO https://cdn.mbta.com/MBTA_GTFS.zip
#   python3 build_transfer_data.py MBTA_GTFS.zip

import csv
import io
import json
import math
import os
import sys
import zipfile
from collections import defaultdict

# Straight-line, so actual walks are longer; we show the distance and
# let the rider judge.
WALK_METERS = 200

# route_pattern_typicality: 1 typical, 2 deviation, 3 highly atypical,
# 4 diversion, 5 canonical-only.  Diversions are temporary shuttles and
# detours that would otherwise linger as phantom transfer points.
TYPICALITIES = {"1", "2", "3"}


def read(z, name):
  with z.open(name) as f:
    return list(csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")))


def meters(a, b):
  lat1, lon1 = a
  lat2, lon2 = b
  dlat = (lat1 - lat2) * 111320
  dlon = (lon1 - lon2) * 111320 * math.cos(math.radians((lat1 + lat2) / 2))
  return math.hypot(dlat, dlon)


def main(zip_path, out_path):
  z = zipfile.ZipFile(zip_path)

  feed = read(z, "feed_info.txt")[0]

  patterns = {}  # representative trip id -> (route, direction)
  typical = set()  # representative trip ids of typical patterns
  for p in read(z, "route_patterns.txt"):
    if p["route_pattern_typicality"] in TYPICALITIES:
      patterns[p["representative_trip_id"]] = (p["route_id"],
                                               int(p["direction_id"]))
    if p["route_pattern_typicality"] == "1":
      typical.add(p["representative_trip_id"])

  # Where a route branches -- the Red Line to Ashmont or Braintree, the
  # 70 to Market Place Drive or Waltham Center -- switching to a
  # vehicle on the same route is a real transfer.  Only typical
  # patterns count: every route has occasional short turns, and those
  # aren't worth offering as a connection.
  branches = defaultdict(lambda: [set(), set()])  # route -> per direction
  headsigns = {}  # typical representative trip id -> headsign
  for t in read(z, "trips.txt"):
    if t["trip_id"] in typical and t["trip_headsign"]:
      branches[t["route_id"]][int(t["direction_id"])].add(t["trip_headsign"])
      headsigns[t["trip_id"]] = t["trip_headsign"]

  # (route, direction) -> last stops of its typical patterns, so a
  # connection that ends right where you'd board it ("90 to Davis",
  # boarding at Davis) isn't offered.
  last_stop = {}  # representative trip id -> (sequence, stop id)
  serves = defaultdict(set)  # stop id -> {(route, direction)}
  # stop id -> {(route, direction): {headsign}}, so we know at which
  # stops you could actually switch branches.
  stop_branches = defaultdict(lambda: defaultdict(set))
  with z.open("stop_times.txt") as f:
    for row in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
      key = patterns.get(row["trip_id"])
      if key and row["pickup_type"] != "1":  # 1: no pickup
        serves[row["stop_id"]].add(key)
        if row["trip_id"] in headsigns:
          stop_branches[row["stop_id"]][key].add(headsigns[row["trip_id"]])
      if row["trip_id"] in typical:
        seq = int(row["stop_sequence"])
        if seq > last_stop.get(row["trip_id"], (-1, None))[0]:
          last_stop[row["trip_id"]] = (seq, row["stop_id"])
  termini = defaultdict(set)  # terminus stop id -> {(route, direction)}
  for trip_id, (_, stop_id) in last_stop.items():
    termini[stop_id].add(patterns[trip_id])

  stops = {s["stop_id"]: s for s in read(z, "stops.txt")}

  # A station's location is fuzzy -- the platforms and entrances can be
  # a long way from its nominal point -- so measure from all of them.
  station_points = defaultdict(list)  # parent id -> [(lat, lon)]
  for s in stops.values():
    if s["parent_station"] and s["stop_lat"]:
      station_points[s["parent_station"]].append(
          (float(s["stop_lat"]), float(s["stop_lon"])))

  def points(stop_id):
    s = stops[stop_id]
    if s["parent_station"]:
      return station_points[s["parent_station"]]
    return [(float(s["stop_lat"]), float(s["stop_lon"]))]

  served = sorted(stop_id for stop_id in serves if stop_id in stops)

  # Grid bucketing so this isn't 8000^2 distance checks.
  cell = WALK_METERS / 111320 * 2
  grid = defaultdict(set)
  for stop_id in served:
    for lat, lon in points(stop_id):
      grid[int(lat // cell), int(lon // cell)].add(stop_id)

  nearby = {}  # stop id -> [[other stop id, meters], ...]
  for stop_id in served:
    parent = stops[stop_id]["parent_station"]
    found = {}
    for lat, lon in points(stop_id):
      gy, gx = int(lat // cell), int(lon // cell)
      for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
          for other in grid.get((gy + dy, gx + dx), ()):
            if other == stop_id or other in found:
              continue
            if parent and stops[other]["parent_station"] == parent:
              found[other] = 0
              continue
            d = min(meters(a, b) for a in points(stop_id)
                    for b in points(other))
            if d <= WALK_METERS:
              found[other] = round(d)
    nearby[stop_id] = sorted([[k, v] for k, v in found.items()],
                             key=lambda kv: (kv[1], kv[0]))

  def near(a, b):
    # Whether you could walk between stops a and b.
    pa, pb = stops[a]["parent_station"], stops[b]["parent_station"]
    if a == b or (pa and pa == pb):
      return True
    return min(meters(x, y) for x in points(a)
               for y in points(b)) <= WALK_METERS

  # stop id -> [[route, direction], ...] for every route-direction
  # whose typical trips all end within walking distance of the stop.
  # Mostly buses heading into the station you'd be getting off at: you
  # can't usefully transfer to them there.
  all_termini = defaultdict(set)  # (route, direction) -> {terminus}
  for terminus, keys in termini.items():
    if terminus in stops and stops[terminus]["stop_lat"]:
      for key in keys:
        all_termini[key].add(terminus)
  ends_here = defaultdict(list)
  for key, ends in all_termini.items():
    # Only stops near the first terminus can be near all of them.
    first = min(ends)
    for lat, lon in points(first):
      gy, gx = int(lat // cell), int(lon // cell)
      for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
          for stop_id in grid.get((gy + dy, gx + dx), ()):
            if list(key) in ends_here[stop_id]:
              continue
            if all(near(t, stop_id) for t in ends):
              ends_here[stop_id].append(list(key))

  def stop_name(stop_id):
    s = stops[stop_id]
    if s["parent_station"] and s["parent_station"] in stops:
      return stops[s["parent_station"]]["stop_name"]
    return s["stop_name"]

  directions = defaultdict(lambda: ["", ""])
  for d in read(z, "directions.txt"):
    directions[d["route_id"]][int(d["direction_id"])] = (
        d["direction_destination"])

  # route id -> [title, sort order, [dest0, dest1],
  #              [[branch headsigns dir 0], [... dir 1]]]
  routes = {}
  for r in read(z, "routes.txt"):
    # Rapid transit short names are things like "B" for the Green Line
    # B branch, which is unclear out of context.
    if r["route_type"] in ("0", "1"):
      title = r["route_long_name"] or r["route_short_name"]
    else:
      title = r["route_short_name"] or r["route_long_name"]
    routes[r["route_id"]] = [
        title or r["route_id"],
        int(r["route_sort_order"] or 0),
        directions[r["route_id"]],
        [sorted(h) for h in branches[r["route_id"]]],
    ]

  data = {
      "feed_version": feed.get("feed_version", ""),
      "walk_meters": WALK_METERS,
      "routes": routes,
      # stop id -> [name, [[route, direction], ...],
      #             [[route, direction, [headsigns]], ...] for routes
      #             that branch in that direction,
      #             [[route, direction], ...] that end near here]
      "stops": {s: [stop_name(s), sorted([list(k) for k in serves[s]]),
                    sorted([[r, d, sorted(h)]
                            for (r, d), h in stop_branches[s].items()
                            if len(branches[r][d]) > 1]),
                    sorted(ends_here[s])]
                for s in served},
      "nearby": nearby,
  }
  with open(out_path, "w") as f:
    json.dump(data, f, separators=(",", ":"), sort_keys=True)
  print("Wrote %s: %d stops, %d nearby pairs, %d bytes" % (
      out_path, len(served), sum(len(v) for v in nearby.values()),
      os.path.getsize(out_path)))


if __name__ == "__main__":
  if len(sys.argv) != 2:
    sys.exit("usage: %s MBTA_GTFS.zip" % sys.argv[0])
  main(sys.argv[1], os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "transfer_data.json"))
