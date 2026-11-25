import asyncio, json, os
from datetime import UTC, datetime, timedelta
from uuid import UUID
from app.runtime_store import get_runtime_store
from app.product_intake import product_intake_service
from app.audience_intelligence_service import audience_intelligence_service
from app.distribution_control_plane_service import distribution_control_plane_service
from app.customer_telegram_rollout import _generate_exact_play
from app.action_drafting import distribution_action_drafting_service
from app.distribution_types import DistributionPlatform, DistributionActionStatus
from app.telegram_opportunity_preflight import telegram_opportunity_preflight_service
from app.database_advisory_lock import postgres_session_advisory_lock
from app.autonomous_controlled_growth import AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY
P=UUID('52d7e59e-5ac5-4363-b829-c93e33e48272')
J=UUID('124cdd70-49b0-48b3-aee0-a037dda4bcd0')
T='https://t.me/bizarreclubmsk/8707'
diagnostic=[]
async def run():
    assert os.environ.get('PARTIZAN_RELEASE_SHA')=='f439aafccd3d75a5789f706f717b6094f411699a'
    s=get_runtime_store()
    before=s.get('customer_acquisition_projects',str(J))
    mandate=s.get('growth_mandate',str(P))
    assert str(before.get('product_id'))==str(P)
    assert (before.get('channel_preferences') or {}).get('TELEGRAM') in ('OFF','RESEARCH_ONLY')
    assert not mandate or mandate.get('status')!='ACTIVE'
    product=product_intake_service.get_product(P)
    dist=audience_intelligence_service.get(P)
    global T
    expected={'bizarreclubmsk':'https://t.me/bizarreclubmsk/8707','a_sfera':'https://t.me/a_sfera/2147'}
    usable=[]
    for o in dist.opportunities:
        h=str(o.metadata.get('handle','')).casefold()
        if h not in expected: continue
        m=o.metadata
        diagnostic.append({'handle':h,'target':m.get('action_target_url'),'reason':m.get('community_only_reason'),'research_url':m.get('research_latest_post_url'),'excerpt_chars':len(m.get('research_latest_post_excerpt') or ''),'checked_at':m.get('source_checked_at'),'published_at':m.get('research_latest_post_published_at'),'caps':m.get('surface_capabilities'),'mode':m.get('action_target_mode'),'specific':m.get('action_target_specific'),'now':datetime.now(UTC).isoformat(),'recent_messages':[{'id':x.get('message_id'),'chars':len(x.get('text') or ''),'media':x.get('media_present')} for x in m.get('recent_context',[])]})
        if m.get('action_target_url')==expected[h]: usable.append(o)
    assert usable, 'NO_USABLE_SAVED_TARGET'
    opp=usable[0]
    T=expected[str(opp.metadata['handle']).casefold()]
    at=datetime.fromisoformat(opp.metadata['research_last_native_checked_at'])
    assert timedelta(0)<=datetime.now(UTC)-at<=timedelta(hours=2)
    pre=await telegram_opportunity_preflight_service.check_target(J,T,'CHANNEL_COMMENT')
    assert pre.status=='READY', 'PUBLISHER_NOT_READY'
    identities=[i for i in distribution_control_plane_service.list_identities(DistributionPlatform.TELEGRAM) if str(i.profile_config.get('customer_project_id'))==str(J) and i.status.value=='ACTIVE']
    assert len(identities)==1, 'IDENTITY_NOT_UNIQUE'
    with postgres_session_advisory_lock(AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY) as acquired:
        assert acquired
        play=_generate_exact_play(product,dist,identities[0],opp)
        plan=await distribution_action_drafting_service.auto_prepare(product=product,play=play,project_id=J)
        assert plan.action.status==DistributionActionStatus.PREPARED
        assert str(plan.action.target_url)==T
        report={'status':'DRAFT_PREPARED','target_url':T,'action_id':str(plan.action.id),'action_status':plan.action.status.value,'content_text':plan.action.content_text,'creative_plan':plan.action.content_payload.get('creative_plan'),'release_sha':os.environ.get('PARTIZAN_RELEASE_SHA'),'published':False,'joins':0,'target_diagnostics':diagnostic}
    assert s.get('customer_acquisition_projects',str(J)).get('channel_preferences')==before.get('channel_preferences')
    assert s.get('growth_mandate',str(P))==mandate
    print(json.dumps(report,ensure_ascii=False,default=str))
try:
    asyncio.run(run())
except Exception as e:
    print(json.dumps({'status':'DRAFT_BLOCKED','error_type':type(e).__name__,'error_code':str(e) if str(e).isupper() else 'DETAIL_WITHHELD','target_diagnostics':diagnostic}))
