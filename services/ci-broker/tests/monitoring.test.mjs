import { test } from 'node:test';
import assert from 'node:assert/strict';
import { telemetry } from '../src/monitoring.mjs';
const id='a'.repeat(32), alias='yael', token='host-secret';
const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(token)))).map(v=>v.toString(16).padStart(2,'0')).join('');
const host={machine_id:id,alias,observed_at:null,transport_at:null,connected:true,coverage:'unavailable',source_revision:'',controller_error:false,ci_enabled:null,workers_enabled:null,ci_max_jobs:null,worker_limit:null,
 resources:{cpus:null,memory_total:null,memory_available:null},cpu_idle_fraction:null,memory_pressure:null,compiler:{observed_at:null,waiting_guests:null,guests:null,healthy:false},slots:[],workers:[],slots_truncated:false,workers_truncated:false};
const frame={schema:'tauceti.operations.hosts-update/v1',source:{id:crypto.randomUUID(),epoch:1,sequence:1},observed_at:'2026-11-06T00:00:00Z',hosts:[host]};
function request(value=frame,auth=token){return new Request('https://broker/v1/monitoring',{method:'POST',headers:{Authorization:'Bearer '+auth,'X-Fleet-Machine':id},body:JSON.stringify(value)});}
test('host telemetry keeps enrollment credential at broker and never reads GitHub',async t=>{
 let forwarded;
 t.mock.method(globalThis,'fetch',async (url,options)=>{forwarded={url,options};return Response.json({accepted:true});});
 const env={OPERATIONS_PUBLIC_HOSTS:JSON.stringify([{machine_id:id,alias}]),OPERATIONS_INGEST_TOKEN:'telemetry-only'};
 const storage={get:async()=>({machine_id:id,hash,revoked:false})};
 const detailed=structuredClone(frame);
 detailed.hosts[0].capacity_context={observed_at:null,scope:'organization_all_workflow_jobs',coverage:'unavailable',observer_error:false,running_jobs:{github:null,namespace:null,'self-hosted':null}};
 detailed.hosts[0].admission={ci_kinds:['pr','staging'],staging_slots:1,memory_budget_gib:64,reservation_error:false};
 detailed.hosts[0].activity={observed_at:null,window_hours:24,finished_rounds:8,failed_rounds:1,unknown_rounds:2};
 detailed.hosts[0].worker_memory={working_set:123,charged:456,maximum:null,high:800,swap:0,oom_kill:2,stall_some:0.1,stall_full:null};
 detailed.hosts[0].worker_admission={state:'paused',reason:'memory_reserve'};
 detailed.hosts[0].ci_cooldown={until:'2026-11-06T01:00:00Z'};
 assert.equal((await telemetry(request(detailed),env,storage)).status,200);
 assert.equal(forwarded.url,'https://ci-data.taucetiproject.org/ingest/operations/host');
 assert.equal(forwarded.options.headers.Authorization,'Bearer telemetry-only');
 assert.ok(!JSON.stringify(forwarded).includes(token));
 const bad=structuredClone(frame);bad.hosts[0].private_path='/private/credential';
 forwarded=null;assert.equal((await telemetry(request(bad),env,storage)).status,400);assert.equal(forwarded,null);
 const privateMemory=structuredClone(detailed);privateMemory.hosts[0].worker_memory.cgroup='/private/credential';
 assert.equal((await telemetry(request(privateMemory),env,storage)).status,400);
 const privateReason=structuredClone(detailed);privateReason.hosts[0].worker_admission.reason='/private/credential';
 assert.equal((await telemetry(request(privateReason),env,storage)).status,400);
 assert.equal((await telemetry(request(frame,'wrong'),env,storage)).status,401);
 const other=structuredClone(frame);other.hosts[0].machine_id='b'.repeat(32);
 assert.equal((await telemetry(request(other),env,storage)).status,400);
});

test('worker task counts and drive rates are public only in their numeric, kernel-named form',async t=>{
 let forwarded;
 t.mock.method(globalThis,'fetch',async (url,options)=>{forwarded={url,options};return Response.json({accepted:true});});
 const env={OPERATIONS_PUBLIC_HOSTS:JSON.stringify([{machine_id:id,alias}]),OPERATIONS_INGEST_TOKEN:'telemetry-only'};
 const storage={get:async()=>({machine_id:id,hash,revoked:false})};
 const drive=(device)=>({device,writes_per_second:120.5,write_mib_per_second:3.2,write_latency_ms:0.418,reads_per_second:0,read_mib_per_second:0,read_latency_ms:null,utilization:0.25,in_flight:2});
 const full=structuredClone(frame);
 full.hosts[0].worker_tasks={current:4100,maximum:null,peak:6666,rejected:3,new_rejections:0,sample_seconds:15.02,last_rejection_at:1797400000.5};
 full.hosts[0].drive_io={observed_at:'2026-11-06T00:00:00.123456Z',interval_seconds:60.1,drives:['nvme0n1','sda','md127','dm-0','vdb','xvda','dm-10000','md1048575','nvme12n3','sdaaa',null].map(drive)};
 const status=async value=>{forwarded=null;const response=await telemetry(request(value),env,storage);return response.status;};
 assert.equal(await status(full),200);
 assert.deepEqual(JSON.parse(forwarded.options.body).hosts[0].drive_io,full.hosts[0].drive_io);
 const unknown=structuredClone(full);unknown.hosts[0].worker_tasks={current:null,maximum:null,peak:null,rejected:null,new_rejections:null,sample_seconds:null,last_rejection_at:null};unknown.hosts[0].drive_io=null;
 assert.equal(await status(unknown),200);
 const mutate=[
  v=>{v.worker_tasks.cgroup='/sys/fs/cgroup/user.slice';},
  v=>{v.worker_tasks.current=1.5;},
  v=>{v.worker_tasks.rejected=-1;},
  v=>{v.worker_tasks.peak='6666';},
  v=>{v.worker_tasks.sample_seconds=-1;},
  v=>{v.drive_io.drives[0].device='nvme0n1p2';},
  v=>{v.drive_io.drives[0].device='/dev/disk/by-id/nvme-Samsung_SSD_990_S7KG';},
  v=>{v.drive_io.drives[0].device='loop0';},
  v=>{v.drive_io.drives[0].device='SDA';},
  v=>{v.drive_io.drives[0].device='dm-0001';},
  v=>{v.drive_io.drives[0].device='nvme0n0';},
  v=>{v.drive_io.drives[0].write_latency_ms=1e19;},
  v=>{v.drive_io.observed_at='2026-12-01 (private serial 123)';},
  v=>{v.drive_io.observed_at='2026-12-01T00:00:00+11:00';},
  v=>{v.drive_io.drives[0].serial='S7KGNJ0W';},
  v=>{v.drive_io.drives[0].utilization=1.5;},
  v=>{v.drive_io.drives[0].in_flight=0.5;},
  v=>{v.drive_io.drives[0].write_latency_ms='slow';},
  v=>{v.drive_io.mountpoints=['/home'];},
  v=>{v.drive_io.observed_at='yesterday';},
  v=>{v.drive_io.drives=Array.from({length:33},()=>drive('sda'));},
  v=>{v.drive_io.drives={};},
 ];
 for (const change of mutate) {
  const bad=structuredClone(full);change(bad.hosts[0]);
  assert.equal(await status(bad),400,change.toString());assert.equal(forwarded,null);
 }
});

test('ordinary enable discovers its public alias from broker policy without GitHub or a second token',async t=>{
 let fetches=0;t.mock.method(globalThis,'fetch',async()=>{fetches++;throw new Error('policy must be local');});
 const env={OPERATIONS_PUBLIC_HOSTS:JSON.stringify([{machine_id:id,alias}]),OPERATIONS_INGEST_TOKEN:'relay'};
 const storage={get:async()=>({machine_id:id,hash,revoked:false})};
 const req=new Request('https://broker/v1/monitoring-policy',{headers:{Authorization:'Bearer '+token,'X-Fleet-Machine':id}});
 const response=await telemetry(req,env,storage);assert.equal(response.status,200);
 assert.deepEqual(await response.json(),{enabled:true,alias,interval_seconds:15});assert.equal(fetches,0);
});
