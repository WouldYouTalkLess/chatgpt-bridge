import { endpoint, MonitorClient } from './monitor-client.mjs';
import { Completions, overview, snapshotText } from './monitor-model.mjs';

export async function startMonitor(orca, createClient = target => new MonitorClient(target)) {
  let current, timer, settingsRevision = 0, stopped = false;
  const state = () => current?.view || {host:'', enabled:false, error:'正在读取设置', snapshot:null};
  function publish() {
    if (!stopped) orca.panels.post('monitor.changed',state(),{panel:'monitor'});
  }

  async function notify(title,body) {
    const result = await orca.host.call('notifications.show',{title,body});
    if (!result?.delivered) throw Error('Orca 未能提交桌面通知，请检查 macOS 通知设置。');
  }
  function schedule(session) {
    clearTimeout(timer);
    if (session === current && !stopped && session.client && session.view.enabled) {
      timer = setTimeout(() => refresh(session).catch(()=>{}),session.interval);
      timer.unref?.();
    }
  }
  function refresh(session = current) {
    if (!session?.client || stopped) return Promise.reject(Error(state().error || '尚未连接。'));
    if (session.pending) return session.pending;
    clearTimeout(timer);
    session.pending = (async () => {
      try {
        const snapshot = overview(await session.client.snapshot());
        if (session !== current || stopped) throw Error('监控来源已更改。');
        if (!session.view.snapshot || Date.parse(snapshot.at) >= Date.parse(session.view.snapshot.at)) {
          session.view.snapshot = snapshot;
        }
        session.view.error = '';
        const alerts = session.tracker.update(snapshot);
        publish();
        for (const row of alerts) {
          if (!session.notifications || !session.view.enabled || current !== session || stopped) break;
          try {
            await notify('GPT Bridge · ' + (row.kind === 'task' ? '任务' : '作业') + row.label,
              row.title + ' · ' + session.view.host);
            session.view.notifyError = '';
          } catch { session.view.notifyError = '完成提醒投递失败，请检查 Orca 的通知权限。'; }
        }
        if (alerts.length && session === current) publish();
        return session.view.snapshot;
      } catch (error) {
        if (session === current && !stopped) {
          session.view.error = error.message;
          publish();
        }
        throw error;
      } finally {
        session.pending = null;
        if (!session.view.enabled) session.client.disconnect();
        if (current === session && !stopped) schedule(session);
      }
    })();
    return session.pending;
  }

  async function configure() {
    const revision = ++settingsRevision;
    const settings = await orca.settings.get();
    if (stopped || revision !== settingsRevision) return;
    let target, error = '';
    try { target = endpoint(settings); } catch (e) { error = e.message; }
    const enabled = settings.monitorEnabled !== false;
    const key = JSON.stringify([target,enabled,error]);
    const changed = current?.key !== key;
    if (changed) {
      clearTimeout(timer);
      current?.client?.disconnect();
      current = {key,client:target && createClient(target),tracker:new Completions(),
        view:{host:target?.label || '',enabled,error,notifyError:'',snapshot:null}};
    }
    current.notifications = settings.monitorNotifications !== false;
    current.interval = 1000 * Math.min(86400,Math.max(1,Number(settings.monitorInterval) || 5));
    publish();
    if (!enabled || !target) return;
    if (changed) void refresh().catch(()=>{});
    else if (!current.pending) schedule(current);
  }
  const changed = orca.settings.onDidChange(({key})=>{
    if (key === 'sshHost' || key.startsWith('monitor')) void configure().catch(()=>{});
  });
  const stop = () => {
    stopped = true;
    changed.dispose();
    clearTimeout(timer);
    current?.client?.disconnect();
  };
  orca.panels.handle('monitor.state',state);
  orca.panels.handle('monitor.refresh',async()=>{await refresh(); return state();});
  orca.panels.handle('monitor.once',async()=>snapshotText(await refresh()));
  orca.panels.handle('monitor.testNotification',async()=>{
    await notify('GPT Bridge','Orca 任务完成提醒测试');
    orca.log('已向 macOS 提交测试通知。');
    return '测试通知已提交至 macOS。';
  });
  try { await configure(); } catch (error) { stop(); throw error; }
  return stop;
}
