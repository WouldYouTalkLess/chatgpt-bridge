import { spawn } from 'node:child_process';
import { isAbsolute } from 'node:path';
import { hostName } from './transport.mjs';

const maxFrame = 256 * 1024;

export function endpoint(settings) {
  const local = settings.monitorLocal || '';
  if (local) {
    if (!isAbsolute(local) || local.includes('\0')) throw Error('本机监控程序需要使用绝对路径。');
    return {label:'本机', file:local, args:[]};
  }
  const host = hostName(settings.monitorHost || settings.sshHost || '82');
  const launcher = settings.monitorLauncher || '';
  if (launcher && !/^gpt-bridge-console-mcp(?:[-.][a-zA-Z0-9]+)*$/.test(launcher))
    throw Error('请填写有效的旧版 Console 启动器名称。');
  const remote = launcher ? 'exec "$HOME/.local/bin/' + launcher + '"' :
    'exec "$HOME/.local/bin/codex-chatgpt-bridge" monitor-stdio';
  return {label:host, file:'/usr/bin/ssh', args:['-T','-o','BatchMode=yes','-o','ConnectTimeout=5',
    '-o','StrictHostKeyChecking=yes','-o','ForwardAgent=no','-o','ClearAllForwardings=yes',
    '-o','ControlPath=none','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=2','--',host,remote]};
}

// One sequential JSON-RPC session for both scheduled and manual reads.
export class MonitorClient {
  constructor(target) { this.target = target; }

  connect() {
    const child = spawn(this.target.file, this.target.args, {stdio:['pipe','pipe','ignore']});
    const session = {child, seq:0, pending:null};
    this.session = session;
    let buffer = Buffer.alloc(0);
    const fail = message => this.disconnect(session, Error(message));
    child.on('error', () => fail('监控程序无法启动，请检查路径。'));
    child.on('exit', () => fail('连接已关闭，请检查 SSH 和服务器上的 Bridge。'));
    child.stdin.on('error', () => fail('监控连接写入失败。'));
    child.stdout.on('error', () => fail('监控连接读取失败。'));
    child.stdout.on('end', () => fail('服务器已关闭监控连接。'));
    child.stdout.on('data', chunk => {
      if (this.session !== session) return;
      buffer = Buffer.concat([buffer, chunk]);
      let end;
      while ((end = buffer.indexOf(10)) >= 0) {
        if (end > maxFrame) return fail('监控快照过大。');
        let frame;
        try { frame = JSON.parse(buffer.subarray(0,end)); }
        catch { return fail('监控入口返回了无法识别的数据。'); }
        buffer = buffer.subarray(end + 1);
        if (!frame || frame.jsonrpc !== '2.0') return fail('监控协议不匹配。');
        if (!('id' in frame)) continue;
        if (!session.pending || frame.id !== session.seq || !('result' in frame))
          return fail('监控请求和回复不匹配。');
        session.pending.resolve(frame.result);
        session.pending = null;
      }
      if (buffer.length > maxFrame) fail('监控快照过大。');
    });
    return session;
  }

  disconnect(session = this.session, error = Error('监控连接已结束。')) {
    if (!session || this.session !== session) return;
    this.session = null;
    session.pending?.reject(error);
    session.pending = null;
    session.child.stdin.destroy();
    session.child.kill();
  }

  async call(session, method, params, timeout) {
    if (session !== this.session) throw Error('监控连接已结束。');
    const timer = setTimeout(() => this.disconnect(session, Error('监控请求超时。')), timeout);
    try {
      return await new Promise((resolve, reject) => {
        session.pending = {resolve, reject};
        session.child.stdin.write(JSON.stringify({jsonrpc:'2.0',id:++session.seq,method,params}) + '\n');
      });
    } finally { clearTimeout(timer); }
  }

  async snapshot() {
    let session = this.session;
    try {
      if (!session) {
        session = this.connect();
        const hello = await this.call(session, 'initialize', {protocolVersion:'2025-11-25',
          capabilities:{},clientInfo:{name:'orca-bridge-monitor',version:'1.2.1'}}, 8000);
        if (!['codex-chatgpt-bridge','gpt-bridge-console'].includes(hello?.serverInfo?.name))
          throw Error('端点没有返回 GPT Bridge 身份。');
        session.child.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n');
      }
      const reply = await this.call(session, 'tools/call', {name:'bridge_monitor_overview',arguments:{}}, 5000);
      if (reply?.isError || !Number.isFinite(Date.parse(reply?.structuredContent?.snapshot_at)))
        throw Error('Bridge 暂时无法提供有效的任务快照。');
      return reply.structuredContent;
    } catch (error) {
      this.disconnect(session);
      throw error;
    }
  }
}
