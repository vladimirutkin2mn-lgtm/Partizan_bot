"""Refresh one confirmed peer and prepare/reuse one exact reviewable comment. No sends."""
import asyncio,hashlib,json,os
from datetime import UTC,datetime
from uuid import UUID
from app.runtime_store import get_runtime_store
from app.telegram_community_registry import TelegramCommunityRegistry
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.product_intake import product_intake_service
from app.icp_service import icp_service
from app.audience_intelligence_service import audience_intelligence_service as audience
from app.distribution_execution_service import distribution_execution_service as execution
from app.distribution_control_plane_service import distribution_control_plane_service as control
from app.telegram_opportunity_preflight import telegram_opportunity_preflight_service
from app.autonomous_opportunity_refresh import autonomous_opportunity_refresh_service as refresh
from app.customer_telegram_rollout import _generate_exact_play
from app.action_drafting import distribution_action_drafting_service as drafting
from app.distribution_types import DistributionPlatform
from app.database_advisory_lock import postgres_session_advisory_lock
from app.autonomous_controlled_growth import AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY
P=UUID('52d7e59e-5ac5-4363-b829-c93e33e48272')
J=UUID('124cdd70-49b0-48b3-aee0-a037dda4bcd0')
RELEASE='570568af50034f1902ae6d5576ce48448aed61b9'
def digest(x):return hashlib.sha256(json.dumps(x,sort_keys=True,default=str).encode()).hexdigest()
async def run(r):
    assert os.environ.get('PARTIZAN_RELEASE_SHA')==RELEASE,'RELEASE_MISMATCH'
    s=get_runtime_store();project=s.get('customer_acquisition_projects',str(J));mandate=s.get('growth_mandate',str(P))
    assert str(project.get('product_id'))==str(P),'WRONG_PRODUCT'
    assert (project.get('channel_preferences') or {}).get('TELEGRAM') in ('OFF','RESEARCH_ONLY'),'CHANNEL_MODE_CHANGED'
    assert (mandate or {}).get('status')!='ACTIVE','MANDATE_ACTIVE'
    before={str(e.id):digest([e.model_dump(mode='json'),execution.get_action(e.action_id).model_dump(mode='json')]) for e in execution.list_experiments(P) if e.action_id}
    registry=TelegramCommunityRegistry(s)
    rows=[row for row in registry.list_for_product(P) if str(registry.hydrate_metadata(row).get('handle') or '').casefold()=='a_sfera']
    assert len(rows)==1 and registry.hydrate_metadata(rows[0]).get('audience_decision')=='CONFIRMED','AUDIENCE_NOT_CONFIRMED'
    adapter=CommunityFirstTelegramDiscoveryAdapter(store=s)
    class OnePeer:
        def list_for_product(self,p):
            assert p==P
            return rows
        def __getattr__(self,n):return getattr(registry,n)
    adapter._registry=OnePeer();native=adapter._research_connector
    class Latest:
        async def inspect_latest_known(self,handles):
            assert handles==['a_sfera'],'WRONG_SCOPE'
            r['native_reads']+=1
            return await native.inspect_latest_known(handles)
        async def inspect_known(self,*args):raise RuntimeError('AUDIENCE_CONTEXT_READ_FORBIDDEN')
        async def discover(self,*args,**kwargs):raise RuntimeError('NEW_DISCOVERY_FORBIDDEN')
    adapter._research_connector=Latest()
    async def no_audience(**kwargs):raise RuntimeError('AUDIENCE_REASSESSMENT_FORBIDDEN')
    adapter._semantic_fit.evaluate=no_audience
    product=product_intake_service.get_product(P)
    await adapter.refresh_registered(product,icp_service.get(P).icps)
    dist=audience.get(P)
    matches=[o for o in dist.opportunities if str(o.metadata.get('handle') or '').casefold()=='a_sfera']
    assert len(matches)==1,'OPPORTUNITY_NOT_UNIQUE'
    opp=matches[0];target=opp.metadata.get('action_target_url')
    assert target and target==opp.metadata.get('research_latest_post_url') and target.startswith('https://t.me/a_sfera/'),'LATEST_TARGET_UNAVAILABLE'
    r['target']=target;r['post_excerpt']=(opp.metadata.get('research_latest_post_excerpt') or '')[:1400]
    pre=await telegram_opportunity_preflight_service.check_target(J,target,'CHANNEL_COMMENT')
    r['preflight']=pre.public_dict()
    assert pre.status=='READY','COMMENTS_NOT_READY'
    await refresh._apply_comment_preflight_to_distribution(J,dist.model_copy(update={'opportunities':[opp],'opportunity_count':1}),{refresh._preflight_key(target,'CHANNEL_COMMENT'):pre})
    dist=audience.get(P);opp=next(o for o in dist.opportunities if o.id==opp.id)
    identities=[i for i in control.list_identities(DistributionPlatform.TELEGRAM) if str(i.profile_config.get('customer_project_id'))==str(J) and i.status.value=='ACTIVE']
    assert len(identities)==1,'IDENTITY_NOT_UNIQUE'
    with postgres_session_advisory_lock(AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY) as acquired:
        assert acquired,'WORKER_BUSY'
        existing=[]
        for e in execution.list_experiments(P):
            if not e.action_id:continue
            a=execution.get_action(e.action_id)
            if str(a.target_url)==target and a.distribution_identity_id==identities[0].id:
                existing.append(a)
        if existing:
            assert len(existing)==1 and existing[0].status.value in {'PREPARED','APPROVED'},'TARGET_REQUIRES_RECONCILIATION'
            action=existing[0];r['draft_reused']=True
        else:
            play=_generate_exact_play(product,dist,identities[0],opp)
            r['writer_calls']=1
            plan=await drafting.auto_prepare(product=product,play=play,project_id=J)
            action=plan.action;r['draft_reused']=False
        assert str(action.target_url)==target,'DRAFT_TARGET_MISMATCH'
        r['draft']={'action_id':str(action.id),'status':action.status.value,'target':str(action.target_url),'content_text':action.content_text,'creative_plan':action.content_payload.get('creative_plan')}
    after={str(e.id):digest([e.model_dump(mode='json'),execution.get_action(e.action_id).model_dump(mode='json')]) for e in execution.list_experiments(P) if e.action_id}
    r['old_history_unchanged']=all(after.get(k)==v for k,v in before.items())
    r['channel_unchanged']=project.get('channel_preferences')==s.get('customer_acquisition_projects',str(J)).get('channel_preferences')
    r['mandate_unchanged']=mandate==s.get('growth_mandate',str(P))
    assert r['old_history_unchanged'] and r['channel_unchanged'] and r['mandate_unchanged'],'PRESERVATION_FAILED'
    r['status']='READY_FOR_USER_REVIEW'
r={'started_at':datetime.now(UTC).isoformat(),'release':RELEASE,'writer_calls':0,'native_reads':0,'audience_calls':0,'publishes':0,'joins':0}
try:asyncio.run(asyncio.wait_for(run(r),timeout=180))
except Exception as e:r.update(status='STOPPED',error_type=type(e).__name__,error_code=str(e) if str(e).isupper() else 'DETAIL_WITHHELD')
r['finished_at']=datetime.now(UTC).isoformat();print(json.dumps(r,ensure_ascii=False,default=str))
