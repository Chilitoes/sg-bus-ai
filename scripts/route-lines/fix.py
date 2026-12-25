# Pieces of road that the map extract lacks (Johor side, a few new roads): from the saved OSRM shapes, or asked once.
import json,urllib.request,time
S=json.load(open('stops.json')); O=json.load(open('old_shapes.json')); F={}
def old(k,i):
    c,ix,_=O[k]; F[f'{k}|{i}']=c[ix[i-1]:ix[i]+1]
def ask(k,i):
    a,b=S[k][i-1],S[k][i]; time.sleep(1.2)
    u=f'https://router.project-osrm.org/route/v1/driving/{a[2]:.6f},{a[1]:.6f};{b[2]:.6f},{b[1]:.6f}?overview=full&geometries=geojson&continue_straight=false'
    r=json.load(urllib.request.urlopen(urllib.request.Request(u,headers={'User-Agent':'route-shape-check/1'}),timeout=20))['routes'][0]
    print(k,i,a[0],b[0],round(r['distance'])); F[f'{k}|{i}']=[[y,x] for x,y in r['geometry']['coordinates']]
for k,i in [('35|1',12),('35|1',13),('35|1',22),('950|1',8),('160|1',39),('170|1',65)]: old(k,i); print(k,i,len(F[f'{k}|{i}']))
F['170X|1|7']=O['950|1'][0][O['950|1'][1][7]:O['950|1'][1][8]+1]
for k,i in [('254|1',9),('254|1',13),('170|2',1),('35|1',13)]:
    try: ask(k,i)
    except Exception as e: print(k,i,'failed',e)
json.dump(F,open('fix.json','w'))
