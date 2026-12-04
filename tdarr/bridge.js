'use strict';

const fs = require('node:fs');
const fsp = fs.promises;
const path = require('node:path');
const crypto = require('node:crypto');
const http = require('node:http');
const https = require('node:https');

function pathTools(value) {
  return /^[A-Za-z]:[\\/]|^\\\\/.test(value) ? path.win32 : path.posix;
}

function request(args, payload) {
  const settings = args.userVariables?.global || {};
  if (!settings.stashGraphqlUrl || !settings.stashApiKey) throw new Error('Configure Tdarr global variables stashGraphqlUrl and stashApiKey.');
  const url = new URL(settings.stashGraphqlUrl);
  if (!['http:', 'https:'].includes(url.protocol)) throw new Error('Invalid Stash URL protocol');
  const data = JSON.stringify({query: 'mutation($args:Map!){runPluginOperation(plugin_id:"StashSystemSync",args:$args)}', variables: {args: payload}});
  return new Promise((resolve, reject) => {
    const req = (url.protocol === 'https:' ? https : http).request(url, {
      method: 'POST', headers: {'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data), ApiKey: settings.stashApiKey}, timeout: 90000
    }, response => {
      let body = '';
      response.on('data', chunk => { body += chunk; });
      response.on('end', () => {
        try {
          if (response.statusCode !== 200) throw new Error('Stash HTTP ' + response.statusCode);
          const result = JSON.parse(body);
          const output = result.data?.runPluginOperation;
          if (result.errors || !output || output.error) throw new Error('Stash handover rejected; inspect Stash task logs.');
          resolve(output);
        } catch (error) { reject(error); }
      });
    });
    req.on('timeout', () => req.destroy(new Error('Stash handover request timed out')));
    req.on('error', () => reject(new Error('Stash handover connection failed')));
    req.end(data);
  });
}

async function hash(file) {
  const digest = crypto.createHash('sha256');
  for await (const chunk of fs.createReadStream(file)) digest.update(chunk);
  return digest.digest('hex');
}

async function run(args, action) {
  const variables = args.variables || {};
  variables.user = variables.user || {};
  const output = (file, number = 1) => {
    // Tdarr matches translated roots against forward-slash paths. Windows accepts
    // these too; win32.join otherwise leaves a node-only path in the server DB.
    const normalized = pathTools(file) === path.win32 ? file.replace(/\\/g, '/') : file;
    return {outputFileObj: {...args.inputFileObj, _id: normalized, file: normalized}, outputNumber: number, variables};
  };
  if (action === 'guard') {
    const file = args.inputFileObj._id;
    return output(file, /\.__sss_tdarr_[a-f0-9]{32}\./i.test(pathTools(file).basename(file)) ? 2 : 1);
  }
  if (action === 'prepare') {
    const original = args.originalLibraryFile._id;
    const stat = await fsp.stat(original);
    const key = crypto.createHash('sha256').update(JSON.stringify([original, stat.size, stat.mtimeMs])).digest('hex');
    let receipt;
    const deadline = Date.now()+5*60*1000;
    do {
      receipt = await request(args, {mode: 'tdarr_prepare', original_path: original, job_key: key});
      if(receipt.busy) {
        if(Date.now()>deadline)throw new Error('Stash organizer remained busy; encoding not started.');
        await new Promise(resolve=>setTimeout(resolve,2000));
      }
    } while(receipt.busy);
    if (receipt.dry_run || !receipt.token || receipt.phase==='cancelled') throw new Error('Stash did not reserve the source for transcoding.');
    variables.user.sssTdarr = {token: receipt.token, original};
    if(receipt.phase!=='prepared') {
      const completionDeadline=Date.now()+30*60*1000;
      while(receipt.phase!=='done') {
        if(receipt.failed || Date.now()>completionDeadline)throw new Error('Existing Stash transfer needs review; no second encode started.');
        await new Promise(resolve=>setTimeout(resolve,2000));
        receipt=await request(args,{mode:'tdarr_status',token:receipt.token});
      }
    }
    if (receipt.phase === 'done') {
      const tools=pathTools(original);
      const final=tools.join(tools.dirname(original),pathTools(receipt.final_path).basename(receipt.final_path));
      await fsp.access(final);
      await request(args,{mode:'tdarr_ack',token:receipt.token});
      return output(final, 2);
    }
    return output(args.inputFileObj._id);
  }
  const receipt = variables.user.sssTdarr;
  if (action === 'cancel') {
    if (receipt?.token) {
      try {
        const status = await request(args, {mode:'tdarr_status',token:receipt.token});
        if (status.phase === 'prepared') await request(args, {mode:'tdarr_cancel',token:receipt.token});
      } catch (_) { args.jobLog?.('Tdarr reservation retained for review; inspect Stash transfer status.'); }
    }
    return output(args.inputFileObj._id);
  }
  if (action !== 'publish' || !receipt?.token) throw new Error('Missing Stash transfer reservation');
  const current = args.inputFileObj._id;
  const original = receipt.original;
  const paths = pathTools(original);
  const extension = pathTools(current).extname(current).toLowerCase();
  if (!['.mp4','.mkv'].includes(extension) || paths.resolve(original) === paths.resolve(current)) throw new Error('A separate valid transcoded working file is required.');
  const parsed = paths.parse(original);
  const staging = paths.join(parsed.dir, parsed.name + '.__sss_tdarr_' + receipt.token + extension);
  const final = paths.join(parsed.dir, parsed.name + extension);
  const previous = await request(args, {mode:'tdarr_status',token:receipt.token});
  if (previous.phase === 'done') {
    await fsp.access(final);
    await request(args,{mode:'tdarr_ack',token:receipt.token});
    return output(final);
  }
  const stat = await fsp.stat(current);
  if (!stat.isFile() || !stat.size) throw new Error('Empty transcoded file');
  // Keep the original and the Tdarr working file. Only publish an exclusive copy.
  // The .partial file cannot be scanned as a video while it is being copied.
  let present = false;
  try { await fsp.access(staging); present = true; } catch (_) { /* not published yet */ }
  if (present) {
    if ((await fsp.stat(staging)).size !== stat.size || await hash(staging) !== await hash(current)) throw new Error('Staging collision; nothing overwritten');
  } else {
    const partial = staging + '.partial';
    await fsp.copyFile(current, partial, fs.constants.COPYFILE_EXCL);
    const handle = await fsp.open(partial, 'r+');
    try { await handle.sync(); } finally { await handle.close(); }
    try { await fsp.access(staging); throw new Error('Staging collision; original retained'); } catch (error) { if (error.code !== 'ENOENT') throw error; }
    await fsp.rename(partial, staging);
  }
  let status = await request(args, {mode:'tdarr_complete', token:receipt.token, output_path:staging, health_ok:true});
  const deadline = Date.now() + 30 * 60 * 1000;
  while (status.phase !== 'done') {
    if (status.failed || status.phase === 'cancelled' || Date.now() > deadline) throw new Error('Stash handover needs review; files and ticket retained.');
    await new Promise(resolve => setTimeout(resolve, 2000));
    status = await request(args, {mode:'tdarr_status',token:receipt.token});
  }
  // Server paths and worker paths may differ. Return the worker's final path.
  await fsp.access(final);
  await request(args,{mode:'tdarr_ack',token:receipt.token});
  args.jobLog?.('Stash handover completed; original scene ID=' + status.scene_id);
  return output(final);
}

module.exports = {run, pathTools};
