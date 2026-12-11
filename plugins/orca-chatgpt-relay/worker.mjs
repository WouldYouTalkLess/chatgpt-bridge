import { setTimeout as sleep } from 'node:timers/promises';
import { currentTab, deliver } from './browser.mjs';
import { bridgeCommand, conversation, executables, hostName, orca as callOrca, packNotice, subscribe } from './transport.mjs';

const storageKey='bindings.v1';
let stop;
export default async function activate(orca) {
  const sessions=new Map();
  const config=async()=>executables(await orca.settings.get());
  let records=(await orca.storage.get(storageKey)) ?? [];
  let mutation=Promise.resolve(), browser=Promise.resolve(), publication=Promise.resolve();
  let stopped=false;

  function serialized(operation) {
    const result=mutation.then(operation);
    mutation=result.catch(()=>{});
    return result;
  }
  function list() {
    return records.map(({url,host,title})=>{
      const session=sessions.get(url);
      return {url,host,title,status:session?.status ?? '连接中',retry:session?.retry?.task ?? null};
    });
  }
  function publish() {
    publication=publication.catch(()=>{}).then(async()=>{
      if (stopped) return;
      const rows=list();
      await orca.panels.post('changed',rows);
      await orca.host.call('statusBar.update',{id:'relay',text:rows.length?'闭环 · '+rows.length:'ChatGPT 闭环',
        tooltip:rows.length?rows.map(r=>r.host+' · '+r.status).join('\n'):'点击绑定当前 ChatGPT 对话'});
    }).catch(()=>{});
  }
  function status(s,text) {
    if (s.controller.signal.aborted) return;
    s.status=text;
    publish();
  }
  async function handle(s,event) {
    const signal=s.controller.signal;
    signal.throwIfAborted();
    const files=await config();
    const exchange=(args,input)=>bridgeCommand(files.bridge,s.binding,event.experiment_id,args,{signal,input});
    const work=JSON.parse(await exchange(['--take-notice',event.task,event.token]));
    if (['idle','stale','finished'].includes(work.action)) return;
    const notice=packNotice(work,event);
    s.retry=null;
    status(s,notice.observe?'核对发送记录':'正在投递');
    const deadline=AbortSignal.any([signal,AbortSignal.timeout(90000)]);
    const result=await deliver(args=>callOrca(files.orca,args,deadline),s.binding,notice,deadline);
    signal.throwIfAborted();
    const reply=await exchange(['--report',event.task,work.lease],JSON.stringify({status:result.status})+'\n');
    if (reply==='uncertain' && result.status==='missing') s.retry={experiment:event.experiment_id,task:event.task};
    status(s,reply==='sent'?'已送达 · 监听中':reply==='stale' || reply==='finished'?'监听中':result.detail || '等待重新连接');
  }
  function start(binding) {
    const controller=new AbortController();
    const s={binding:{...binding},controller,status:'连接中',retry:null};
    sessions.set(binding.url,s);
    const {signal}=controller;
    s.done=(async()=>{
      let delay=1000;
      while (!signal.aborted) {
        const startTime=Date.now();
        try {
          await subscribe(binding,signal,()=>status(s,s.retry?'发送记录待核对':'监听中'),event=>{
            const operation=browser.then(()=>handle(s,event));
            browser=operation.catch(()=>{});
            return operation;
          });
        } catch {
          if (signal.aborted) break;
          status(s,'连接中断 · 自动重连');
        }
        if (Date.now()-startTime>60000) delay=1000;
        await sleep(delay,undefined,{signal}).catch(()=>{});
        delay=Math.min(delay*2,60000);
      }
    })();
    publish();
  }
  async function bind() {
    const settings=await orca.settings.get();
    const host=hostName(settings.sshHost);
    const files=executables(settings);
    const binding={...await currentTab(args=>callOrca(files.orca,args)),host};
    const old=records.find(r=>r.url===binding.url);
    if (old) {
      if (old.host!==host || old.profile!==binding.profile || old.worktree!==binding.worktree)
        throw Error('请先在插件面板解除这个对话的原绑定。');
      return list();
    }
    const next=[...records,binding];
    await orca.storage.set(storageKey,next);
    records=next;
    start(binding);
    return list();
  }
  async function unbind({url}) {
    const next=records.filter(r=>r.url!==url);
    await orca.storage.set(storageKey,next);
    records=next;
    const s=sessions.get(url);
    s?.controller.abort();
    sessions.delete(url);
    await s?.done;
    publish();
    return list();
  }
  async function retry({url,task}) {
    const s=sessions.get(url);
    if (!s?.retry || s.retry.task!==task) throw Error('请刷新面板并核对当前任务。');
    const files=await config();
    const reply=await bridgeCommand(files.bridge,s.binding,s.retry.experiment,['--retry-unsent',task],{signal:s.controller.signal});
    if(reply!=='retry') throw Error('任务状态已变化，请重新核对。');
    s.retry=null;
    status(s,'已请求重试');
    return list();
  }
  stop=async()=>{
    stopped=true;
    for (const s of sessions.values()) s.controller.abort();
    await Promise.allSettled([...sessions.values()].map(s=>s.done));
  };
  for (const binding of records) {
    conversation(binding.url);
    hostName(binding.host);
    start(binding);
  }
  orca.panels.handle('list',()=>list());
  orca.panels.handle('bind',()=>serialized(bind));
  orca.panels.handle('unbind',args=>serialized(()=>unbind(args)));
  orca.panels.handle('retry',args=>serialized(()=>retry(args)));
  orca.commands.register('bind-current',async()=>{
    await serialized(bind);
    return '已绑定当前 ChatGPT 对话。';
  });
  publish();
}

export async function deactivate() {
  await stop?.();
}
