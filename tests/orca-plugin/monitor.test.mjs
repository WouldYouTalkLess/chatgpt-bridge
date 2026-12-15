import test from 'node:test';
import assert from 'node:assert/strict';
import { setImmediate } from 'node:timers/promises';
import { overview, Completions, snapshotText } from '../../plugins/orca-chatgpt-relay/monitor-model.mjs';
import { startMonitor } from '../../plugins/orca-chatgpt-relay/monitor.mjs';
import { endpoint, MonitorClient } from '../../plugins/orca-chatgpt-relay/monitor-client.mjs';

const time = n => new Date(Date.UTC(2026,0,1,0,0,n)).toISOString();
function raw(n,status='running',jobStatus='running') {
  return {snapshot_at:time(n),active_tasks_count:Number(status === 'running'),
    active_jobs_count:Number(jobStatus === 'running'),truncated:true,
    tasks:[{task_id:'one',task_title:'A\nB',project_name:'P',status,last_activity_at:time(n),
      activity:{message:{text:'公开进展',at:time(1)},tool:{type:'fileChange',phase:'completed',at:time(1)}}}],
    recent_jobs:[{job_id:'job-001',parent_task_id:'one',status:jobStatus,updated_at:time(n)}]};
}
test('legacy lists, missing parents, terminal parents with active jobs and stable text output',()=>{
  const a = raw(5,'succeeded');
  a.tasks[0].jobs = a.recent_jobs;
  a.recent_tasks = a.tasks;
  delete a.tasks;
  delete a.recent_jobs[0].parent_task_id;
  a.active_jobs = [{job_id:'other',parent_task_id:'missing',status:'running',updated_at:time(2)}];
  const s = overview(a);
  const [one,missing] = s.rows;
  assert.equal(one.active,true);
  assert.equal(one.title,'A B');
  assert.equal(one.children.length,1);
  assert.equal(one.children[0].project,'P');
  assert.equal(one.tool.text,'结束 · 修改文件');
  assert.equal(missing.children[0].id,'other');
  assert.match(snapshotText(s),/作业  运行中  A B · job-001  job:job-001/);
});
test('direct jobs stay independent of tasks and notify once on completion',()=>{
  const job = {job_id:'direct-1',parent_task_id:null,task_title:'检查指标',project_name:'demo',
    status:'running',updated_at:time(1)};
  const tracker = new Completions();
  const first = overview({snapshot_at:time(1),tasks:[],active_jobs:[job]});
  assert.equal(first.tasks,0);
  assert.equal(first.jobs,1);
  assert.equal(first.rows[0].key,'job:direct-1');
  assert.equal(first.rows[0].title,job.task_title);
  assert.deepEqual(tracker.update(first),[]);
  const done = {...job,status:'succeeded',finished_at:time(2)};
  const last = overview({snapshot_at:time(3),tasks:[],recent_jobs:[done]});
  assert.deepEqual(tracker.update(last).map(row=>row.key),['job:direct-1']);
  assert.deepEqual(tracker.update({...last,at:time(4)}),[]);
});
test('quiet baseline, independent task/job transitions, unseen short jobs, clock and old Console fallback',()=>{
  const track = new Completions();
  assert.deepEqual(track.update(overview(raw(1))),[]);
  assert.deepEqual(track.update(overview(raw(3,'succeeded'))).map(r=>r.id),['one']);
  const next = raw(6,'succeeded','timed_out');
  next.recent_jobs.push({job_id:'new',parent_task_id:'one',status:'cancelled',updated_at:time(4)},
    {job_id:'old',parent_task_id:'one',status:'failed',finished_at:time(2),updated_at:time(5)});
  assert.deepEqual(track.update(overview(next)).map(r=>r.id).sort(),['job-001','new']);
  assert.deepEqual(track.update(overview(raw(4))),[]);
  next.snapshot_at = time(7);
  assert.deepEqual(track.update(overview(next)),[]);
});
test('monitor restricts SSH launchers and accepts an explicit local endpoint',()=>{
  assert.throws(()=>endpoint({monitorHost:'-X'}));
  assert.throws(()=>endpoint({monitorLauncher:'evil; id'}));
  assert.throws(()=>endpoint({monitorLocal:'./run'}));
  assert.deepEqual(endpoint({monitorLocal:'/tmp/test console'}).args,[]);
  assert.match(endpoint({monitorLauncher:'gpt-bridge-console-mcp-0.2.0'}).args.at(-1),/0\.2\.0/);
});
test('reuses one initialized RPC session, checks identity, handles early exit, reconnects',async()=>{
  const server = [
    'const rl=require("readline").createInterface({input:process.stdin});let init=false,n=0;',
    'rl.on("line",line=>{const r=JSON.parse(line);if(r.method==="notifications/initialized"){init=true;return;}',
    'let result=r.method==="initialize"?{serverInfo:{name:process.argv[1]}}:',
    'init && r.params.name==="bridge_monitor_overview"?{structuredContent:{snapshot_at:new Date().toISOString(),n:++n}}:{};',
    'console.log(JSON.stringify({id:r.id,jsonrpc:"2.0",result}));});'
  ].join('');
  const target = {file:process.execPath,args:['-e',server,'foreign']};
  const client = new MonitorClient(target);
  try {
    await assert.rejects(client.snapshot(),/身份/);
    target.args[2] = 'codex-chatgpt-bridge';
    for (const expected of [1,2]) assert.equal((await client.snapshot()).n,expected);
    client.disconnect();
    target.args = ['-e','process.exit()'];
    await assert.rejects(client.snapshot(),/连接/);
    target.args = ['-e',server,'gpt-bridge-console'];
    assert.equal((await client.snapshot()).n,1);
  } finally { client.disconnect(); }
});
function fixture() {
  const handlers = new Map(), notices = [], clients = [];
  const settings = {monitorEnabled:true,monitorHost:'82',monitorInterval:86400};
  let changed, value = raw(1);
  const received = [];
  const panelId = 'monitor-window-instance';
  const orca = {panels:{post(event,view,options) {
    if (event === 'monitor.changed' && (!options?.panel || options.panel === panelId))
      received.push(view.snapshot?.at);
  },handle(k,f){handlers.set(k,f);}},
    settings:{get:async()=>({...settings}),onDidChange(fn){changed=fn;return {dispose(){}};}},
    host:{call:async(method,args)=>{assert.equal(method,'notifications.show');notices.push(args);return {delivered:true};}}};
  const create = () => {
    const client = {calls:0,closed:false,disconnect(){this.closed=true;},
      async snapshot(){this.calls++; if (value instanceof Error) throw value;return value;}};
    clients.push(client);return client;
  };
  return {orca,create,notices,clients,received,set:v=>{value=v;},call:k=>handlers.get('monitor.'+k)(),
    async setting(key,v){settings[key]=v;changed({key});await setImmediate();}};
}
test('worker merges concurrent reads, retains stale data, honors notification settings and resets on switch',async()=>{
  const f = fixture(), stop = await startMonitor(f.orca,f.create);
  try {
    await setImmediate();
    let resolve;
    f.set(new Promise(r=>{resolve=r;}));
    const one = f.call('refresh'), two = f.call('refresh');
    assert.equal(f.clients[0].calls,2);
    resolve(raw(2,'succeeded'));
    assert.equal((await one).snapshot.jobs,1);
    assert.equal((await two).snapshot.rows[0].label,'已完成');
    assert.equal(f.received.at(-1),time(2));
    assert.equal(f.notices.length,1);
    f.set(Error('offline'));
    await assert.rejects(f.call('refresh'),/offline/);
    assert.equal(f.call('state').snapshot.at,time(2));
    await f.setting('monitorNotifications',false);
    f.set(raw(3,'succeeded','failed'));
    await f.call('refresh');
    assert.equal(f.notices.length,1);
    await f.setting('monitorNotifications',true);
    await f.setting('monitorHost','83');
    assert.equal(f.clients[0].closed,true);
    assert.equal(f.call('state').host,'83');
    assert.equal(f.notices.length,1);
    const next = raw(4,'succeeded','failed');
    next.recent_jobs.push({job_id:'short-job',parent_task_id:'one',status:'succeeded',finished_at:time(4)});
    f.set(next);
    await f.call('refresh');
    assert.deepEqual(f.notices.map(n=>n.title),['GPT Bridge · 任务已完成','GPT Bridge · 作业已完成']);
    await f.setting('monitorEnabled',false);
    assert.equal(f.clients.at(-1).calls,0);
    await f.call('refresh');
    assert.equal(f.clients.at(-1).closed,true);
    assert.equal(f.notices.length,2);
  } finally {stop();}
});
