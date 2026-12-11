import { atom, Button, Heading, plugin, read, Row, set, Stack, Text, type PanelContext } from 'orca'

type Binding = {url:string, host:string, title:string, status:string, retry:string|null}
const rows=atom<Binding[]>([])
const feedback=atom('')
const pending=atom(false)
const confirmTask=atom('')

async function request(method:string, args?:Record<string,string>) {
  if (read(pending)) return
  set(pending,true)
  set(feedback,'')
  try {
    const result=await plugin.request(method,args)
    set(rows,result as Binding[])
    set(confirmTask,'')
  } catch (error) {
    set(feedback,error instanceof Error ? error.message : '操作未完成，请重试。')
  } finally { set(pending,false) }
}
export function setup(ctx:PanelContext) {
  ctx.subscriptions.push(plugin.on('changed',value=>set(rows,value as Binding[])))
  void request('list')
}
export default function Panel() {
  const items=read(rows)
  return <Stack gap="md">
    <Row justify="between"><Heading>绑定的对话</Heading><Button disabled={read(pending)} onPress={()=>request('bind')}>绑定当前对话</Button></Row>
    {!items.length && <Text muted>在 Orca 中打开要接收任务通知的 ChatGPT 对话，然后绑定。</Text>}
    {items.map(item=><Stack key={item.url} gap="xs">
      <Text>{item.title}</Text>
      <Text muted>{item.host} · {item.status}</Text>
      {item.retry && <Text muted>请在原对话核对任务 {item.retry} 的通知。</Text>}
      <Row gap="xs">
        {item.retry && <Button onPress={()=>read(confirmTask)===item.retry?request('retry',{url:item.url,task:item.retry!}):set(confirmTask,item.retry!)}>{read(confirmTask)===item.retry?'我已核对未送达，重试':'重试投递'}</Button>}
        <Button variant="ghost" onPress={()=>request('unbind',{url:item.url})}>解除绑定</Button>
      </Row>
    </Stack>)}
    {!!read(feedback) && <Text>{read(feedback)}</Text>}
  </Stack>
}
