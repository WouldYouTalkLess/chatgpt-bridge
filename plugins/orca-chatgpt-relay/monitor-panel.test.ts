import assert from 'node:assert/strict'
import { mount, mockHost, test } from 'orca/testing'
import * as panel from './monitor-panel'

test('expand jobs, inspect activity, filter active parents, and update the list on a monitor event', async()=>{
  const row = {key:'task:t',id:'t',kind:'task',title:'标量实验',project:'P',label:'已完成',active:true,
    updated:'2026-01-01T00:00:00Z',finished:'',message:{at:'2026-01-01T00:00:00Z',text:'已提交作业'}}
  const job = {...row,key:'job:j',id:'j',kind:'job',title:'后台作业 J',label:'运行中',children:[]}
  const done = {...row,key:'task:done',active:false,title:'历史任务',children:[]}
  const state = {host:'82',enabled:true,snapshot:{at:row.updated,tasks:0,jobs:1,truncated:false,
    rows:[{...row,children:[job]},done]}}
  const p = await mount(panel,{host:mockHost({requests:{'monitor.state':state}})})
  const tree = {label:'任务与作业'}
  try {
    await p.selectItem(tree,'task:t')
    assert.ok(p.find({text:/已提交作业/}))
    await p.expand(tree,'task:t')
    await p.selectItem(tree,'job:j')
    assert.ok(p.find({type:'Heading',text:'后台作业 J'}))
    await p.toggle({label:'只看进行中'})
    assert.doesNotMatch(JSON.stringify(p.tree()),/历史任务/)
    await p.post('monitor.changed',{...state,snapshot:{...state.snapshot,jobs:0,rows:[done]}})
    assert.ok(p.find({type:'EmptyState'}))
    assert.ok(p.find({text:/后台作业 0/}))
    assert.equal(p.find({text:'读取文本快照'}),null)
    assert.deepEqual(p.errors,[])
    assert.deepEqual(p.warnings,[])
  } finally {p.unmount()}
})
