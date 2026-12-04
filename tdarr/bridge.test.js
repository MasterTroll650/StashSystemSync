const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const {run,pathTools} = require('./bridge');

async function fixture(t, {failComplete=false,busyOnce=false,dryPrepare=false}={}) {
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'sss-tdarr-test-'));
  const original=path.join(root,'Film.mkv');const working=path.join(root,'cache.mp4');
  const final=path.join(root,'Film.mp4');const token='a'.repeat(32);
  await fs.writeFile(original,'original-data');await fs.writeFile(working,'encoded-video');
  const calls=[];let phase='prepared';
  const server=http.createServer(async(req,res)=>{
    let data='';for await (const chunk of req)data+=chunk;
    const body=JSON.parse(data);const args=body.variables.args;calls.push(args.mode);
    assert.equal(req.headers.apikey,'test-only');
    let output={token,phase,scene_id:'1',final_path:final};
    if(args.mode==='tdarr_prepare') {
      assert.equal(args.original_path,original);assert.equal(args.job_key.length,64);
      if(busyOnce && calls.filter(x=>x==='tdarr_prepare').length===1) {
        res.end(JSON.stringify({data:{runPluginOperation:{busy:true}}}));return;
      }
      if(dryPrepare) {
        res.end(JSON.stringify({data:{runPluginOperation:{dry_run:true}}}));return;
      }
    }
    if(args.mode==='tdarr_complete') {
      assert.equal(args.health_ok,true);
      assert.equal(await fs.readFile(original,'utf8'),'original-data');
      assert.equal(await fs.readFile(args.output_path,'utf8'),'encoded-video');
      if(failComplete){res.writeHead(503);res.end('{}');return;}
      // Simulated server adoption; the Node bridge itself never deletes source.
      await fs.unlink(original);await fs.rename(args.output_path,final);phase='done';output.phase=phase;
    }
    if(args.mode==='tdarr_cancel')phase='cancelled';
    output.phase=phase;
    res.setHeader('content-type','application/json');res.end(JSON.stringify({data:{runPluginOperation:output}}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(async()=>{
    server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
    await fs.rm(root,{recursive:true,force:true});
  });
  const args={inputFileObj:{_id:original},originalLibraryFile:{_id:original},variables:{},
    userVariables:{global:{stashGraphqlUrl:`http://127.0.0.1:${server.address().port}/graphql`,stashApiKey:'test-only'}},jobLog(){}};
  return {args,original,working,final,root,calls,token};
}

test('prepare reserves first; publisher retains original until adoption and repeats without copying again',async t=>{
  const f=await fixture(t);let result=await run(f.args,'prepare');
  assert.equal(result.outputNumber,1);assert.deepEqual(f.calls,['tdarr_prepare']);
  f.args.variables=result.variables;f.args.inputFileObj._id=f.working;
  result=await run(f.args,'publish');
  assert.equal(result.outputFileObj._id,f.final.replace(/\\/g,'/'));
  assert.equal(await fs.readFile(f.final,'utf8'),'encoded-video');
  assert.equal(await fs.readFile(f.working,'utf8'),'encoded-video');
  const names=await fs.readdir(f.root);assert.ok(!names.some(n=>n.includes('__sss_tdarr_')));
  await run(f.args,'publish');
  assert.equal(f.calls.filter(v=>v==='tdarr_complete').length,1);
  assert.ok(!(await fs.readdir(f.root)).some(n=>n.includes('__sss_tdarr_')));
});

test('API failure after publishing leaves original and valid output available for review',async t=>{
  const f=await fixture(t,{failComplete:true});const prepared=await run(f.args,'prepare');
  f.args.variables=prepared.variables;f.args.inputFileObj._id=f.working;
  await assert.rejects(run(f.args,'publish'),/HTTP 503/);
  assert.equal(await fs.readFile(f.original,'utf8'),'original-data');
  assert.equal(await fs.readFile(path.join(f.root,`Film.__sss_tdarr_${f.token}.mp4`),'utf8'),'encoded-video');
});

test('staging collision never overwrites files or submits completion',async t=>{
  const f=await fixture(t);f.args.variables=(await run(f.args,'prepare')).variables;
  const staging=path.join(f.root,`Film.__sss_tdarr_${f.token}.mp4`);await fs.writeFile(staging,'someone else');
  f.args.inputFileObj._id=f.working;
  await assert.rejects(run(f.args,'publish'),/collision/);
  assert.equal(await fs.readFile(staging,'utf8'),'someone else');
  assert.equal(await fs.readFile(f.original,'utf8'),'original-data');
  assert.ok(!f.calls.includes('tdarr_complete'));
});

test('cancel releases only an unpublished reservation and never deletes files',async t=>{
  const f=await fixture(t);f.args.variables=(await run(f.args,'prepare')).variables;
  await run(f.args,'cancel');assert.ok(f.calls.includes('tdarr_cancel'));
  assert.equal(await fs.readFile(f.original,'utf8'),'original-data');
});

test('guard skips staging files without any API access, with Windows and POSIX path support',async()=>{
  for(const name of [`Z:\\Media\\Film.__sss_tdarr_${'a'.repeat(32)}.mp4`,`/media/Film.__sss_tdarr_${'a'.repeat(32)}.mp4`]){
    assert.equal((await run({inputFileObj:{_id:name}},'guard')).outputNumber,2);
  }
  assert.equal((await run({inputFileObj:{_id:'/media/Film.mp4'}},'guard')).outputNumber,1);
  assert.equal(pathTools('Z:\\Media').sep,'\\');
});

test('missing configuration aborts before transcoding',async t=>{
  const f=await fixture(t);f.args.userVariables={global:{}};
  await assert.rejects(run(f.args,'prepare'),/Configure Tdarr/);
  assert.equal(await fs.readFile(f.original,'utf8'),'original-data');
});

test('busy organizer is retried before an encoder can start',async t=>{
  const f=await fixture(t,{busyOnce:true});
  const result=await run(f.args,'prepare');
  assert.equal(result.outputNumber,1);
  assert.equal(f.calls.filter(v=>v==='tdarr_prepare').length,2);
  assert.equal(await fs.readFile(f.original,'utf8'),'original-data');
  assert.ok(!f.calls.includes('tdarr_complete'));
});

test('Stash dry run blocks the encoding branch without creating output',async t=>{
  const f=await fixture(t,{dryPrepare:true});
  await assert.rejects(run(f.args,'prepare'),/did not reserve/);
  assert.ok(!(await fs.readdir(f.root)).some(n=>n.includes('__sss_tdarr_')));
  assert.equal(await fs.readFile(f.original,'utf8'),'original-data');
});

test('VR filter bypasses older video and only flags Full HD+ 2:1 candidates', async () => {
  const vr = require('./vr.js');
  const cases = [[720,576,1],[1440,1080,1],[1280,1024,1],[1280,640,1],
    [1920,960,1],[2048,1024,1],[1920,1080,1],[1080,1920,1],
    [3840,2160,1],[2560,1080,1],[4096,2160,1],[2160,1080,2],
    [3840,1920,2],[5760,2880,2],[3840,1950,2],[3840,2000,1],
    [0,1080,3],[-1,1080,3],[NaN,1080,3],[Infinity,1080,3]];
  for(const [width,height,expected] of cases) {
    const args = {inputFileObj:{_id:'test',ffProbeData:{streams:[{codec_type:'video',width,height}]}},variables:{kept:true}};
    const result = await vr(args);
    assert.equal(result.outputNumber,expected,`${width}x${height}`);
    assert.equal(result.inputFileObj, undefined);
    assert.equal(result.outputFileObj,args.inputFileObj);
    assert.equal(result.variables,args.variables);
  }
  assert.equal((await vr({inputFileObj:{},variables:{}})).outputNumber,3);
});

test('media detection recognizes audio-first video without treating audio-only covers as video', async () => {
  const detect = require('./media.js');
  const video = {codec_type:'video',codec_name:'wmv3',width:640,height:480};
  const audio = {codec_type:'audio',codec_name:'wmav2'};
  const cases = [[[audio,video],1,'video',1],[[video,audio],1,'video',0],
    [[audio],2,'audio',undefined],[[audio,{...video,disposition:{attached_pic:1}}],2,'audio',undefined],
    [[],3,'other',undefined]];
  for(const [streams,number,medium,index] of cases) {
    const args = {inputFileObj:{_id:'test.wmv',fileMedium:'audio',ffProbeData:{streams}},variables:{keep:true}};
    const result = await detect(args);
    assert.equal(result.outputNumber,number);
    assert.equal(result.outputFileObj.fileMedium,medium);
    assert.equal(result.outputFileObj.videoStreamIndex,index);
    assert.equal(result.outputFileObj._id,args.inputFileObj._id);
    assert.equal(result.variables,args.variables);
    assert.equal(args.inputFileObj.fileMedium,'audio');
  }
});

test('bridge returns both Windows path fields with slashes for Tdarr node-to-server translation', async () => {
  const {run} = require('./bridge.js');
  const args = {inputFileObj:{_id:'Z:\\media\\whisparr\\import\\Film.mp4',file:'Z:\\cache\\old.mp4'},variables:{}};
  const result = await run(args,'guard');
  assert.equal(result.outputFileObj._id,'Z:/media/whisparr/import/Film.mp4');
  assert.equal(result.outputFileObj.file,result.outputFileObj._id);
  assert.equal(result.outputFileObj._id.replace('Z:/media/whisparr','/mnt/media/whisparr'),'/mnt/media/whisparr/import/Film.mp4');
});
