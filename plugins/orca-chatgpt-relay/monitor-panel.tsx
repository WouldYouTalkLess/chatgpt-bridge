import { atom, Button, CodeView, EmptyState, Heading, IconButton, plugin, read, Row, set,
  Stack, Switch, Text, Tree, type PanelContext, type TreeItem } from 'orca'

type Update = {at:string, text:string}
type Entry = {key:string, id:string, kind:string, title:string, project:string, label:string, active:boolean,
  updated:string, finished:string, children:Entry[], message?:Update, tool?:Update, exitCode?:number}
type Snapshot = {at:string, tasks:number, jobs:number, truncated:boolean, rows:Entry[]}
type State = {host:string, enabled:boolean, error?:string, notifyError?:string, snapshot:Snapshot|null}
const state = atom<State>({host:'',enabled:true,snapshot:null})
const selected = atom('')
const expanded = atom<string[]>([])
const activeOnly = atom(false)
const pending = atom(false)
const feedback = atom('')
const once = atom<string|null>(null)

function accept(value:State) {
  if (read(state).host !== value.host || (read(state).snapshot && !value.snapshot)) {
    set(selected,'')
    set(expanded,[])
    set(once,null)
  }
  set(state,value)
}
async function act(method:string) {
  if (read(pending)) return
  set(pending,true)
  set(feedback,'')
  try {
    const result = await plugin.request(method)
    if (method === 'monitor.once') set(once,String(result))
    else if (method === 'monitor.testNotification') set(feedback,String(result))
    // Fresh snapshots arrive through monitor.changed, including scheduled refreshes.
  } catch (error) {
    set(feedback,error instanceof Error ? error.message : '读取失败，请重试。')
  } finally { set(pending,false) }
}
export function setup(ctx:PanelContext) {
  let received = false
  ctx.subscriptions.push(plugin.on('monitor.changed',value=>{
    received = true
    accept(value as State)
  }))
  void plugin.request('monitor.state').then(value=>{
    if (!received) accept(value as State)
  }).catch(()=>set(feedback,'暂时无法读取监控状态。'))
}
function stamp(at:string,full=false) {
  if (!at) return ''
  const date = new Date(at)
  if (!Number.isFinite(date.getTime())) return ''
  return full ? date.toLocaleString() : date.toLocaleTimeString()
}
function treeItem(row:Entry): TreeItem {
  return {key:row.key,label:row.title.slice(0,220),icon:row.kind === 'task' ? 'terminal' : 'layers',
    description:[row.label,row.project,stamp(row.updated),row.children.length ? row.children.length+' 个作业' : ''].filter(Boolean).join(' · '),
    children:row.children.map(treeItem)}
}

export default function Panel() {
  const view = read(state), snapshot = view.snapshot
  const rows = (snapshot?.rows || []).filter(row=>!read(activeOnly) || row.active)
  const open = read(expanded)
  const key = read(selected)
  const parent = rows.find(row=>row.children.some(child=>child.key === key))
  const detail = rows.find(row=>row.key === key) ||
    (parent && open.includes(parent.key) ? parent.children.find(child=>child.key === key) : parent)
  return <Stack gap="sm">
    <Row justify="between"><Heading>任务监控</Heading>
      <IconButton label="立即刷新" icon="refresh" disabled={read(pending)} onPress={()=>act('monitor.refresh')}/></Row>
    <Text muted>{[view.host,view.error?'连接异常':view.enabled?'自动刷新':'手动刷新',snapshot && stamp(snapshot.at)].filter(Boolean).join(' · ')}</Text>
    {!!view.error && <Text tone="warning">{view.error}{view.enabled?' 将自动重试。':''}</Text>}
    {!!view.notifyError && <Text tone="warning">{view.notifyError}</Text>}
    {snapshot && <Text>{'活动任务 '+snapshot.tasks+'　后台作业 '+snapshot.jobs}</Text>}
    <Switch label="只看进行中" checked={read(activeOnly)} onChange={value=>set(activeOnly,value)}/>
    {snapshot && !read(activeOnly) && snapshot.truncated && <Text muted>列表只显示最近的记录。</Text>}
    {rows.length > 0 ? <Tree label="任务与作业" maxHeight="lg" items={rows.map(treeItem)}
      selected={detail?.key} expanded={open} onSelect={item=>set(selected,item.key)}
      onToggle={item=>set(expanded,item.expanded?[...read(expanded),item.key]:read(expanded).filter(k=>k!==item.key))}/>
      : <EmptyState icon="activity" title={snapshot ? (read(activeOnly)?'当前没有进行中的任务或作业':'当前没有任务或作业') :
        view.enabled?'等待服务器快照':'点击刷新可读取一次快照'}/>}
    {detail && <Stack gap="xs">
      <Heading level={3}>{detail.title}</Heading>
      <Text>{[detail.project,detail.label,detail.exitCode == null ? '' : '退出码 '+detail.exitCode].filter(Boolean).join(' · ')}</Text>
      {detail.message && <Text>{'公开进展 · '+stamp(detail.message.at)+'　'+detail.message.text}</Text>}
      {detail.tool && <Text>{'最近工具 · '+stamp(detail.tool.at)+'　'+detail.tool.text}</Text>}
      {(detail.finished || detail.updated) && <Text muted>{(detail.finished?'结束于 ':'更新于 ')+stamp(detail.finished || detail.updated,true)}</Text>}
      <Text muted>{detail.id}</Text>
    </Stack>}
    <Row wrap gap="xs">
      <Button size="sm" variant="ghost" disabled={read(pending)} onPress={()=>read(once)===null ? act('monitor.once') : set(once,null)}>
        {read(once)===null?'读取文本快照':'收起文本快照'}</Button>
      <Button size="sm" variant="ghost" disabled={read(pending)} onPress={()=>act('monitor.testNotification')}>测试系统通知</Button>
    </Row>
    {read(once)!==null && <CodeView label="单次快照" code={read(once) || '当前没有任务或作业'} wrap maxHeight="md"/>}
    {!!read(feedback) && <Text>{read(feedback)}</Text>}
  </Stack>
}
