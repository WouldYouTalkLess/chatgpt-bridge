import assert from 'node:assert/strict';
import test from 'node:test';
import {deliver, resolvePage} from '../../plugins/orca-chatgpt-relay/browser.mjs';
import {conversation, hostName, packNotice} from '../../plugins/orca-chatgpt-relay/transport.mjs';
const id='aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa', task='bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb';
const url='https://chatgpt.com/c/'+id;
const event={task,experiment_id:id};
const packet={handoff_id:task,experiment_id:id,receipt:'a'.repeat(32)};
const message='BRIDGE-TASK '+task+'\nreceipt='+packet.receipt;
const work={action:'send',packet,lease:id,instructions:'header\nMessage to locate or deliver:\n'+message};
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
  assert.throws(()=>packNotice({...work,instructions:'message'},event));
  assert.throws(()=>packNotice({...work,packet:{...packet,receipt:'f'.repeat(32)}},event));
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
