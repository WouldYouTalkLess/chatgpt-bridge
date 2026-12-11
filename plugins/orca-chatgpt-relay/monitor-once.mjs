// Scriptable equivalent of the panel's single snapshot, for existing shell workflows.
import { parseArgs } from 'node:util';
import { MonitorClient, endpoint } from './monitor-client.mjs';
import { overview, snapshotText } from './monitor-model.mjs';

let client;
try {
  const {values} = parseArgs({options:{once:{type:'boolean'},host:{type:'string'},
    local:{type:'string'},launcher:{type:'string'}}});
  if (Boolean(values.host) === Boolean(values.local)) throw Error('请指定 --host SSH_ALIAS 或 --local ABSOLUTE_PATH。');
  client = new MonitorClient(endpoint({monitorHost:values.host,monitorLocal:values.local,monitorLauncher:values.launcher}));
  const output = snapshotText(overview(await client.snapshot()));
  if (output) console.log(output);
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
} finally { client?.disconnect(); }
