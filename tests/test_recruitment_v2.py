from tests.test_recruitment_flow import company, data, PUBLIC, PDF, apply, bearer, token_for
from tests.leave_helpers import make_employee, make_user, seed_types
from app.recruitment.records import Interview, Submission, Application
from app.recruitment.common import now
from app.recruitment.models import RecruitmentMember
from app.models.leave import LeaveApplication, STATUS_APPROVED, LeaveType
from app.models.user import AdminUser
from urllib.parse import urlsplit, parse_qs
from datetime import timedelta
import json
from app.recruitment.operations import maintain
from app.recruitment.records import Activity, Document, Dispatch
from app.recruitment.schemas import OpeningValues, RequestValues
from tests.test_recruitment_extended import settings
from tests.test_recruitment_flow import complete_interviews

def test_links(company,client,db_session,monkeypatch):
    base, hr, mh, path, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    for i, name in enumerate(('LINKEDIN','NAUKRI','untrusted')):
        if i<2:
            link=data(client.post(path+'/share',json=dict(channel=name,action='LINK')))
            assert link['confirmed']=='LINK_ONLY'
            key=parse_qs(urlsplit(link['share_url']).query)['source'][0]
        else:
            key='LINKEDIN'
        payload=dict(consent=True,key=f'source-link-check-{i}',version=1,notice=1,source=key,
          first_touch=dict(campaign="July",referrer="https://jobs.example.invalid/open?token=private"),
          last_touch=dict(source=key,campaign="August"),
          person=dict(name='Candidate',email=f'test{i}@example.invalid',mobile='987654321'+str(i)))
        result=data(client.post(PUBLIC+'/qa-engineer/apply',data={'payload':json.dumps(payload)},files={'resume':PDF}))
        assert result['reference']
        event=db_session.query(Submission).order_by(Submission.id.desc()).first()
        assert event.channel=='CAREERS' and event.source==(name+' (shared link)' if i<2 else 'Unverified link')
        assert db_session.get(Application,event.application_id).first_source=="Careers"
        tracking=json.loads(event.payload)["extra"]
        assert tracking["first_touch"]["referrer"]=="jobs.example.invalid"
        assert tracking["first_touch"]["campaign"]=="July" and "private" not in event.payload
        assert tracking["last_touch"]["source"]==event.source

def test_leave_override_and_peer_visibility(company,client,db_session,monkeypatch):
    base, hr, mh, path, _, _, manager = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    for stage in ('SCREENING','SHORTLISTED','INTERVIEW'):
        a=data(client.get(base+'/applications'))[0]
        root=base+'/applications/'+str(a['id'])
        data(client.post(root+'/move',json=dict(stage=stage,version=a['version'])))
    db=db_session
    seed_types(db)
    e=make_employee(db,'B0099','Peer')
    e.department_id=db.get(AdminUser,manager).employee.department_id
    u=make_user(db,'second_interviewer',e)
    db.flush()
    db.add(RecruitmentMember(tenant_id=int(base.split('/')[-1]),user_id=u.id,role='INTERVIEWER'))
    day=(now()+timedelta(days=3)).replace(hour=8,minute=0)
    db.add(LeaveApplication(employee_id=e.id,leave_type_id=db.query(LeaveType).first().id,from_date=day.date(),to_date=day.date(),days=1,status=STATUS_APPROVED))
    db.commit()
    peer=bearer(token_for(client,u.username))
    meeting=dict(title='Peer round',starts_at=day.isoformat(),minutes=40,mode='OFFICE',location='HQ',interviewers=[manager,u.id])
    blocked=client.post(root+'/interviews',json=meeting)
    assert blocked.status_code==409 and 'leave' in blocked.text.lower()
    data(client.post(root+'/interviews',json=dict(meeting,override='Both interviewers confirmed availability')))
    row=db.query(Interview).one()
    row.starts_at,row.ends_at=now()-timedelta(hours=2),now()-timedelta(hours=1)
    db.commit()
    target=base+'/interviews/'+str(row.id)
    data(client.post(target,json=dict(version=row.version,action='DONE')))
    def see(who):
        return data(client.get(base+'/interviews?mine=true',headers=who))[0]
    tenant = int(base.split("/")[-1])
    done = db.query(Activity).filter_by(kind="interview", action="DONE").one()
    reminders = db.query(Activity).filter(Activity.action.like("FEEDBACK_REMINDER%"))
    maintain(db,tenant)
    assert not reminders.count()
    done.created_at = now() - timedelta(hours=24,seconds=5)
    db.commit()
    maintain(db,tenant)
    maintain(db,tenant)
    assert reminders.count()==2
    score=dict(ratings={k:4 for k in see(mh)['criteria']},comments='Confidential score',recommendation='Yes')
    data(client.post(target+'/feedback',json=score,headers=mh))
    before=see(peer)
    assert len(before['scores'])==2 and all(s['feedback'] is None for s in before['scores'])
    assert not set(before) & {'salary','offer','ctc','email','phone'}
    data(client.post(target+'/feedback',json=dict(score,comments='My opinion'),headers=peer))
    assert all(s['feedback'] for s in see(peer)['scores'])

def test_headcount_reapproval(company, client, db_session):
    base, hr, manager, path, *_ = company
    job = data(client.get(path))
    request = base + f"/requests/{job['request_id']}"
    def action(step, headers, **values):
        version = data(client.get(request))["version"]
        return data(client.post(request+"/"+step, headers=headers, json=dict(version=version, **values)))
    def edit(count):
        pub = data(client.get(path+"/publication"))
        values = {k:job[k] for k in OpeningValues.model_fields}
        return client.put(path+"/version", headers=hr, json=dict(values,revision=pub["revision"],target_count=count))
    assert edit(3).status_code==409
    amendment = dict(action="AMEND", reason="Additional positions", headcount=3, annual_budget=3000)
    for decision in ("REJECTED", "APPROVED"):
        draft = action("action",manager,**amendment)
        assert draft["approved_revision"]==1
        action("submit", manager)
        assert edit(3).status_code==409
        row = action("decision", {}, decision=decision,reason="Budget reviewed")
        assert row["status"]=="APPROVED"
        assert row["headcount"]==(2 if decision=="REJECTED" else 3)
    assert row["revision"]==3
    rejected = [step for step in row["approvals"] if step["decision"] == "REJECTED"]
    assert len(rejected) == 1 and rejected[0]["revision"] == 2
    assert rejected[0]["reason"] == "Budget reviewed" and rejected[0]["decided_at"]
    data(edit(3))
    for key in ("SUBMIT","APPROVE"):
        pub = data(client.get(path+"/publication"))
        assert pub["proposed_count"]==3 and data(client.get(path))["target_count"]==1
        data(client.post(path+"/lifecycle",headers=hr if key=="SUBMIT" else {},
                         json=dict(revision=pub["revision"],action=key)))
    assert data(client.get(path))["target_count"]==3
    assert data(client.get(request))["allocated_count"]==3


def test_terminal_states(company,client):
    from tests.test_recruitment import opening_values
    base,hr,manager,path,*_=company
    req=base+"/requests/"+str(data(client.get(path))["request_id"])
    source=data(client.get(req))
    draft=data(client.post(base+"/requests",headers=manager,
                          json={k:source[k] for k in RequestValues.model_fields}),201)
    url=base+"/requests/"+str(draft["id"])
    cancelled=data(client.post(url+"/action",headers=manager,
        json=dict(version=draft["version"],action="CANCEL",reason="Duplicate")))
    assert cancelled["status"]=="CANCELLED"
    reopen=dict(version=cancelled["version"],action="REOPEN",reason="New information")
    assert client.post(url+"/action",headers=hr,json=reopen).status_code==403
    assert data(client.post(url+"/action",json=reopen))["status"]=="RETURNED"
    job=data(client.post(base+"/openings",headers=hr,
        json=dict(opening_values(source),slug="second",salary_max=600)),201)
    second=base+"/openings/"+str(job["id"])
    def move(action,headers):
        revision=data(client.get(second+"/publication"))["revision"]
        return client.post(second+"/lifecycle",headers=headers,json=dict(revision=revision,action=action,reason="Test"))
    data(move("SUBMIT",hr))
    data(move("REJECT",{}))
    assert data(client.get(second))["status"]=="REJECTED"
    assert move("SUBMIT",hr).status_code==409 and move("REOPEN",hr).status_code==403
    data(move("REOPEN",{}))
    data(move("CANCEL",hr))
    assert data(client.get(second))["status"]=="CANCELLED"


def test_storage_and_retention(company,client,db_session,monkeypatch,tmp_path):
    from app.recruitment.storage import erase_documents
    from app.core.config import settings as config
    from app.recruitment.records import Candidate
    db = db_session
    base=company[0]
    monkeypatch.setattr(config,"RECRUITMENT_PRIVATE_ROOT",str(tmp_path))
    monkeypatch.setattr("app.recruitment.files.scan",lambda _: "CLEAN")
    apply(client)
    record=db.query(Document).one()
    path=tmp_path/"recruitment"/str(record.tenant_id)/record.storage_key
    assert record.content==b"" and not path.read_bytes().startswith(b"%PDF")
    assert client.get(base+"/files/"+str(record.id)).content==PDF[1]
    erase_documents(db, Document.id==record.id)
    db.rollback()
    assert path.exists()
    tid=record.tenant_id
    settings(client,base,retention_days=1)
    db.query(Application).one().active=False
    for model in (Application, Candidate, Submission):
        db.query(model).one().updated_at = now()-timedelta(days=5)
    db.commit()
    maintain(db,tid)
    assert not db.query(Document).count() and not path.exists()
    assert db.query(Candidate).one().erased


def test_frozen_offer_route(company,client,db_session,monkeypatch,seeded_admin):
    base,hr,mh,_,group,loc,_=company
    db=db_session
    monkeypatch.setattr("app.recruitment.files.scan",lambda _: "CLEAN")
    apply(client)
    complete_interviews(company,client,db)
    other=make_user(db,"second.hr",role="HR")
    db.flush()
    db.add(RecruitmentMember(tenant_id=int(base.split("/")[-1]),user_id=other.id,role="HR"))
    db.commit()
    approver=bearer(token_for(client,other.username))
    settings(client,base,offer_approvers=[other.id,seeded_admin.id],locale="en-GB",
             timezone="Europe/London",staff_email=False)
    app=data(client.get(base+"/applications"))[0]
    day=now().date().isoformat()
    data(client.post(base+"/applications/"+str(app["id"])+"/offers",headers=hr,
         json=dict(version=app["version"],pay_group_id=group,location_id=loc,annual_ctc=600,
                   profile={"monthly_salary":50},joining_date=day,expires_on=day)))
    def decide(action,headers):
        row=data(client.get(base+"/offers"))[0]
        return client.post(base+"/offers/"+str(row["id"]),headers=headers,json=dict(version=row["version"],action=action))
    data(decide("SUBMIT",hr))
    settings(client,base,offer_approvers=[])
    saved = data(client.get(base+"/settings"))
    restricted = dict(saved["config"], offer_users=[])
    assert client.put(base+"/settings", json=dict(active=True, version=saved["version"],
                      config=restricted)).status_code == 409
    assert decide("APPROVE",{}).status_code==403
    data(decide("APPROVE",approver))
    after=data(client.get(base+"/offers"))[0]
    assert after["status"]=="PENDING" and not after["has_pdf"]
    data(decide("APPROVE",{}))
    from app.models.pay_group import PayGroup
    from pypdf import PdfReader
    from io import BytesIO
    approved = data(client.get(base+"/offers"))[0]
    letter = base + f"/offers/{approved['id']}/letter"
    original = client.get(letter).content
    assert approved["has_pdf"] and "Alpha" in PdfReader(BytesIO(original)).pages[0].extract_text()
    pay_group = db.get(PayGroup, group)
    pay_group.name = "Renamed group"
    line = dict(pay_group.definition["lines"][0], formula="MONTHLY_SALARY * 2")
    pay_group.definition = dict(pay_group.definition, lines=[line])
    pay_group.definition_version += 1
    db.commit()
    assert client.get(letter).content == original
    assert data(client.get(base+"/offers"))[0]["snapshot"] == approved["snapshot"]


def test_pending_review_receipt(company,client,db_session,monkeypatch):
    from app.recruitment.common import resolve_email
    from app.models.email import EmailMessage
    monkeypatch.setattr("app.recruitment.files.scan",lambda _: "CLEAN")
    apply(client)
    for _ in range(2):
        receipt=apply(client,key="second-application-for-review")
    assert db_session.query(Submission).filter_by(status="REVIEW").count()==1
    dispatch=db_session.query(Dispatch).filter_by(candidate_id=None).one()
    message=db_session.query(EmailMessage).filter_by(related_type="rec_dispatch",related_id=str(dispatch.id)).one()
    outgoing,_=resolve_email(db_session,message)
    assert receipt["reference"] in outgoing.text and outgoing.to_address=="test@example.invalid"



def test_expiry_and_reminder_boundaries(company, client, db_session, monkeypatch):
    import re
    from app.recruitment.common import utc
    from app.recruitment.records import Prejoin
    from tests.test_recruitment_flow import accept_offer, PORTAL

    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    db = db_session
    apply(client)
    complete_interviews(company, client, db)
    accept_offer(company, client)
    row = db.query(Prejoin).one()

    def body():
        return json.loads(db.query(Dispatch).order_by(Dispatch.id.desc()).first().payload)["body"]

    token = body().split("#")[1]
    data(client.post(PORTAL+"/otp", json={"token": token}))
    attempt = dict(token=token, code=re.search(r"\d{6}", body()).group())
    expiry = utc(row.otp_expires)
    with monkeypatch.context() as patch:
        patch.setattr("app.recruitment.prejoin.now", lambda: expiry)
        assert client.post(PORTAL+"/verify", json=attempt).status_code == 401
    session = data(client.post(PORTAL+"/verify", json=attempt))
    headers = {"X-Prejoin-Session": session["session"]}
    data(client.get(PORTAL+"/me", headers=headers))
    for deadline, endpoint in ((row.session_expires, "/me"), (row.expires_at, "/otp")):
        with monkeypatch.context() as patch:
            patch.setattr("app.recruitment.prejoin.now", lambda: utc(deadline))
            if endpoint == "/me":
                response = client.get(PORTAL+endpoint, headers=headers)
            else:
                from app.recruitment.prejoin import external
                from fastapi import HTTPException
                import pytest
                with pytest.raises(HTTPException) as invalid:
                    external(db, token, otp=True)
                assert invalid.value.status_code == 401
                continue
            assert response.status_code == 401

    tenant = int(company[0].split("/")[-1])
    for days, count in ((4, 0), (3, 1), (2, 1)):
        row.planned_date = now().date() + timedelta(days=days)
        db.commit()
        maintain(db, tenant)
        assert db.query(Activity).filter_by(action="JOIN_REMINDER").count() == count


def test_one_person_two_vacancies(company, client, db_session, monkeypatch):
    from tests.test_recruitment import opening_values
    from app.recruitment.records import Candidate
    base, hr, _, path, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    request_id = data(client.get(path))["request_id"]
    request = data(client.get(base + f"/requests/{request_id}"))
    new = dict(opening_values(request), visibility="PUBLIC", slug="qa-second", salary_max=600)
    job = data(client.post(base+"/openings", headers=hr, json=new), 201)
    second = base + f"/openings/{job['id']}"
    for action in ("SUBMIT", "APPROVE", "OPEN"):
        revision = data(client.get(second+"/publication"))["revision"]
        data(client.post(second+"/lifecycle", headers={} if action == "APPROVE" else hr,
                         json=dict(revision=revision, action=action)))
    payload = dict(consent=True, key="another-job-submission", version=1, notice=1,
                   person=dict(name="Test Candidate", email="test@example.invalid", mobile="9876543210"))
    data(client.post(PUBLIC+"/qa-second/apply", files={"resume": PDF}, data={"payload": json.dumps(payload)}))
    review = data(client.get(base+"/reviews"))[0]
    data(client.post(base + f"/reviews/{review['id']}", json=dict(decision="LINK",
         candidate_id=review["options"][0]["id"], reason="Verified contact")))
    cid = db_session.query(Candidate).one().id
    apps = db_session.query(Application).filter_by(candidate_id=cid).all()
    assert len(apps) == len({app.opening_id for app in apps}) == 2


def test_separate_careers_and_files(company, client, db_session, monkeypatch):
    from tests.test_recruitment import make_recruitment_org, provision, API
    base, hr, _, path, *_ = company
    monkeypatch.setattr("app.recruitment.files.scan", lambda _: "CLEAN")
    apply(client)
    file_id = db_session.query(Document).one().id
    dept, _, manager = make_recruitment_org(db_session, "B")
    admin = make_user(db_session, "beta.hr", role="HR")
    tenant = provision(db_session, "beta", dept, manager, admin)
    beta = f"{API}/{tenant.id}"
    auth = bearer(token_for(client, admin.username))
    config = dict(version=0, active=True, config=dict(privacy="Beta only", color="#995555"))
    data(client.put(beta+"/settings", json=config, headers=auth))
    a = data(client.get(PUBLIC))
    b = data(client.get(PUBLIC.replace("/alpha/", "/beta/")))
    assert a["company"] == "Alpha" and len(a["items"]) == 1
    assert b["company"] == "Beta" and b["privacy"] == "Beta only" and not b["items"]
    assert a["color"] != b["color"]
    for resource in (path+"/publication", base+"/reports?export=true", base+f"/files/{file_id}",
                     beta+f"/files/{file_id}", beta+path[len(base):]+"/publication"):
        assert client.get(resource, headers=auth).status_code in (403, 404)
