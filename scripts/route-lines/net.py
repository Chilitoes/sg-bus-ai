"""Roads a bus may use + bus route relations, from the OpenStreetMap extract -> net.json (nodes, directed-edge source)."""
import osmium,json,sys,collections
OK={'motorway','trunk','primary','secondary','tertiary','unclassified','residential','living_street','service','busway','bus_guideway','road','motorway_link','trunk_link','primary_link','secondary_link','tertiary_link'}
F={'motorway':.95,'trunk':.95,'primary':1,'secondary':1,'tertiary':1.02,'busway':.8,'bus_guideway':.8,'unclassified':1.1,'residential':1.2,'living_street':1.6,'service':1.5}
ways={}; nodes={}; rel=collections.defaultdict(set)
class H(osmium.SimpleHandler):
    def way(s,w):
        t=w.tags; h=t.get('highway'); bus=t.get('bus') or t.get('psv') or t.get('access:bus') or ''
        good=bus in('yes','designated','official','permissive')
        if h not in OK and not(good and h in('pedestrian','track','footway')): return
        if t.get('area')=='yes': return
        acc=t.get('motor_vehicle') or t.get('vehicle') or t.get('access') or ''
        f=F.get(h.replace('_link',''),1.1)
        if good: f=min(f,.95)
        elif bus=='no': return
        elif acc in('no','private','customers','permit','delivery'): f*=3
        if t.get('service') in('parking_aisle','driveway','drive-through','emergency_access'): f*=2.5
        if t.get('construction') or h=='construction': return
        o=t.get('oneway') or ('yes' if t.get('junction') in('roundabout','circular') or h in('motorway','motorway_link') else 'no'); d=0 if o in('no','reversible','alternating') else -1 if o in('-1','reverse') else 1
        if d and (t.get('oneway:bus')=='no' or t.get('oneway:psv')=='no' or (t.get('busway:right') or t.get('busway') or '').startswith('opposite')): d=0
        ids=[]
        for n in w.nodes:
            if n.location.valid(): nodes[n.ref]=(round(n.location.lat,7),round(n.location.lon,7)); ids.append(n.ref)
        if len(ids)>1: ways[w.id]=(ids,round(f,2),d,h.replace('_link',''),int(t.get('lanes')) if (t.get('lanes') or '').isdigit() else 0,1 if t.get('tunnel') in('yes','building_passage') else 0)
    def relation(s,r):
        t=r.tags
        if t.get('type')=='route' and t.get('route') in('bus','trolleybus') and t.get('ref'):
            for ref in t['ref'].upper().replace(' ','').split(';'):
                rel[ref]|={m.ref for m in r.members if m.type=='w'}
H().apply_file(sys.argv[1],locations=True)
use=collections.Counter(n for ids,*_ in ways.values() for n in ids); ix={n:i for i,n in enumerate(use)}
json.dump(dict(nodes=[nodes[n] for n in use],ways=[[w,[ix[n] for n in ids],*r] for w,(ids,*r) in ways.items()],rel={k:sorted(v&ways.keys()) for k,v in rel.items()}),open(sys.argv[2],'w'),separators=(',',':'))
print(len(ways),'ways',len(use),'nodes',len(rel),'bus relations')
