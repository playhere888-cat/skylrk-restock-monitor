// SKYLRK restock monitor 外部觸發器（Cloudflare Workers Cron）
// 每 5 分鐘觸發 monitor.yml 的 workflow_dispatch（24 小時，不分時段）。
// GitHub 內建 */5 排程留作備援；Muse 備援守望與通知規則不變。
// 需要 secret GH_TOKEN：fine-grained PAT，只給 playhere888-cat/skylrk-restock-monitor
// 的 Actions: Read and write。密鑰只填在 Cloudflare，不寫進檔案。
const OWNER="playhere888-cat", REPO="skylrk-restock-monitor", WORKFLOW="monitor.yml";
const API=`https://api.github.com/repos/${OWNER}/${REPO}`;
async function gh(env,path,init={}){return fetch(`${API}${path}`,{...init,headers:{Authorization:`Bearer ${env.GH_TOKEN}`,Accept:"application/vnd.github+json","Content-Type":"application/json","X-GitHub-Api-Version":"2022-11-28","User-Agent":"skylrk-monitor-trigger",...(init.headers||{})}});}
async function maybeDispatch(env){
  const res=await gh(env,`/actions/workflows/${WORKFLOW}/runs?per_page=1`);
  if(!res.ok) return `list runs failed: ${res.status}`;
  const data=await res.json(); const last=data.workflow_runs&&data.workflow_runs[0];
  if(last&&(last.status==="in_progress"||last.status==="queued")) return `skip: run ${last.id} is ${last.status}`;
  if(last&&Date.now()-new Date(last.created_at).getTime()<4*60*1000) return "skip: last run too recent";
  const d=await gh(env,`/actions/workflows/${WORKFLOW}/dispatches`,{method:"POST",body:JSON.stringify({ref:"main"})});
  return d.status===204?"dispatched":`dispatch failed: ${d.status} ${await d.text()}`;
}
export default{
  async scheduled(event,env,ctx){ctx.waitUntil(maybeDispatch(env).then(r=>console.log(r)));},
  async fetch(request,env){return new Response(await maybeDispatch(env),{headers:{"content-type":"text/plain"}});}
};
