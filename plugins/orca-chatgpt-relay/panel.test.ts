import assert from 'node:assert/strict'
import { mount, mockHost, test } from 'orca/testing'
import * as panel from './panel'

test('delivery status changes live and a retry still requires explicit confirmation', async()=>{
  const binding = {url:'https://chatgpt.com/c/test',host:'82',title:'验收对话',status:'监听中',retry:null}
  let attempts = 0
  const host = mockHost({requests:{list:[binding],retry:args=>{
    attempts++
    assert.deepEqual(args,{url:binding.url,task:'t1'})
    return [binding]
  }}})
  const p = await mount(panel,{host})
  try {
    assert.ok(p.find({type:'Badge',text:'监听中'}))
    await p.post('changed',[{...binding,status:'发送记录待核对',retry:'t1'}])
    await p.press({text:'重试投递'})
    assert.equal(attempts,0)
    await p.press({text:'我已核对未送达，重试'})
    assert.equal(attempts,1)
    await p.post('changed',[])
    assert.ok(p.find({type:'EmptyState'}))
    assert.deepEqual(p.errors,[])
    assert.deepEqual(p.warnings,[])
  } finally {p.unmount()}
})
