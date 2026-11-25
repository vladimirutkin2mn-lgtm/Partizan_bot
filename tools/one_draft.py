import asyncio, json, os
from datetime import UTC, datetime, timedelta
from uuid import UUID
from app.config import get_settings
from app.runtime_store import get_runtime_store
from app.product_intake import product_intake_service
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.icp_service import icp_service
from app.platform_discovery import PlatformCandidate
from app.telegram_saved_target_bridge import sync_verified_telegram_opportunity
from app.audience_intelligence_service import audience_intelligence_service
from app.distribution_control_plane_service import distribution_control_plane_service
from app.customer_telegram_rollout import _generate_exact_play
from app.autonomous_opportunity_refresh import autonomous_opportunity_refresh_service as refresh
from app.action_drafting import distribution_action_drafting_service
from app.distribution_types import DistributionPlatform, DistributionActionStatus, OpportunityKind
from app.telegram_opportunity_preflight import telegram_opportunity_preflight_service
from app.database_advisory_lock import postgres_session_advisory_lock
from app.autonomous_controlled_growth import AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY
P=UUID('52d7e59e-5ac5-4363-b829-c93e33e48272')
J=UUID('124cdd70-49b0-48b3-aee0-a037dda4bcd0')
T='https://t.me/bizarreclubmsk/8707'
diagnostic=[]
phase="START"
play_blockers=[]
async def run():
    global T, phase, play_blockers
    assert os.environ.get('PARTIZAN_RELEASE_SHA')=='f439aafccd3d75a5789f706f717b6094f411699a'
    s=get_runtime_store()
    before=s.get('customer_acquisition_projects',str(J))
    mandate=s.get('growth_mandate',str(P))
    assert str(before.get('product_id'))==str(P)
    assert (before.get('channel_preferences') or {}).get('TELEGRAM') in ('OFF','RESEARCH_ONLY')
    assert not mandate or mandate.get('status')!='ACTIVE'
    product=product_intake_service.get_product(P)
    adapter=CommunityFirstTelegramDiscoveryAdapter(store=s)
    adapter._product_id=P
    req=adapter.build_requests(product,icp_service.get(P).icps[0])[0]
    rows=[r for r in adapter._registry.list_for_product(P) if str(adapter._registry.hydrate_metadata(r).get('handle','')).casefold()=='bizarreclubmsk']
    assert len(rows)==1, 'REGISTRY_ROW_NOT_UNIQUE'
    metadata=adapter._registry.hydrate_metadata(rows[0])
    assert metadata.get('audience_decision')=='CONFIRMED', 'AUDIENCE_NOT_CONFIRMED'
    results=await adapter._research_connector.inspect_latest_known(['bizarreclubmsk'])
    assert len(results)==1 and results[0].status=='VERIFIED', 'NATIVE_INSPECTION_FAILED'
    snapshot=results[0].snapshot
    metadata.update(adapter._native_metadata(req,snapshot))
    metadata.update(registry_refresh_attempted=True,registry_refresh_status='VERIFIED',community_fit_pass=True)
    candidate=PlatformCandidate(platform=DistributionPlatform.TELEGRAM,kind=OpportunityKind(rows[0]['kind']),canonical_key=rows[0]['canonical_key'],title=snapshot.title,url=snapshot.url,metadata=metadata,hits=[])
    adapter._remember_community(candidate)
    sync=sync_verified_telegram_opportunity(s,P,candidate,now=datetime.now(UTC))
    assert sync.get('action_target_url')==T, 'FRESH_TARGET_SYNC_FAILED'
    dist=audience_intelligence_service.get(P)
    expected={'bizarreclubmsk':'https://t.me/bizarreclubmsk/8707','a_sfera':'https://t.me/a_sfera/2147'}
    usable=[]
    for o in dist.opportunities:
        h=str(o.metadata.get('handle','')).casefold()
        if h not in expected: continue
        m=o.metadata
        diagnostic.append({'handle':h,'target':m.get('action_target_url'),'reason':m.get('community_only_reason'),'research_url':m.get('research_latest_post_url'),'excerpt_chars':len(m.get('research_latest_post_excerpt') or ''),'checked_at':m.get('source_checked_at'),'published_at':m.get('research_latest_post_published_at'),'caps':m.get('surface_capabilities'),'mode':m.get('action_target_mode'),'specific':m.get('action_target_specific'),'now':datetime.now(UTC).isoformat(),'recent_messages':[{'id':x.get('message_id'),'chars':len(x.get('text') or ''),'media':x.get('media_present')} for x in m.get('recent_context',[])]})
        if h=='bizarreclubmsk' and m.get('action_target_url')==expected[h]: usable.append(o)
    assert usable, 'NO_USABLE_SAVED_TARGET'
    opp=usable[0]
    T=expected[str(opp.metadata['handle']).casefold()]
    at=datetime.fromisoformat(opp.metadata['research_last_native_checked_at'])
    assert timedelta(0)<=datetime.now(UTC)-at<=timedelta(hours=2)
    pre=await telegram_opportunity_preflight_service.check_target(J,T,'CHANNEL_COMMENT')
    assert pre.status=='READY', 'PUBLISHER_NOT_READY'
    await refresh._apply_comment_preflight_to_distribution(J, dist.model_copy(update={'opportunities':[opp],'opportunity_count':1}), {refresh._preflight_key(T,'CHANNEL_COMMENT'):pre})
    dist=audience_intelligence_service.get(P)
    opp=next(o for o in dist.opportunities if o.id==opp.id)
    identities=[i for i in distribution_control_plane_service.list_identities(DistributionPlatform.TELEGRAM) if str(i.profile_config.get('customer_project_id'))==str(J) and i.status.value=='ACTIVE']
    assert len(identities)==1, 'IDENTITY_NOT_UNIQUE'
    with postgres_session_advisory_lock(AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY) as acquired:
        assert acquired
        phase="PLAN"
        play=_generate_exact_play(product,dist,identities[0],opp)
        phase="DRAFT"
        assert not get_settings().persisted_voice_writer_enabled, 'PERSISTED_VOICE_ENABLED'
        compose=distribution_action_drafting_service._composer.compose
        async def server_owned_provenance(**kwargs):
            draft=await compose(**kwargs)
            diagnostic.append({'model_voice_id_present':draft.voice_profile_version_id is not None,'model_voice_hash_length':len(draft.voice_profile_content_hash or ''),'persisted_voice_enabled':False})
            return draft.model_copy(update={'voice_profile_version_id':None,'voice_profile_content_hash':None})
        distribution_action_drafting_service._composer.compose=server_owned_provenance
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
    print(json.dumps({'status':'DRAFT_BLOCKED','error_type':type(e).__name__,'error_code':str(e) if str(e).isupper() else 'DETAIL_WITHHELD','target_diagnostics':diagnostic,'phase':phase,'known_error':str(e) if str(e).startswith(('Exact Telegram COMMENT play is not READY:', 'Telegram ActionTarget ', 'Telegram target already has a prepared', 'VOICE_', 'TELEGRAM_')) else None}))
