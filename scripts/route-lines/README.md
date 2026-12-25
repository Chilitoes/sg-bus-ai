# Ways of the bus services

Makes `backend/route_lines.json`: the way of every service, on the roads a bus may use, in its lane.
Run in an empty folder (needs python `osmium`, node, and `sg.osm.pbf`, the OpenStreetMap extract of Singapore):

1. `python net.py sg.osm.pbf net.json`: roads, bus lanes, bus-only roads and the bus route relations.
2. `python stops.py`: stops of every service and the ways saved before (reads `bus_data.db` only).
3. `python fix.py`: the few pieces the extract lacks (Johor, a new road), from the saved ways or OSRM.
4. `for i in 0 1 2 3; do node route.js "" $i 4 & done; wait`, then `cp new_0.json fixed_0.json`:
   the cheapest legal way through all stops, preferring the service's own route in OpenStreetMap;
   then moved into the left lane and rounded at corners.
5. `node pack.js <repo>/backend/route_lines.json`. `node off.js` compares the ways with the roads, before and after.

When LTA changes the stops of a service, its line no longer fits and the API falls back to OSRM until this is run again.
Map data: OpenStreetMap contributors, ODbL.
