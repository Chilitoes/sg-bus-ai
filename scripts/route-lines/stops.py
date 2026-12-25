import sqlite3,json,os,sys,collections
c=sqlite3.connect(f"file:{os.path.realpath(os.path.expanduser('~/sg-bus-ai/backend/bus_data.db'))}?mode=ro",uri=True)
print([r[1] for r in c.execute('pragma table_info(bus_routes)')]); out=collections.OrderedDict(); miss=0
for s,d,q,code,la,lo in c.execute('select r.service_no,r.direction,r.stop_sequence,r.bus_stop_code,s.latitude,s.longitude from bus_routes r left join bus_stops s on s.bus_stop_code=r.bus_stop_code order by r.service_no,r.direction,r.stop_sequence'):
    if not la: miss+=1; continue
    out.setdefault(f'{s.upper()}|{d}',[]).append([code,la,lo])
old={}; bad=0
for s,d,co,ix,st in c.execute('select service_no,direction,coords,stop_index,straight_legs from route_shapes'):
    old[f'{s}|{d}']=[json.loads(co),json.loads(ix),st]; bad+=len(json.loads(ix))!=len(out.get(f'{s}|{d}',[]))
json.dump(out,open('stops.json','w')); json.dump(old,open('old_shapes.json','w')); print(len(out),'directions, stops without place',miss,'| saved shapes',len(old),'that no longer fit the stop list',bad)
