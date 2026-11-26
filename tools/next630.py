"""Read only: saved draft customer DTO and closed semantic diagnostics."""
import json,os
from uuid import UUID
from datetime import UTC,datetime
from app.runtime_store import get_runtime_store
from app.customer_channel_routes import _community_actions
from app.customer_account import CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE
from app.distribution_execution_service import distribution_execution_service
P=UUID('52d7e59e-5ac5-4363-b829-c93e33e48272')
J=UUID('124cdd70-49b0-48b3-aee0-a037dda4bcd0')
A=UUID('35111ef4-a454-4225-9f69-292d36f3550a')
r={'status':'READ_STOPPED','started_at':datetime.now(UTC).isoformat()}
try:
    assert os.environ.get('PARTIZAN_RELEASE_SHA')=='6e8f830b90ab7b1351b260ce1b78eab04ff00d2e','RELEASE_MISMATCH'
    s=get_runtime_store()
    p=s.get('customer_acquisition_projects',str(J));m=s.get('growth_mandate',str(P))
    assert str(p.get('product_id'))==str(P),'WRONG_PRODUCT'
    access=s.get(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,f"{p['customer_account_id']}:{J}")
    actions=_community_actions(J,access['customer_token'])
    matches=[a for a in actions if a.action_id==A]
    assert len(matches)==1,'DRAFT_MISSING_FROM_CUSTOMER_DTO'
    a=matches[0]
    r['customer_draft']={k:getattr(a,k) for k in ['action_id','experiment_id','action_status','experiment_status','target_url','content_text']}
    r['safe_semantic_errors']=[{k:row.get(k) for k in ['handle','checked_at','status','error_category','error_phase','retryable','http_status']} for row in s.list_namespace('telegram_audience_semantic_diagnostic_v1') if row.get('product_id')==str(P) and row.get('status')=='PROVIDER_ERROR']
    plan=distribution_execution_service.get_plan(A)
    r['writer_provenance']={k:v for k,v in plan.action.content_payload.items() if k in ['writer_version','telegram_writer_version','generation_model','voice_profile_version_id','voice_profile_content_hash','creative_plan']}
    r['channel_settings_unchanged']=p.get('channel_preferences')==s.get('customer_acquisition_projects',str(J)).get('channel_preferences')
    r['mandate_unchanged']=m==s.get('growth_mandate',str(P))
    r['status']='REGISTRY_AND_DRAFT_VERIFIED'
except Exception as e:
    r.update(error_type=type(e).__name__,error_code=str(e) if str(e).isupper() else 'DETAIL_WITHHELD')
r['finished_at']=datetime.now(UTC).isoformat()
print(json.dumps(r,ensure_ascii=False,default=str))
