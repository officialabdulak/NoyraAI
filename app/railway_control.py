"""Railway remote stop/redeploy helpers. Configure only with scoped API tokens."""
import os
import httpx
API='https://backboard.railway.com/graphql/v2'

async def graphql(query: str, variables: dict) -> dict:
    token = os.getenv('RAILWAY_CONTROL_TOKEN','')
    if not token:
        raise RuntimeError('Railway control token is not configured')
    async with httpx.AsyncClient(timeout=18) as client:
        response=await client.post(API, headers={'Authorization':f'Bearer {token}'},json={'query':query,'variables':variables})
    response.raise_for_status()
    result=response.json()
    if result.get('errors'):
        raise RuntimeError('Railway rejected service control action')
    return result.get('data') or {}

async def stop_main() -> None:
    sid=os.environ['RAILWAY_MAIN_SERVICE_ID']
    eid=os.environ['RAILWAY_MAIN_ENVIRONMENT_ID']
    data=await graphql('query ($sid:String!,$eid:String!){serviceInstance(serviceId:$sid,environmentId:$eid){latestDeployment{id status}}}',{'sid':sid,'eid':eid})
    deploy=(data.get('serviceInstance') or {}).get('latestDeployment') or {}
    if not deploy.get('id'):
        raise RuntimeError('Active Railway deployment was not found')
    await graphql('mutation ($id:String!){deploymentStop(id:$id)}',{'id':deploy['id']})

async def start_main() -> None:
    sid=os.environ['RAILWAY_MAIN_SERVICE_ID']
    eid=os.environ['RAILWAY_MAIN_ENVIRONMENT_ID']
    await graphql('mutation ($sid:String!,$eid:String!){serviceInstanceRedeploy(serviceId:$sid,environmentId:$eid)}',{'sid':sid,'eid':eid})
