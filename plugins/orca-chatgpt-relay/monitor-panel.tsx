import { atom, Badge, Box, Button, Callout, EmptyState, Grid, Heading, IconButton, List, ListItem,
  plugin, read, Row, set, Stack, Switch, Text, type PanelContext, type Tone } from 'orca'

type Update = {at:string, text:string}
type Entry = {key:string, id:string, kind:string, title:string, project:string, status:string, label:string,
  active:boolean, updated:string, finished:string, children:Entry[], message?:Update, tool?:Update, exitCode?:number}
type Snapshot = {at:string, tasks:number, jobs:number, truncated:boolean, rows:Entry[]}
type State = {host:string, enabled:boolean, error?:string, notifyError?:string, snapshot:Snapshot|null}

const state = atom<State>({host:'',enabled:true,snapshot:null})
const selection = atom({root:'',job:''})
const activeOnly = atom(false)
const pending = atom(false)
const feedback = atom('')

function accept(value:State) {
  const {root,job} = read(selection)
  const record = value.snapshot?.rows.find(row=>row.key === root)
  if (root && (read(state).host !== value.host || !record)) set(selection,{root:'',job:''})
  else if (job && !record?.children.some(child=>child.key === job)) set(selection,{root,job:''})
  set(state,value)
}
async function refresh() {
  if (read(pending)) return
  set(pending,true)
  set(feedback,'')
  try { await plugin.request('monitor.refresh') }
  catch (error) { set(feedback,error instanceof Error ? error.message : '读取失败，请重试。') }
  finally { set(pending,false) }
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

function stamp(at:string, format:'clock'|'short'|'full'='clock') {
  if (!at) return ''
  const date = new Date(at)
  if (!Number.isFinite(date.getTime())) return ''
  if (format === 'full') return date.toLocaleString()
  if (format === 'clock') return date.toLocaleTimeString()
  const time = date.toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit'})
  if (date.toDateString() === new Date().toDateString()) return time
  return date.toLocaleDateString(undefined,{month:'numeric',day:'numeric'})+' '+time
}

function tone(row:Entry): Tone {
  if (row.status === 'failed' || row.status === 'timed_out') return 'danger'
  if (['cancelled','cancelling','interrupted','abandoned'].includes(row.status)) return 'warning'
  return row.active ? 'accent' : 'neutral'
}

function Metric({label,count}:{label:string,count:number}) {
  return <Box direction="row" align="center" justify="between" padding="sm" radius="md"
    background={count ? 'accent' : 'muted'}>
    <Text size="sm" muted>{label}</Text><Heading level={2}>{String(count)}</Heading>
  </Box>
}

function Entries({items,label,open}:{items:Entry[],label:string,open:(row:Entry)=>void}) {
  return <List label={label}>{items.map(item=>{
    const hasLiveJob = item.children.some(child=>child.active)
    const status = hasLiveJob && !['running','starting','queued','cancelling'].includes(item.status)
      ? item.label+' · 有活动作业' : item.label
    return <ListItem key={item.key} onPress={()=>open(item)}>
      <Box gap="xs" width="100%" minWidth={0} paddingY="xs">
        <Text weight={item.active?'semibold':'medium'} truncate>{item.title}</Text>
        <Box direction="row" gap="xs" align="center">
          <Box shrink={false}>{item.status === 'succeeded' && !hasLiveJob
            ? <Text size="xs" muted>{status+(item.project?' ·':'')}</Text> : <Badge tone={tone(item)}>{status}</Badge>}</Box>
          {item.project && <Box grow minWidth={0}><Text size="xs" muted truncate>{item.project}</Text></Box>}
          {item.children.length > 0 && <Box shrink={false}><Text size="xs" muted>{item.children.length+' 个作业'}</Text></Box>}
          {item.updated && <Box shrink={false}><Text size="xs" muted>{stamp(item.updated,'short')}</Text></Box>}
        </Box>
      </Box>
    </ListItem>
  })}</List>
}

function Details({entry,parent}:{entry:Entry,parent?:Entry}) {
  const back = () => set(selection,parent ? {root:parent.key,job:''} : {root:'',job:''})
  return <Stack gap="md">
    <Row justify="between">
      <Button variant="ghost" size="sm" onPress={back}>{parent?'‹ 返回任务':'‹ 返回列表'}</Button>
      <Badge tone={tone(entry)}>{entry.label}</Badge>
    </Row>
    <Stack gap="xs">
      <Text muted size="xs">{[entry.kind === 'task'?'任务':'后台作业',entry.project].filter(Boolean).join(' · ')}</Text>
      <Heading level={2}>{entry.title}</Heading>
      {parent && <Text muted size="sm">{'所属任务　'+parent.title}</Text>}
    </Stack>
    {entry.message && <Box gap="xs" padding="sm" radius="md" background="muted">
      <Row justify="between"><Text weight="semibold">公开进展</Text><Text size="xs" muted>{stamp(entry.message.at)}</Text></Row>
      <Text>{entry.message.text}</Text>
    </Box>}
    {entry.tool && <Stack gap="xs">
      <Row justify="between"><Text weight="medium">最近工具</Text><Text size="xs" muted>{stamp(entry.tool.at)}</Text></Row>
      <Text size="sm">{entry.tool.text}</Text>
    </Stack>}
    {!!entry.children.length && <Stack gap="xs">
      <Text weight="semibold">{'后台作业 · '+entry.children.length}</Text>
      <Entries label="后台作业" items={entry.children} open={job=>set(selection,{root:entry.key,job:job.key})}/>
    </Stack>}
    <Stack gap="xs">
      {(entry.finished || entry.updated) && <Text size="sm" muted>{(entry.finished?'结束于　':'更新于　')+stamp(entry.finished || entry.updated,'full')}</Text>}
      {entry.exitCode != null && <Text size="sm" muted>{'退出码　'+entry.exitCode}</Text>}
      <Text size="xs" muted>{'编号　'+entry.id}</Text>
    </Stack>
  </Stack>
}

export default function Panel() {
  const view = read(state), snapshot = view.snapshot
  const {root,job} = read(selection)
  const record = snapshot?.rows.find(row=>row.key === root)
  const child = record?.children.find(row=>row.key === job)
  const filtered = read(activeOnly)
  const rows = snapshot?.rows || []
  const active = rows.filter(row=>row.active)
  const recent = filtered ? [] : rows.filter(row=>!row.active)
  const open = (item:Entry) => set(selection,{root:item.key,job:''})
  const issue = view.error || read(feedback)
  return <Stack gap="md">
    <Row justify="between" align="center">
      <Heading>任务监控</Heading>
      <IconButton label="立即刷新" icon="refresh" variant="ghost" disabled={read(pending)} onPress={refresh}/>
    </Row>
    <Row justify="between" wrap gap="xs">
      <Text size="sm" weight="medium">{view.host==='本机'?'本机':view.host?'主机 '+view.host:'连接中'}</Text>
      <Text size="xs" muted>{[view.error?'连接异常':view.enabled?'自动刷新':'手动刷新',snapshot && stamp(snapshot.at)].filter(Boolean).join(' · ')}</Text>
    </Row>
    {!!issue && <Callout tone="warning" icon="warning"><Text>{issue}{view.error && view.enabled?' 将自动重试。':''}</Text></Callout>}
    {!!view.notifyError && <Callout tone="warning" icon="bell"><Text>{view.notifyError}</Text></Callout>}
    {record ? <Details entry={child || record} parent={child ? record : undefined}/> : <Stack gap="md">
      {snapshot && <Grid columns={2} gap="sm">
        <Metric label="活动任务" count={snapshot.tasks}/><Metric label="后台作业" count={snapshot.jobs}/>
      </Grid>}
      <Row justify="between" align="center" wrap gap="xs">
        <Heading level={3}>{active.length || filtered ? '进行中' : '最近任务'}</Heading>
        <Switch label="只看进行中" checked={filtered} onChange={value=>set(activeOnly,value)}/>
      </Row>
      {active.length > 0 && <Box border radius="md" background="card">
        <Entries label="进行中的任务与作业" items={active} open={open}/>
      </Box>}
      {recent.length > 0 && <Stack gap="xs">
        {active.length > 0 && <Heading level={3}>最近任务</Heading>}
        <Entries label="最近任务记录" items={recent} open={open}/>
        {snapshot?.truncated && <Text size="xs" muted>仅显示服务器返回的最近记录。</Text>}
      </Stack>}
      {!active.length && !recent.length && <EmptyState icon={snapshot?'check':'activity'} title={snapshot ? (filtered?'当前没有进行中的任务或作业':'当前没有任务或作业') :
          view.enabled?'等待服务器快照':'点击刷新可查看任务列表'}/>}
    </Stack>}
  </Stack>
}
