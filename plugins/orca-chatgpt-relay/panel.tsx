import { atom, Badge, Box, Button, Callout, EmptyState, Heading, plugin, read, Row, set,
  Skeleton, Stack, Text, type PanelContext, type Tone } from 'orca'

type Binding = {url:string, host:string, title:string, status:string, retry:string|null}
const rows = atom<Binding[]>([])
const loaded = atom(false)
const feedback = atom('')
const pending = atom(false)
const confirmTask = atom('')

async function request(method:string, args?:Record<string,string>) {
  if (read(pending)) return
  set(pending,true)
  set(feedback,'')
  try {
    const result = await plugin.request(method,args)
    set(rows,result as Binding[])
    set(confirmTask,'')
  } catch (error) {
    set(feedback,error instanceof Error ? error.message : '操作未完成，请重试。')
  } finally { set(pending,false) }
}
export function setup(ctx:PanelContext) {
  let received = false
  ctx.subscriptions.push(plugin.on('changed', value=>{
    received = true
    set(rows,value as Binding[])
    set(loaded,true)
  }))
  void plugin.request('list').then(value=>{
    if (!received) set(rows,value as Binding[])
  }).catch(()=>set(feedback,'暂时无法读取对话绑定。')).finally(()=>set(loaded,true))
}

function statusTone(item:Binding): Tone {
  if (item.status.includes('监听中') && !item.retry) return 'success'
  if (item.retry || /中断|重连|核对|登录|繁忙|未确认/.test(item.status)) return 'warning'
  return 'accent'
}

export default function Panel() {
  const items = read(rows), busy = read(pending)
  return <Stack gap="md">
    <Row justify="between" align="center" wrap gap="xs">
      <Heading>绑定的对话</Heading>
      <Button size="sm" tone="accent" icon="link" disabled={busy || !read(loaded)} onPress={()=>request('bind')}>绑定当前对话</Button>
    </Row>
    {!!read(feedback) && <Callout tone="warning" icon="warning"><Text>{read(feedback)}</Text></Callout>}
    {!read(loaded) ? <Skeleton label="正在读取绑定" lines={2}/> : !items.length && !read(feedback) &&
      <EmptyState icon="link" title="暂无绑定对话" description="在 Orca 打开要接收实验通知的 ChatGPT 对话，然后点击绑定。"/>}
    {items.map(item=><Box key={item.url} background="card" border radius="md" padding="md" gap="sm">
      <Heading level={3}>{item.title}</Heading>
      <Row justify="between" align="center" wrap gap="xs">
        <Text size="sm" muted>{'主机 '+item.host}</Text>
        <Badge tone={statusTone(item)}>{item.status}</Badge>
      </Row>
      {item.retry && <Callout tone="warning" icon="warning" title="投递待核对">
        <Text size="sm">{'请在原对话核对任务 '+item.retry+' 的通知。'}</Text>
      </Callout>}
      <Row justify="end" wrap gap="xs">
        {item.retry && <Button size="sm" disabled={busy} onPress={()=>
          read(confirmTask)===item.retry ? request('retry',{url:item.url,task:item.retry!}) : set(confirmTask,item.retry!)}>
          {read(confirmTask)===item.retry?'我已核对未送达，重试':'重试投递'}</Button>}
        <Button size="sm" variant="ghost" disabled={busy} onPress={()=>request('unbind',{url:item.url})}>解除绑定</Button>
      </Row>
    </Box>)}
  </Stack>
}
