import json, urllib.request, re, os, sys, time
DS={"type":"yesoreyeram-infinity-datasource","uid":"usage"}
def tgt(ref,path,kind,hours=None):
    # окно данных: из диапазона времени панели (${__from}) или фиксированное hours
    q="?"+("kind="+kind+"&" if kind else "")+(f"hours={hours}" if hours else "from=${__from}")
    return {"refId":ref,"datasource":DS,"type":"json","source":"url","parser":"backend","format":"table","root_selector":"",
      "url":f"http://127.0.0.1:8770/{path}{q}","url_options":{"method":"GET","data":""},
      "columns":[{"selector":"t","text":"time","type":"timestamp_epoch"},{"selector":"series","text":"series","type":"string"},{"selector":"v","text":"v","type":"number"}]}
def ov(rx,props): return {"matcher":{"id":"byRegexp","options":rx},"properties":props}
def P(k,v): return {"id":k,"value":v}
RIGHT=[P("custom.axisPlacement","right"),P("custom.scaleDistribution",{"type":"symlog","log":10,"linearThreshold":60}),P("custom.axisLabel","%/ч между замерами")]
def panel(i,title,y,h,targets,overrides,timeFrom):
    d={"custom":{"lineWidth":2,"showPoints":"auto","pointSize":4,"spanNulls":True,"fillOpacity":0,"axisPlacement":"right"},"unit":"percent","min":0,"displayName":"${__field.labels.series}"}
    return {"id":i,"type":"timeseries","title":title,"datasource":DS,"gridPos":{"x":0,"y":y,"w":24,"h":h},
     "options":{"legend":{"showLegend":False},"tooltip":{"mode":"multi","sort":"desc","maxWidth":420,"maxHeight":260}},
     "fieldConfig":{"defaults":d,"overrides":overrides},"targets":targets,
     "transformations":[{"id":"partitionByValues","options":{"fields":["series"],"naming":{"asLabels":True}}}],
     **({"timeFrom":timeFrom} if timeFrom else {})}
BAR=[P("custom.drawStyle","bars"),P("custom.fillOpacity",50),P("custom.lineWidth",0),P("custom.showPoints","never"),P("custom.barWidthFactor",0.6)]+RIGHT
EMA=[P("custom.lineStyle",{"fill":"dash","dash":[8,6]}),P("custom.lineWidth",1),P("custom.fillOpacity",0),P("custom.showPoints","never")]+RIGHT
DASH=[P("custom.lineStyle",{"fill":"dash","dash":[10,6]}),P("custom.lineWidth",3)]
AX=[P("custom.axisLabel","%/ч между замерами")]
BARS=[P("custom.drawStyle","bars"),P("custom.fillOpacity",50),P("custom.lineWidth",0),P("custom.showPoints","never"),P("custom.barWidthFactor",0.6)]
EMA2=[P("custom.lineStyle",{"fill":"dash","dash":[8,6]}),P("custom.lineWidth",2),P("custom.fillOpacity",0),P("custom.showPoints","never")]
def dpanel(i,title,y,path,tf,kinds="bar,ema",url=None):
    t=tgt("A",path,kinds)
    if url: t["url"]=url
    p=panel(i,title,y,8,[t],[ov(".*Δ .*",BARS),ov(".*≈ .*",EMA2)],tf)
    p["fieldConfig"]["defaults"]["unit"]="none"; p["fieldConfig"]["defaults"].pop("min",None); p["fieldConfig"]["defaults"]["custom"]["axisLabel"]="%/ч (симлог)"
    p["fieldConfig"]["defaults"]["custom"]["scaleDistribution"]={"type":"symlog","log":2,"linearThreshold":4}
    p["fieldConfig"]["defaults"]["custom"]["axisPlacement"]="right"
    p["fieldConfig"]["defaults"]["custom"]["lineWidth"]=2
    return p

COL={}
for _try in range(3):      # холодный расчёт фидера до ~40 с: ждём, а не молча пишем дашборд без цветов (все ряды одного цвета)
    try: COL=json.load(urllib.request.urlopen("http://127.0.0.1:8770/colors",timeout=120)); break
    except Exception: time.sleep(5)
if not COL and os.path.exists("dash/usage.json"): sys.exit(0)      # цветов нет — оставляем прежний дашборд, не портим
def color_ovs():
    out=[]
    for name,hex_ in COL.items():
        out.append(ov(".*"+re.escape(name)+"(?![\\w-]).*",[P("color",{"mode":"fixed","fixedColor":hex_})]))
    return out
WID={"Агент":120,"Модель":85,"Акк":45,"Сейчас":88,"Темп":83,"Стоимость":75,"Тишина":110,"Аккаунт":165,"Окно":55,"Сброс через":110,"Прогноз 100%":130}
def table(i,title,y,path,namecol,h=5):
    maps=[{"type":"value","options":{n:{"color":c,"index":k} for k,(n,c) in enumerate(COL.items())}}]
    return {"id":i,"type":"table","title":title,"datasource":DS,"gridPos":{"x":0,"y":y,"w":24,"h":h},
     "options":{"showHeader":True,"cellHeight":"sm"},
     "fieldConfig":{"defaults":{"custom":{"align":"left","cellOptions":{"type":"auto"},"width":80,"minWidth":40}},
       "overrides":[{"matcher":{"id":"byName","options":namecol},"properties":[P("mappings",maps),P("custom.cellOptions",{"type":"color-text"}),P("custom.width",WID.get(namecol,120))]}]+
         [{"matcher":{"id":"byName","options":c},"properties":[P("custom.width",w)]} for c,w in WID.items() if c!=namecol]},
     "targets":[{"refId":"A","datasource":DS,"type":"json","source":"url","parser":"backend","format":"table","root_selector":"",
       "url":f"http://127.0.0.1:8770/{path}","url_options":{"method":"GET","data":""}}]}
def colored(p):
    p["fieldConfig"]["overrides"]=color_ovs()+p["fieldConfig"]["overrides"]; return p
AG=list(COL)
def gap(p, ms=86400000):  # дыра в данных > суток не соединяется линией (spanNulls — порог в мс), а не рисуется как реальные значения
    p["fieldConfig"]["defaults"]["custom"]["spanNulls"]=ms; return p
import math, urllib.request
def th(path, dflt):
    try: n=len(json.load(urllib.request.urlopen("http://127.0.0.1:8770/"+path,timeout=5)))
    except Exception: return dflt
    return max(3, math.ceil(((n+1)*36+56)/38))  # заголовок + строки по 36px + рамка панели; без скролла
HA=th("agents_table",6); HL=th("accounts_table",6)+3
try: HB=max(4, math.ceil(((len(json.load(urllib.request.urlopen("http://127.0.0.1:8772/burn",timeout=5)))+1)*36+56)/38))
except Exception: HB=6
try: HR=max(4, math.ceil(((len(json.load(urllib.request.urlopen("http://127.0.0.1:8772/roster",timeout=15)))+1)*36+56)/38))
except Exception: HR=8
COLS_R=["Нужен новый","Проект","Роль/линия","Агент","Состояние","С","Жив","ctx, %","Воскресить","Кому писать","Последнее в JOURNAL"]
def roster_panel(i,y,h):   # fixer-29: «Роли» (фидер :8772/roster = infra/chain/roster.py), «нужен новый» красным
    ov=lambda n,pr:{"matcher":{"id":"byName","options":n},"properties":pr}
    return {"id":i,"type":"table","title":"Роли: кто жив, нужен ли новый, можно ли воскресить, кому писать (красным — нужен новый)","datasource":DS,"gridPos":{"x":0,"y":y,"w":24,"h":h},
     "options":{"showHeader":True,"cellHeight":"sm"},
     "transformations":[{"id":"organize","options":{"indexByName":{n:j for j,n in enumerate(COLS_R)}}}],
     "fieldConfig":{"defaults":{"custom":{"align":"left","width":120}},"overrides":[
       ov("Нужен новый",[P("custom.width",300),P("custom.cellOptions",{"type":"color-text"}),P("mappings",[{"type":"regex","options":{"pattern":"ДА.*","result":{"color":"red","index":0}}},{"type":"regex","options":{"pattern":"нет.*","result":{"color":"green","index":1}}}])]),
       ov("Агент",[P("custom.width",290)]),ov("Кому писать",[P("custom.width",290)]),ov("Воскресить",[P("custom.width",200)]),ov("Жив",[P("custom.width",230)]),ov("С",[P("custom.width",100)]),ov("ctx, %",[P("custom.width",70)]),ov("Последнее в JOURNAL",[P("custom.width",500)])]},
     "targets":[{"refId":"A","datasource":DS,"type":"json","source":"url","parser":"backend","format":"table","root_selector":"","url":"http://127.0.0.1:8772/roster","url_options":{"method":"GET","data":""}}]}
def burn_panel(i,y,h):   # fixer-27: «Сгорание контекста» (фидер :8772/burn → ctx_burn_table.json), первой колонкой — полное имя агента
    ov=lambda n,pr:{"matcher":{"id":"byName","options":n},"properties":pr}
    return {"id":i,"type":"table","title":"Сгорание контекста: темп, база роли, когда доживёт до софта (тревога — красным)","datasource":DS,"gridPos":{"x":0,"y":y,"w":24,"h":h},
     "options":{"showHeader":True,"cellHeight":"sm"},
     "transformations":[{"id":"organize","options":{"indexByName":{n:j for j,n in enumerate(["Агент","Тревога","%/ч (30 мин)","ctx, %","Средний темп, %/ч","База роли, %/ч","Роль","Старт, %","Жизнь, ч","Доживёт до"])}}}],   # Grafana переставляет колонки (null в 1-й строке) — порядок задаём явно
     "fieldConfig":{"defaults":{"custom":{"align":"left","width":110}},"overrides":[
       ov("Агент",[P("custom.width",300)]),
       ov("ctx, %",[P("custom.cellOptions",{"type":"gauge","mode":"lcd"}),P("min",0),P("max",60),P("custom.width",150)]),
       ov("Тревога",[P("custom.width",460),P("custom.cellOptions",{"type":"color-text"}),P("mappings",[{"type":"value","options":{"—":{"color":"green","index":0}}},{"type":"regex","options":{"pattern":".+","result":{"color":"red","index":1}}}])])]},
     "targets":[{"refId":"A","datasource":DS,"type":"json","source":"url","parser":"backend","format":"table","root_selector":"","url":"http://127.0.0.1:8772/burn","url_options":{"method":"GET","data":""}}]}
d={"uid":"usage","title":"Агенты и лимиты","timezone":"browser","refresh":"30s","graphTooltip":1,"time":{"from":"now-6h","to":"now"},"schemaVersion":39,"templating":{"list":[{"name":"days","label":"Недельный лимит, дней","type":"custom","query":"1,2,3,5,7,10,14,21,30","current":{"text":"7","value":"7"},"options":[{"text":x,"value":x,"selected":x=="7"} for x in "1,2,3,5,7,10,14,21,30".split(",")],"hide":0}]},"panels":[
 colored(panel(1,"Заполнение контекста агентов, %",0,9,[tgt("A","agents","solid")],[],None)),
 table(2,"Агенты",9,"agents_table","Агент",HA),
 burn_panel(9,9+HA,HB),
 roster_panel(10,9+HA+HB,HR),
 colored(dpanel(3,"Скорость роста контекста, %/ч: столбики — между замерами, пунктир — сглаженная",9+HA+HB+HR,"agents",None)),
 colored(panel(4,"Лимит 5ч по аккаунтам, %",17+HA+HB+HR,9,[tgt("A","accounts","solid")],[],None)),
 table(5,"Лимиты",26+HA+HB+HR,"accounts_table","Аккаунт",HL),
 colored(dpanel(6,"Скорость расхода лимита 5ч, %/ч: столбики — между замерами, пунктир — сглаженная",26+HA+HB+HR+HL,"accounts",None)),
 gap(colored(panel(7,"Недельный лимит (7д) и Colab, %",34+HA+HB+HR+HL,8,[tgt("A","accounts","dash,dot",None).__class__ and {**tgt("A","accounts","dash,dot",168),"url":"http://127.0.0.1:8770/accounts?kind=dash,dot&days=${days}"}],[],"${days}d"))),
 colored(dpanel(8,"Скорость расхода недельного лимита 7д, %/ч: столбики — между замерами, пунктир — сглаженная (6 ч), по ней прогноз",42+HA+HB+HR+HL,"week_rate","${days}d","wbar,wema","http://127.0.0.1:8770/week_rate?kind=wbar,wema&days=${days}"))]}
d["panels"][-1]["fieldConfig"]["defaults"]["custom"]["scaleDistribution"]["linearThreshold"]=0.3
new=json.dumps(d,ensure_ascii=False)
old=open("dash/usage.json").read() if os.path.exists("dash/usage.json") else ""
if new!=old: open("dash/usage.json","w").write(new)

try:
    import subprocess; subprocess.run(["python3","mktrain.py"],timeout=20)   # дашборд «Тренировки»: высота таблицы по числу строк
except Exception: pass
