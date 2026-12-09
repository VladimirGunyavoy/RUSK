"""Дашборд «Железо машин» -> dash/hw.json. Данные: sysmetrics.py :8771 (CPU/GPU/RAM/диск каждой машины)."""
import json
DS={"type":"yesoreyeram-infinity-datasource","uid":"usage"}
def tgt(metric):
    return {"refId":"A","datasource":DS,"type":"json","source":"url","parser":"backend","format":"table","root_selector":"",
      "url":f"http://127.0.0.1:8771/m?metric={metric}&from=${{__from}}","url_options":{"method":"GET","data":""},
      "columns":[{"selector":"t","text":"time","type":"timestamp_epoch"},{"selector":"series","text":"series","type":"string"},{"selector":"v","text":"v","type":"number"}]}
def panel(i,title,metric,x,y,unit="percent",mx=100):
    d={"custom":{"lineWidth":2,"showPoints":"never","spanNulls":300000,"fillOpacity":8},"unit":unit,"min":0,"displayName":"${__field.labels.series}"}
    if mx: d["max"]=mx
    return {"id":i,"type":"timeseries","title":title,"datasource":DS,"gridPos":{"x":x,"y":y,"w":12,"h":8},
      "options":{"legend":{"showLegend":True,"displayMode":"list","placement":"bottom"},"tooltip":{"mode":"multi","sort":"desc"}},
      "fieldConfig":{"defaults":d,"overrides":[]},"targets":[tgt(metric)],
      "transformations":[{"id":"partitionByValues","options":{"fields":["series"],"naming":{"asLabels":True}}}]}
ps=[panel(1,"CPU, %","cpu",0,0),panel(2,"GPU загрузка, %","gpu",12,0),panel(3,"Оперативная память, %","mem",0,8),
    panel(4,"Диск (корень / C:), % занято","disk",12,8),panel(5,"GPU видеопамять, %","gpumem",0,16),panel(6,"GPU температура, °C","gputemp",12,16,"celsius",100),
    panel(7,"CPU температура, °C","cputemp",0,24,"celsius",100),panel(8,"Материнская плата температура, °C","mbtemp",12,24,"celsius",100),
    panel(9,"GPU fan, %","gpufan",0,32),panel(10,"GPU power, W","gpupower",12,32,"watt",None),
    panel(11,"Температура дисков, °C","disktemp",0,40,"celsius",100),panel(12,"Вентиляторы (все), RPM","fans",12,40,"rotrpm",None)]
d={"uid":"hw","title":"Железо машин","schemaVersion":39,"version":1,"refresh":"30s","time":{"from":"now-6h","to":"now"},"timezone":"browser","panels":ps,"tags":["hw"]}
open("dash/hw.json","w").write(json.dumps(d,ensure_ascii=False))
