import {after,before,test} from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import {Miniflare,convertV4MiniflareOptions} from 'miniflare';
// The workerd runtime, not node: it rejects fetch options node accepts (redirect:'error').
const id='a'.repeat(32), alias='yael', token='host-secret';
let mf, upstream=[], reply=()=>Response.json({accepted:true});
before(async()=>{
  mf=new Miniflare(convertV4MiniflareOptions({modules:true,
    script:(await readFile(new URL('../dist/index.js',import.meta.url),'utf8'))+`
      export class TestFleetRegistry extends FleetRegistry {
        async seed(host) { return this.serialize(()=>this.ctx.storage.put('host:'+host.machine_id,host)); }
      }`,compatibilityDate:'2026-10-11',
    durableObjects:{REGISTRY:{className:'TestFleetRegistry',useSQLite:true}},
    bindings:{OPERATIONS_PUBLIC_HOSTS:JSON.stringify([{machine_id:id,alias}]),OPERATIONS_INGEST_TOKEN:'telemetry-only'},
    outboundService:async req=>{upstream.push({url:req.url,auth:req.headers.get('Authorization'),bytes:(await req.text()).length});return reply();},
  }));
  const ns=await mf.getDurableObjectNamespace('REGISTRY');
  await ns.get(ns.idFromName('fleet')).seed({machine_id:id,hash:createHash('sha256').update(token).digest('hex'),revoked:false});
});
after(async()=>await mf?.dispose());
const slot=i=>({slot:i,instance_id:'f'.repeat(16),runner_id:String(1000+i),runner_name:'r'.repeat(100),phase:'p'.repeat(40),busy:true,
  started_at:'2026-11-06T00:00:00Z',vcpus:4,memory_gib:16,compiler:{observed_at:null,waiting_now:0,running_now:1,completed:9,oldest_wait:0,wait_seconds:1.5,run_seconds:20.25,lost:0}});
const drive=device=>({device,writes_per_second:120.5,write_mib_per_second:3.2,write_latency_ms:0.418,reads_per_second:0,read_mib_per_second:0,read_latency_ms:null,utilization:0.25,in_flight:2});
const frame=(n=1)=>({schema:'tauceti.operations.hosts-update/v1',source:{id:'11111111-1111-4111-8111-111111111111',epoch:1,sequence:1},observed_at:'2026-11-06T00:00:00Z',hosts:[{
  machine_id:id,alias,observed_at:'2026-11-06T00:00:00Z',transport_at:null,connected:true,coverage:'observed',source_revision:'',controller_error:false,ci_enabled:true,workers_enabled:true,ci_max_jobs:4,worker_limit:8,
  resources:{cpus:16,memory_total:1e10,memory_available:1e9},cpu_idle_fraction:0.5,memory_pressure:false,compiler:{observed_at:null,waiting_guests:0,guests:1,healthy:true},
  slots:Array.from({length:n},(_,i)=>slot(i)),workers:Array.from({length:n},(_,i)=>({id:'w'.repeat(99)+(i%10),state:'s'.repeat(40),alive:true,observed_at:'2026-11-06T00:00:00Z'})),
  slots_truncated:false,workers_truncated:false,
  worker_tasks:{current:40,maximum:null,peak:6666,rejected:3,new_rejections:0,sample_seconds:15,last_rejection_at:null},
  drive_io:{observed_at:'2026-11-06T00:00:00.123456Z',interval_seconds:60,drives:Array.from({length:n>1?32:2},(_,i)=>drive('sd'+'abcdefghijklmnopqrstuvwxyz'[i%26]))}}]});
const post=value=>mf.dispatchFetch('https://fleet.taucetiproject.org/v1/monitoring',{method:'POST',body:JSON.stringify(value),headers:{Authorization:'Bearer '+token,'X-Fleet-Machine':id}});

test('the broker forwards a public observation to the receiver from workerd',async()=>{
  upstream=[];reply=()=>Response.json({accepted:true});
  const response=await post(frame());
  assert.equal(response.status,200,await response.clone().text());
  assert.equal(upstream.length,1);
  assert.equal(upstream[0].url,'https://ci-data.taucetiproject.org/ingest/operations/host');
  assert.equal(upstream[0].auth,'Bearer telemetry-only');
});

test('a receiver redirect is not followed and is reported unavailable',async()=>{
  upstream=[];reply=()=>new Response(null,{status:302,headers:{Location:'https://example.invalid/'}});
  assert.equal((await post(frame())).status,503);
  assert.equal(upstream.length,1);
});

test('a host at the row limits (ASCII names) fits the monitoring body limit; a larger body does not',async()=>{
  upstream=[];reply=()=>Response.json({accepted:true});
  const largest=frame(128);
  assert.ok(JSON.stringify(largest).length>64000);
  assert.equal((await post(largest)).status,200);
  const oversized=frame(128);oversized.hosts[0].slots.forEach(s=>{s.runner_name='r'.repeat(300);});
  oversized.hosts[0].workers.forEach(w=>{w.state='s'.repeat(300);});
  assert.ok(JSON.stringify(oversized).length>128000);
  const forwarded=upstream.length;
  assert.equal((await post(oversized)).status,413);
  assert.equal(upstream.length,forwarded);
  const other=await mf.dispatchFetch('https://fleet.taucetiproject.org/v1/runners',{method:'POST',body:'x'.repeat(20000)});
  assert.equal(other.status,413);
});
