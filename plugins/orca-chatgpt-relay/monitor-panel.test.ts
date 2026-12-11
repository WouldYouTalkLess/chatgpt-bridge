import assert from 'node:assert/strict'
import { mount, mockHost, test } from 'orca/testing'
import * as panel from './monitor-panel'

test('open a task and its job, receive live updates, and return to the filtered list', async()=>{
  const row = {key:'task:t',id:'t',kind:'task',title:'标量实验',project:'P',status:'succeeded',label:'已完成',active:true,
    updated:'2026-01-01T00:00:00Z',finished:'',message:{at:'2026-01-01T00:00:00Z',text:'已提交作业'}}
  const job = {...row,key:'job:j',id:'j',kind:'job',title:'后台作业 J',status:'running',label:'运行中',children:[]}
  const done = {...row,key:'task:done',active:false,title:'历史任务',children:[]}
  const state = {host:'82',enabled:true,snapshot:{at:row.updated,tasks:0,jobs:1,truncated:false,
    rows:[{...row,children:[job]},done]}}
  const p = await mount(panel,{host:mockHost({requests:{'monitor.state':state}})})
  try {
    await p.toggle({label:'只看进行中'})
    assert.doesNotMatch(JSON.stringify(p.tree()),/历史任务/)
    await p.press({testId:'task:t'})
    assert.ok(p.find({text:'已提交作业'}))
    await p.press({testId:'job:j'})
    assert.ok(p.find({type:'Heading',text:'后台作业 J'}))
    const updatedJob = {...job,status:'failed',label:'失败',active:false,exitCode:2}
    await p.post('monitor.changed',{...state,snapshot:{...state.snapshot,jobs:0,
      rows:[{...row,active:false,children:[updatedJob]},done]}})
    assert.ok(p.find({text:/退出码.*2/}))
    await p.press({text:'‹ 返回任务'})
    assert.ok(p.find({type:'Heading',text:'标量实验'}))
    await p.press({text:'‹ 返回列表'})
    assert.ok(p.find({type:'EmptyState'}))
    await p.toggle({label:'只看进行中'})
    await p.press({testId:'task:t'})
    await p.post('monitor.changed',{...state,snapshot:{...state.snapshot,rows:[done]}})
    assert.ok(p.find({text:'历史任务'}))
    assert.equal(p.find({text:'读取文本快照'}),null)
    assert.deepEqual(p.errors,[])
    assert.deepEqual(p.warnings,[])
  } finally {p.unmount()}
})
