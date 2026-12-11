import { execFile, spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { isAbsolute } from 'node:path';
import { createInterface } from 'node:readline';

const uuid = '[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}';
const uuidRE = new RegExp('^' + uuid + '$');
const chatRE = new RegExp('^https://chatgpt\\.com/(?:g/[a-zA-Z0-9_-]+/)?c/' + uuid + '/?$');

export function conversation(url) {
  if (typeof url !== 'string' || !chatRE.test(url)) throw Error('请先打开一个有永久网址的 ChatGPT 对话。');
  return url.replace(/\/$/, '');
}
export function hostName(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(value)) throw Error('请在插件设置中填写 SSH 主机别名。');
  return value;
}

export function orcaExecutable(settings) {
  const custom=settings.orcaPath;
  if (custom && !isAbsolute(custom)) throw Error('Orca 命令路径需要使用绝对路径。');
  const installed='/Applications/Orca.app/Contents/Resources/bin/orca';
  return custom || (existsSync(installed) ? installed : 'orca');
}

// Never include argv, stderr, drafts or receipts in status messages or plugin logs.
export function run(file, args, {signal, input, timeout=25000}={}) {
  return new Promise((resolve,reject) => {
    if (signal?.aborted) return reject(Error('操作已取消。'));
    const child = execFile(file, args, {signal,timeout,cwd:homedir(),maxBuffer:8*1024*1024,encoding:'utf8'}, (err,out) => {
      if (!err) resolve(out.trim());
      else if (err.code === 'ENOENT') reject(Error('找不到命令，请检查插件设置中的路径。'));
      else {
        let code=err.killed?'timeout':String(err.code ?? 'unknown');
        try {
          const named=JSON.parse(out).error?.code;
          if (typeof named==='string' && /^[a-z_]{1,64}$/.test(named)) code=named;
        } catch {}
        reject(Error('命令未完成（'+code+'），请检查 Orca、SSH 连接和 Bridge。'));
      }
    });
    child.stdin.on('error',()=>{});
    child.stdin.end(input);
  });
}
export async function orca(file, args, signal) {
  const response=JSON.parse(await run(file,[...args,'--environment','local','--json'],{signal,timeout:12000}));
  if (!response.ok) throw Error('Orca 未能完成此次页面操作。');
  return response.result;
}
export function packNotice(work, event) {
  const p=work.packet;
  if (!p || p.experiment_id!==event.experiment_id || p.handoff_id!==event.task ||
      !uuidRE.test(p.experiment_id) || !uuidRE.test(p.handoff_id) || !/^[a-f0-9]{32}$/i.test(p.receipt) ||
      !['send','observe'].includes(work.action) || !uuidRE.test(work.lease)) throw Error('Bridge 通知标识无效。');
  const marker='BRIDGE-TASK '+p.handoff_id;
  const heading='\nMessage to locate or deliver:\n';
  const parts=typeof work.instructions==='string' ? work.instructions.split(heading) : [];
  const message=parts.length===2 ? parts[1] : undefined;
  if (typeof message!=='string' || !message.startsWith(marker+'\n') ||
      !message.includes('experiment_id='+p.experiment_id) || !message.includes('receipt='+p.receipt))
    throw Error('服务器 Bridge 返回的通知正文与任务不匹配。');
  return {marker,receipt:p.receipt,message,observe:work.action==='observe'};
}

// Use fixed remote shell text. All per-task inputs travel on SSH stdin.
const locateBridge='bridge=codex-chatgpt-bridge; command -v "$bridge" >/dev/null || bridge="$HOME/.local/bin/codex-chatgpt-bridge"; ';
const claimCommand='IFS= read -r url && IFS= read -r experiment && IFS= read -r task && IFS= read -r token && '+
  'exec "$bridge" chrome-relay --conversation "$url" --experiment "$experiment" --take-notice "$task" "$token"';

function sshArgs(host, command) {
  const remote=locateBridge+command;
  return ['-T','-oBatchMode=yes','-oConnectTimeout=10','-oServerAliveInterval=30',
    '-oServerAliveCountMax=3','--',hostName(host),remote];
}

export async function exchange(binding, experiment, request, signal, execute=run) {
  const url=conversation(binding.url);
  let input, command;
  if (request.operation==='take-notice') {
    if (![experiment,request.task,request.token].every(value=>typeof value==='string' && uuidRE.test(value)) ||
        /[\r\n]/.test(url)) throw Error('领取通知的标识无效。');
    input=[url,experiment,request.task,request.token,''].join('\n');
    command=claimCommand;
  } else {
    input=JSON.stringify({...request,url,experiment_id:experiment})+'\n';
    command='exec "$bridge" chrome-exchange';
  }
  const raw=await execute('/usr/bin/ssh',sshArgs(binding.host,command),{input,signal});
  const result=JSON.parse(raw);
  if (typeof result?.action!=='string') throw Error('服务器 Bridge 的回执格式无效。');
  return result;
}

// SSH carries one blocking event stream per conversation. Bodies and acknowledgements are JSON on stdin.
export async function subscribe(binding, signal, onReady, onNotice) {
  const child=spawn('/usr/bin/ssh',sshArgs(binding.host,'exec "$bridge" chrome-events'),{stdio:['pipe','pipe','ignore'],signal});
  const closed=new Promise(resolve=>{
    child.on('error',()=>resolve());
    child.once('close',resolve);
  });
  child.stdin.on('error',()=>{});
  const lines=createInterface({input:child.stdout,crlfDelay:Infinity});
  try {
    child.stdin.write(JSON.stringify({url:binding.url})+'\n');
    for await (const line of lines) {
      signal.throwIfAborted();
      if(line.length>8192) throw Error('Bridge 事件格式无效。');
      const event=JSON.parse(line);
      if(event.action==='listening') onReady();
      else if(event.action==='notice' && [event.experiment_id,event.task,event.token].every(x=>uuidRE.test(x))) {
        await onNotice(event);
        if(!child.stdin.destroyed) child.stdin.write(JSON.stringify({ack:event.token})+'\n');
      } else throw Error('Bridge 事件连接需要重新建立。');
    }
    throw Error('SSH 事件连接已断开。');
  } finally {
    lines.close();
    child.stdin.destroy();
    child.kill();
    await closed;
  }
}
