"""One confirmed community through deployed refresh, no model calls or sends."""
import asyncio, hashlib, json, os
from uuid import UUID
from datetime import UTC, datetime
from app.runtime_store import get_runtime_store
from app.telegram_community_registry import TelegramCommunityRegistry
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.product_intake import product_intake_service
from app.icp_service import icp_service
from app.distribution_execution_service import distribution_execution_service
from app.telegram_opportunity_preflight import telegram_opportunity_preflight_service
P=UUID('52d7e59e-5ac5-4363-b829-c93e33e48272')
J=UUID('124cdd70-49b0-48b3-aee0-a037dda4bcd0')
RELEASE='6e8f830b90ab7b1351b260ce1b78eab04ff00d2e'
IDS=['c8def453-6c93-4be2-b3cc-e8dccff563cc','d2d01459-004c-4aec-8bfb-83ca41618194']
ICP={'ecd648e8-f107-4451-a8cd-ff146bc5880a','50d72bdf-49c0-409c-8584-3a7f2e47f375'}
def digest(o):
    return hashlib.sha256(json.dumps(o,sort_keys=True,default=str).encode()).hexdigest()
async def run(r):
    assert os.environ.get('PARTIZAN_RELEASE_SHA')==RELEASE, 'RELEASE_MISMATCH'
    s=get_runtime_store()
    project=s.get('customer_acquisition_projects',str(J))
    mandate=s.get('growth_mandate',str(P))
    def history():
        ex=distribution_execution_service.list_experiments(P)
        return {'experiments':digest([e.model_dump(mode='json') for e in ex]),'actions':digest([distribution_execution_service.get_action(e.action_id).model_dump(mode='json') for e in ex if e.action_id]),'action_count':sum(e.action_id is not None for e in ex)}
    def cards():
        raw=s.get('audience_distribution_map',str(P)) or {}
        return [o for o in raw.get('opportunities',[]) if str((o.get('metadata') or {}).get('handle','')).casefold()=='a_sfera']
    before=cards()
    r['before']=[{'id':o['id'],'icp':o['icp_id'],'target':o['metadata'].get('action_target_url')} for o in before]
    old_alias=s.get('audience_distribution_opportunity',IDS[1])
    h=history()
    registry=TelegramCommunityRegistry(s)
    rows=[x for x in registry.list_for_product(P) if registry.hydrate_metadata(x).get('handle')=='a_sfera']
    assert len(rows)==1 and registry.hydrate_metadata(rows[0]).get('audience_decision')=='CONFIRMED', 'AUDIENCE_NOT_CONFIRMED'
    a=CommunityFirstTelegramDiscoveryAdapter(store=s)
    class ScopedRegistry:
        def list_for_product(self, product):
            assert product==P
            return rows
        def __getattr__(self, name):
            return getattr(registry,name)
    a._registry=ScopedRegistry()
    research=a._research_connector
    class Research:
        async def inspect_latest_known(self,handles):
            assert handles==['a_sfera'], 'WRONG_SCOPE'
            r['read_mode']='LATEST_1'
            result=await research.inspect_latest_known(handles)
            r['native_statuses']=[x.status for x in result]
            return result
        async def inspect_known(self,*args):
            raise RuntimeError('AUDIENCE_CONTEXT_READ_FORBIDDEN')
        async def discover(self,*args,**kw):
            raise RuntimeError('NEW_PEER_SEARCH_FORBIDDEN')
    a._research_connector=Research()
    async def no_model(**kw):
        raise RuntimeError('AUDIENCE_REEVALUATION_FORBIDDEN')
    a._semantic_fit.evaluate=no_model
    await a.refresh_registered(product_intake_service.get_product(P),icp_service.get(P).icps)
    after=cards()
    assert len(after)==1, 'DUPLICATE_REMAINS'
    o=after[0];m=o['metadata']
    assert ICP<=set(m.get('matched_icp_ids',[])), 'ICP_MATCH_LOST'
    r['after']={'id':o['id'],'matched_icp_ids':m['matched_icp_ids'],'merged_opportunity_ids':m.get('merged_opportunity_ids'),'target':m.get('action_target_url'),'research_url':m.get('research_latest_post_url'),'checked_at':m.get('source_checked_at')}
    assert m.get('action_target_url') and m['action_target_url']==m.get('research_latest_post_url'), 'LATEST_TARGET_NOT_USABLE'
    r['preflight']=(await telegram_opportunity_preflight_service.check_target(J,m['action_target_url'],'CHANNEL_COMMENT')).public_dict()
    r['old_ids_readable']=all(s.get('audience_distribution_opportunity',i) is not None for i in IDS)
    r['alias_unchanged']=digest(old_alias)==digest(s.get('audience_distribution_opportunity',IDS[1]))
    r['history_unchanged']=h==history()
    r['action_count']=h['action_count']
    r['channel_unchanged']=project.get('channel_preferences')==s.get('customer_acquisition_projects',str(J)).get('channel_preferences')
    r['mandate_unchanged']=mandate==s.get('growth_mandate',str(P))
    assert all(r[k] for k in ['old_ids_readable','alias_unchanged','history_unchanged','channel_unchanged','mandate_unchanged']), 'PRESERVATION_CHECK_FAILED'
    r['status']='VERIFIED'
r={'started_at':datetime.now(UTC).isoformat(),'release':RELEASE,'model_calls':0,'publishes':0,'joins':0}
try:
    asyncio.run(asyncio.wait_for(run(r),timeout=150))
except Exception as e:
    r.update(status='STOPPED',error_type=type(e).__name__,error_code=str(e) if str(e).isupper() else 'DETAIL_WITHHELD')
r['finished_at']=datetime.now(UTC).isoformat()
print(json.dumps(r,ensure_ascii=False))
