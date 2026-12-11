import { setTimeout as sleep } from 'node:timers/promises';
import { conversation } from './transport.mjs';

export async function currentTab(api) {
  const {tab}=await api(['tab','current','--worktree','active']);
  if (!tab?.browserPageId || !tab.worktreeId || !tab.profileId) throw Error('请在 Mac Orca 的工作区打开 ChatGPT 对话。');
  return {url:conversation(tab.url),worktree:tab.worktreeId,profile:tab.profileId,page:tab.browserPageId,title:tab.title || tab.url};
}

function sameConversation(url,expected) {
  try { return conversation(url)===expected; } catch { return false; }
}
export async function resolvePage(api,binding) {
  const {tabs}=await api(['tab','list','--worktree','id:'+binding.worktree]);
  const matches=tabs.filter(t=>t.worktreeId===binding.worktree && t.profileId===binding.profile && sameConversation(t.url,binding.url));
  const page=matches.find(t=>t.browserPageId===binding.page) || matches[0];
  if (page) return {id:page.browserPageId,url:page.url};
  // Never navigate an existing tab away from the user's work. If a new tab went to login,
  // keep it for the user to sign in, instead of opening another at every retry.
  if (binding.opened && tabs.some(t=>t.browserPageId===binding.opened)) throw Error('请在绑定的 Orca 标签页登录并打开原对话。');
  const {browserPageId}=await api(['tab','create','--worktree','id:'+binding.worktree,'--profile',binding.profile,'--url',binding.url]);
  if (!browserPageId) throw Error('打开绑定对话失败。');
  binding.opened=browserPageId;
  return {id:browserPageId,url:binding.url};
}

// Evaluated only inside the exact bound ChatGPT page. Return status, never draft contents.
function inspectPage({marker,receipt,message,submit}) {
  const bubbles=document.querySelectorAll('[data-user-message-bubble=true],[data-message-author-role=user]');
  for (const bubble of bubbles) {
    if (bubble.innerText.includes(marker) && bubble.innerText.includes(receipt)) return 'posted';
  }
  const visible=e=>Boolean(e.getClientRects().length);
  const editors=Array.from(document.querySelectorAll('[contenteditable=true][role=textbox],#prompt-textarea')).filter(visible);
  if (editors.length!==1) return 'unavailable';
  const editor=editors[0], form=editor.closest('form');
  if (!form) return 'unavailable';
  const buttons=Array.from(form.querySelectorAll('button')).filter(visible);
  const label=e=>(e.getAttribute('aria-label') || e.innerText || '').trim().toLowerCase();
  if (buttons.some(b=>['stop','停止','stop generating','停止生成'].includes(label(b)))) return 'busy';
  if ([...form.querySelectorAll('input[type=file]')].some(e=>e.files?.length) ||
      form.querySelector('[data-testid*="attachment"],[data-testid*="file-thumbnail"]') ||
      buttons.some(b=>/^(remove|移除|删除).*(file|attachment|image|附件|文件|图片)|^(remove|移除|删除)$/i.test(label(b)))) return 'draft';
  const copy=editor.cloneNode(true);
  copy.querySelectorAll('.ProseMirror-widget[aria-hidden=true]').forEach(n=>n.remove());
  const chips=[...copy.querySelectorAll('[app-mention-name],[data-appearance=inline-mention]')];
  const bridge=chips.length===1 && chips[0].getAttribute('app-mention-name')==='gpt-bridge' &&
    (chips[0].getAttribute('app-mention-path') || '').startsWith('app://');
  if (bridge) chips[0].remove();
  if (copy.querySelector('[contenteditable=false],img:not(.ProseMirror-separator),video,audio')) return 'draft';
  const normalize=s=>s.replace(/[\s\u200b]+/g,'');
  const text=normalize(editor.tagName==='TEXTAREA'? editor.value : copy.textContent);
  if (!text) return bridge ? 'chip' : 'empty';
  if (!bridge || text!==normalize(message)) return 'draft';
  if (!submit) return 'prepared';
  const send=buttons.filter(b=>!b.disabled && b.getAttribute('aria-disabled')!=='true' &&
    ['发送','发送消息','发送提示','send','send prompt','send message'].includes(label(b)));
  if (send.length!==1) return 'busy';
  // Check the exact composed notice and submit in the same browser turn.
  send[0].click();
  return 'clicked';
}

export async function deliver(api,binding,notice,signal) {
  let attempted=false;
  try {
    const page=await resolvePage(api,binding);
    const guarded=(verb,...args)=>api([verb,'--page',page.id,'--expect-url',page.url,...args]);
    const inspect=async(submit=false)=>{
      const expression='('+inspectPage.toString()+')('+JSON.stringify({...notice,submit})+')';
      return (await guarded('eval','--expression',expression)).result;
    };
    let state=await inspect();
    if (state==='posted') return {status:'sent'};
    if (notice.observe) return {status:'missing',detail:'等待核对既有发送记录'};
    if (state==='busy' || state==='unavailable') return {status:'unavailable_before_send',detail:'等待对话可用'};
    if (state==='draft') return {status:'unavailable_before_send',detail:'等待输入框清空'};
    if (state==='empty') {
      await guarded('click','--selector','[contenteditable=true][role=textbox],#prompt-textarea');
      if (await inspect()!=='empty') return {status:'unavailable_before_send',detail:'输入框已变化'};
      await guarded('type','--input','@gpt');
      let chip;
      for (let n=0;n<16 && !chip;n++) {
        const snap=await api(['snapshot','--page',page.id]);
        if (snap.origin!==page.url) throw Error('对话地址已变化');
        const found=Object.entries(snap.refs).filter(([,v])=>v.role==='button' &&
          ['gpt bridge','gpt bridge gpt bridge'].includes(v.name?.toLowerCase()));
        if (found.length===1) chip='@'+found[0][0];
        else await sleep(250,undefined,{signal});
      }
      if (!chip) return {status:'unavailable_before_send',detail:'请检查 GPT Bridge 连接和输入框'};
      await guarded('click','--element',chip);
      state=await inspect();
    }
    if (state==='chip') await guarded('inserttext','--text',notice.message);
    if (await inspect()!=='prepared') return {status:'unavailable_before_send',detail:'输入框内容需要核对'};
    attempted=true;
    const sent=await inspect(true);
    if (sent==='posted') return {status:'sent'};
    if (sent!=='clicked') return {status:'unavailable_before_send',detail:'等待发送按钮可用'};
    for (let n=0;n<28;n++) {
      if (await inspect()==='posted') return {status:'sent'};
      await sleep(400,undefined,{signal});
    }
    return {status:'unavailable',detail:'发送结果待核对'};
  } catch {
    return {status:attempted || notice.observe?'unavailable':'unavailable_before_send',detail:'检查标签页、登录状态及发送记录'};
  }
}
