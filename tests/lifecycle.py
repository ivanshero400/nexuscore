"""Public HTTP test for independent staging, scoped discovery, ticks and project quotas."""
import argparse
import concurrent.futures
from local_client import Api, Project, admin_key

def main(base):
    token=admin_key()
    root=Api(base,token)
    parent=Project(base,token,"lifecycle")
    data={"resources":[{"name":"orders","fields":[{"name":"label","type":"text","required":True},{"name":"memo","type":"text","private":True}]}],
          "triggers":{"notify":{"resource":"orders","on":["create"],"channel":"notifications"}},
          "schedules":{"rollup":{"every_seconds":86400,"channel":"reports","payload":{"report":"daily"}}}}
    parent.provision(data)
    reader=parent.issue("reader")
    projection=reader.call("GET",parent.path+"/schema?resource=orders&fields=label")
    assert [f["name"] for f in projection["spec"]["resources"][0]["fields"]]==["label"]
    reader.call("GET",parent.path+"/schema?resource=orders&fields=memo",expect=(400,))
    schedule=parent.issue("scheduler")
    def tick(_):
        worker=Api(base,schedule.token)
        try: return worker.call("POST",parent.path+"/schedules/tick",{})["queued"]
        finally: worker.close()
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(map(len,pool.map(tick,range(3))))==[0,0,1]
    worker=parent.issue("queue:reports")
    assert worker.call("POST",parent.path+"/jobs/claim",{"channel":"reports"})["job"]["payload"]=={"report":"daily"}
    source={"label":"local"}
    for _ in range(2):
        parent.editor.call("POST",parent.data("orders"),source,headers={"Idempotency-Key":"one"})
    notifications=parent.issue("queue:notifications")
    assert notifications.call("POST",parent.path+"/jobs/claim",{"channel":"notifications"})["job"]["payload"]["action"]=="create"
    assert notifications.call("POST",parent.path+"/jobs/claim",{"channel":"notifications"})=={"job":None}
    staging=root.call("POST",parent.path+"/environments",{"environment":"staging"})
    sp="/v1/projects/"+staging["id"]
    stage=Api(base,staging["key"])
    assert stage.call("GET",sp+"/schema")["release_target"]=="staging"
    assert stage.call("GET",sp+"/schema")["spec"]["resources"]==[]
    parent.editor.call("GET",sp+"/schema",expect=(403,))
    assert len(root.call("GET",parent.path+"/environments"))==2
    assert parent.editor.call("GET",parent.path+"/metrics")["requests_since_start"]>0
    root.call("PATCH",sp,{"rate_limit_per_minute":1})
    stage.call("GET",sp+"/schema",expect=(429,))
    for path in [sp,parent.path]: root.call("PATCH",path,{"status":"archived"})
    print("PASS resource projections, queue triggers, concurrent scheduler, environment isolation, metrics and quotas")
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--base",default="http://127.0.0.1:8080");main(p.parse_args().base)
