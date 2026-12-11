const active = new Set(['queued','running','starting','cancelling']);
const finished = new Set(['succeeded','failed','cancelled','interrupted','abandoned','timed_out']);
const labels = {queued:'排队',running:'运行中',starting:'启动中',cancelling:'取消中',succeeded:'已完成',
  failed:'失败',cancelled:'已取消',interrupted:'已中断',abandoned:'已中断',timed_out:'超时'};
const tools = {commandExecution:'执行命令',fileChange:'修改文件',webSearch:'搜索网页',
  mcpToolCall:'调用 MCP 工具',dynamicToolCall:'调用工具',imageView:'查看图片'};

function clean(value) {
  return String(value ?? '').replace(/\s+/gu,' ').replace(/[\p{Cc}\p{Cf}]/gu,'').trim();
}
const millis = value => Date.parse(value) || 0;
function byActivity(a,b) {
  return Number(b.active) - Number(a.active) || millis(b.updated) - millis(a.updated) || a.key.localeCompare(b.key);
}

function item(kind, id, raw, title) {
  return {key:kind + ':' + id, id, kind, title:clean(title), project:clean(raw.project_name),
    status:raw.status || '', label:labels[raw.status] || '未知', active:active.has(raw.status),
    updated:raw.last_activity_at || raw.updated_at || '', finished:raw.finished_at || '', children:[]};
}

// Accept both the current Bridge projection and the older Console's split lists.
export function overview(raw) {
  const tasks = new Map(), jobs = new Map();
  for (const group of [raw.recent_tasks,raw.workflow_tasks,raw.active_tasks,raw.tasks]) {
    for (const task of group || []) {
      if (!task.task_id) continue;
      const row = item('task',task.task_id,task,task.task_title || ('Task ' + task.task_id.slice(0,8)));
      const {message,tool} = task.activity || {};
      if (message?.text) row.message = {at:message.at,text:clean(message.text)};
      if (tool) row.tool = {at:tool.at,text:([({started:'开始',completed:'结束'})[tool.phase],
        tools[tool.type] || '工具'].filter(Boolean).join(' · '))};
      tasks.set(task.task_id,row);
      for (const job of task.jobs || []) jobs.set(job.job_id,{...job,parent_task_id:task.task_id});
    }
  }
  for (const job of [...raw.recent_jobs || [], ...raw.active_jobs || []]) {
    const prev = jobs.get(job.job_id);
    jobs.set(job.job_id,{...prev,...job,parent_task_id:job.parent_task_id || prev?.parent_task_id});
  }
  const standalone = [];
  for (const job of jobs.values()) {
    if (!job.job_id) continue;
    const row = item('job',job.job_id,job,job.job_id.slice(0,8));
    if (job.exit_code != null) row.exitCode = job.exit_code;
    const parentId = job.parent_task_id;
    if (!parentId) {
      row.title = clean(job.task_title) || row.title;
      standalone.push(row);
      continue;
    }
    let parent = tasks.get(parentId);
    if (!parent) {
      parent = item('task',parentId,{project_name:row.project,updated_at:row.updated},
        job.task_title || ('Task ' + parentId.slice(0,8)));
      tasks.set(parentId,parent);
    }
    if (!parent.status && millis(row.updated) > millis(parent.updated)) parent.updated = row.updated;
    row.project ||= parent.project;
    parent.children.push(row);
    parent.active ||= row.active;
  }
  const rows = [...tasks.values(),...standalone].sort(byActivity);
  for (const row of rows) row.children.sort(byActivity);
  return {at:raw.snapshot_at, tasks:raw.active_tasks_count ?? [...tasks.values()].filter(t=>active.has(t.status)).length,
    jobs:raw.active_jobs_count ?? [...jobs.values()].filter(j=>active.has(j.status)).length,
    truncated:!!raw.truncated,rows};
}

function flatRows(snapshot) {
  return snapshot.rows.flatMap(task => [task,...task.children.map(job=>({...job,title:task.title+' · '+job.title}))]);
}

export function snapshotText(snapshot) {
  return flatRows(snapshot).sort(byActivity).map(row =>
    [row.kind==='task'?'任务':'作业',row.label,row.title,row.key].join('  ')).join('\n');
}

export class Completions {
  last = 0;
  seen = new Map();
  update(snapshot) {
    const at = millis(snapshot.at);
    if (at <= this.last) return [];
    const alerts = [];
    for (const row of flatRows(snapshot)) {
      const prior = this.seen.get(row.key);
      if (this.last && finished.has(row.status) && (active.has(prior) ||
          (prior === undefined && millis(row.finished || row.updated) > this.last))) alerts.push(row);
      if (active.has(row.status) || finished.has(row.status)) this.seen.set(row.key,row.status);
    }
    this.last = at;
    return alerts;
  }
}
