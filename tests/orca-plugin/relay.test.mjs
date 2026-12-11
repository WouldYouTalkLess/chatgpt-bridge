import assert from 'node:assert/strict';
import test from 'node:test';
import {deliver, resolvePage} from '../../plugins/orca-chatgpt-relay/browser.mjs';
import {conversation, exchange, hostName, packNotice} from '../../plugins/orca-chatgpt-relay/transport.mjs';
const id='aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa', task='bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb';
const url='https://chatgpt.com/c/'+id;
const event={task,experiment_id:id};
const packet={handoff_id:task,experiment_id:id,receipt:'a'.repeat(32)};
const message='BRIDGE-TASK '+task+'\nexperiment_id='+id+'、receipt='+packet.receipt;
const header='driver instructions\nMessage to locate or deliver:\n';
const work={action:'send',packet,lease:id,instructions:header+message};
const binding={url,worktree:'work',profile:'default',page:'page'};
const tab={url,worktreeId:'work',profileId:'default',browserPageId:'page'};
test('accepts only bound chat routes and SSH aliases',()=>{
  assert.equal(conversation(url+'/'),url);
  for (const value of [url+'?next=',url.replace('chatgpt.com','chatgpt.com.example'),url+'/extra']) assert.throws(()=>conversation(value));
  assert.equal(hostName('82'),'82');
  for (const value of ['-F','82;hostname','one two']) assert.throws(()=>hostName(value));
});
test('canonical message extraction checks the experiment, task and receipt',()=>{
  assert.equal(packNotice(work,event).message,message);
  assert.throws(()=>packNotice(work,{...event,task:id}));
  assert.throws(()=>packNotice({...work,instructions:undefined},event));
  assert.throws(()=>packNotice({...work,instructions:header+message.replace('experiment_id='+id,'experiment_id='+task)},event));
  assert.throws(()=>packNotice({...work,packet:{...packet,receipt:'f'.repeat(32)}},event));
});
test('claim, report and confirmed retry travel to the remote Bridge over SSH stdin',async()=>{
  const signal=new AbortController().signal;
  const requests=[
    {operation:'take-notice',task,token:id},
    {operation:'report',task,lease:id,outcome:{status:'sent'}},
    {operation:'retry-unsent',task},
  ];
  for (const request of requests) {
    const execute=async(file,args,options)=>{
      assert.equal(file,'/usr/bin/ssh');
      assert.deepEqual(args.slice(-3,-1),['--','82']);
      assert.ok(!args.join(' ').includes(task));
      assert.equal(options.signal,signal);
      if (request.operation==='take-notice') {
        assert.match(args.at(-1),/chrome-relay.*--take-notice/);
        assert.deepEqual(options.input.split('\n'),[url,id,task,id,'']);
      } else {
        assert.match(args.at(-1),/chrome-exchange/);
        assert.deepEqual(JSON.parse(options.input),{...request,experiment_id:id,url});
      }
      return '{"action":"stale"}';
    };
    assert.deepEqual(await exchange({...binding,host:'82'},id,request,signal,execute),{action:'stale'});
  }
});
test('a page in another profile or workspace cannot receive the notification',async()=>{
  const local={...binding};
  const api=async args=>{
    if (args[1]==='list') return {tabs:[{...tab,profileId:'foreign'},{...tab,worktreeId:'foreign'}]};
    assert.deepEqual(args,['tab','create','--worktree','id:work','--profile','default','--url',url]);
    return {browserPageId:'dedicated'};
  };
  assert.equal((await resolvePage(api,local)).id,'dedicated');
});
for (const [state,observe,expected] of [['posted',false,'sent'],['posted',true,'sent'],['empty',true,'missing'],['draft',false,'unavailable_before_send'],['busy',false,'unavailable_before_send']]) {
  test('non-mutating delivery for '+state+' observe='+observe,async()=>{
    const api=async args=>{
      if (args[0]==='tab') return {tabs:[tab]};
      assert.deepEqual(args.slice(0,5),['eval','--page','page','--expect-url',url]);
      assert.match(args.at(-1),/"submit":false/);
      return {result:state};
    };
    assert.equal((await deliver(api,binding,{...packNotice(work,event),observe},new AbortController().signal)).status,expected);
  });
}
test('an ambiguous click cannot rearm sending',async()=>{
  const api=async args=>{
    if (args[0]==='tab') return {tabs:[tab]};
    if (args.at(-1).includes('"submit":true')) throw Error('connection lost');
    return {result:'prepared'};
  };
  assert.equal((await deliver(api,binding,packNotice(work,event),new AbortController().signal)).status,'unavailable');
});
