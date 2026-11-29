import sys,re
sys.path.insert(0,'scripts')
import fetch_events as f
for u in sys.argv[1:]:
    try: t=f.get_text(u)
    except Exception as e: print(u,'ERR',e); continue
    print('=====',u,len(t))
    for k in ['__NEXT_DATA__','__NUXT__','__INITIAL_STATE__','application/json','ld+json','data-showtime','datetime=','"showtimes"','"startTime"','"start"','wp-json','graphql','api.']:
        i=t.find(k)
        if i>=0: print('  ',k,'@',i,':',re.sub(r'\s+',' ',t[max(0,i-150):i+350]))
