import {suspendHost} from './suspension.mjs';
import {telemetry} from './monitoring.mjs';
import { DurableObject } from 'cloudflare:workers';
import {GitHub, UpstreamError} from './github.mjs';
import {logFailure,sanitized} from './failure.mjs';
import {MAX_JOBS,SPECIAL_GROUPS,capacity,hostKinds,runnerKinds,groupFor,hostGroups,slots,labels} from './capacity.mjs';
import {RegistrationRecovery,diagnosis,STUCK_AFTER} from './recovery.mjs';

const HEADERS = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
  'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy': "frame-ancestors 'none'"};
const ORG = 'TauCetiProject';
const APP = 'tauceti-fleet';
const REQUEST_BURST = 32;
function json(value, status=200) {
  return Response.json(value, {status, headers: HEADERS});
}
function html(value, status=200) {
  return new Response('<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'+value,
    {status, headers: {...HEADERS, 'Content-Type': 'text/html; charset=utf-8'}});
}
function escape(value) {
  return value.replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;');
}
async function digest(value) {
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value))))
    .map(v=>v.toString(16).padStart(2, '0')).join('');
}
async function authenticates(req, token) {
  const header = req.headers.get('Authorization') || '';
  return Boolean(token && header.startsWith('Bearer ') &&
    await digest(header.slice(7)) === await digest(token));
}
export function manifest(origin) {
  return {name: APP, url: 'https://github.com/TauCetiProject/TauCetiFleet',
    description: 'Enroll disposable TauCeti CI runners without distributing GitHub administrative credentials.',
    hook_attributes: {url: origin+'/webhook/github', active: false},
    redirect_url: origin+'/registration-complete', public: false,
    default_permissions: {metadata: 'read', actions: 'read', statuses: 'read', organization_self_hosted_runners: 'write'},
    default_events: [], request_oauth_on_install: false};
}

export class FleetRegistry extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env); this.github=new GitHub(env); this.queue=Promise.resolve(); this.buckets=new Map();
    this.recovery=new RegistrationRecovery(ctx.storage,this.github);
  }
  admit(id, maximum=1) {
    const now=Date.now();
    const bucket=this.buckets.get(id) || {tokens:REQUEST_BURST,at:now};
    bucket.tokens=Math.min(REQUEST_BURST,bucket.tokens+Math.max(0,now-bucket.at)*maximum/10000);
    bucket.at=now;
    const allowed=bucket.tokens>=1;
    if (allowed) bucket.tokens--;
    this.buckets.delete(id); this.buckets.set(id,bucket);
    if (this.buckets.size>2000) this.buckets.delete(this.buckets.keys().next().value);
    return allowed;
  }
  serialize(work) {
    // Serialize the whole decision, including GitHub awaits, so concurrent host
    // requests cannot register twice or overwrite an administrator's revocation.
    const result=this.queue.then(work);
    this.queue=result.catch(()=>{});
    return result;
  }
  fetch(req) {
    // Monitoring has no authority to mutate runner policy/ownership. A slow
    // downstream observer must not hold the global registration serial queue.
    if (['/v1/monitoring','/v1/monitoring-policy'].includes(new URL(req.url).pathname) && ['POST','GET'].includes(req.method))
      return sanitized('registry_request_failed',req,()=>telemetry(req, this.env, this.ctx.storage));
    return this.serialize(()=>sanitized('registry_request_failed',req,()=>this.handle(req)));
  }
  alarm() { return this.serialize(()=>this.recovery.run()); }
  async handle(req) {
    const url = new URL(req.url);
    // All mutations and authorization checks run on one strongly consistent object.
    if (url.pathname === '/healthz') {
      const hosts=await this.recovery.hosts();
      // Also adopts reservations written before automatic recovery was deployed.
      await this.recovery.schedule(hosts);
      const pending=hosts.flatMap(h=>Object.values(slots(h)).filter(s=>s.pending).map(s=>s.pending));
      const stuck=pending.filter(p=>Date.now()-p.at>=STUCK_AFTER).length;
      const configured=Boolean(this.env.GITHUB_APP_ID && this.env.GITHUB_INSTALLATION_ID && this.env.GITHUB_PRIVATE_KEY);
      return json({service:'tauceti-ci-broker',app_configured:configured,
        pending_registrations:pending.length,stuck_registrations:stuck},configured && !stuck ? 200 : 503);
    }
    if (url.pathname === '/setup/register' && req.method === 'GET') {
      return html(`<title>Register TauCeti Fleet</title><h1>Register the TauCeti Fleet GitHub App</h1>
        <p>Creates a private App owned by TauCetiProject. It reads CI results and manages organization runners.</p>
        <div id="form">Checking setup link…</div><script>
        const token=location.hash.slice(1); history.replaceState(null,'',location.pathname);
        fetch('/setup/manifest',{headers:{Authorization:'Bearer '+token}}).then(async r=>{
          document.getElementById('form').innerHTML=r.ok?await r.text():'This setup link is invalid or expired.';
        });</script>`);
    }
    if (url.pathname === '/admin/setup' && req.method === 'POST') {
      if (!await authenticates(req, this.env.ADMIN_TOKEN)) return json({error: 'unauthorized'}, 401);
      const value = await req.json();
      if (!/^[A-Za-z0-9_-]{43,128}$/.test(value.state || '')) return json({error: 'invalid state'}, 400);
      const prior = await this.ctx.storage.get('setup');
      if (prior?.code || await this.ctx.storage.get('app')) return json({error: 'registration already received'}, 409);
      await this.ctx.storage.put('setup', {hash: await digest(value.state), expires: Date.now()+3600000});
      return json({ready: true});
    }
    if (url.pathname === '/setup/manifest' && req.method === 'GET') {
      const setup = await this.ctx.storage.get('setup');
      const token = (req.headers.get('Authorization') || '').replace(/^Bearer /, '');
      if (!setup || setup.expires < Date.now() || setup.hash !== await digest(token) || setup.code)
        return json({error: 'invalid or expired setup'}, 401);
      const value = escape(JSON.stringify(manifest(url.origin)));
      return html(`<form method="post" action="https://github.com/organizations/${ORG}/settings/apps/new?state=${token}">
        <input type="hidden" name="manifest" value="${value}"><button>Create tauceti-fleet on GitHub</button></form>`);
    }
    if (url.pathname === '/registration-complete' && req.method === 'GET') {
      const setup = await this.ctx.storage.get('setup');
      const state = url.searchParams.get('state') || '';
      const code = url.searchParams.get('code') || '';
      if (!setup || setup.expires < Date.now() || setup.hash !== await digest(state) || !/^[a-f0-9]{40}$/i.test(code))
        return html('<h1>Invalid or expired registration callback</h1>', 400);
      if (setup.code && setup.code !== code) return html('<h1>Registration already received</h1>', 409);
      await this.ctx.storage.put('setup', {...setup, code});
      return html(`<title>App registered</title><h1>Registration received</h1>
        <p>The setup process will save the App credentials privately. Next, install the App only on TauCeti.</p>
        <p><a href="https://github.com/organizations/${ORG}/settings/apps/${APP}/installations" rel="noreferrer">Install the App on TauCetiProject</a></p>
        <script>history.replaceState(null,'',location.pathname)</script>`);
    }
    if (url.pathname === '/admin/setup' && req.method === 'GET') {
      if (!await authenticates(req, this.env.ADMIN_TOKEN)) return json({error: 'unauthorized'}, 401);
      const setup = await this.ctx.storage.get('setup');
      return json(setup && setup.expires > Date.now() && setup.code ? {code: setup.code} : {pending: true});
    }
    if (url.pathname === '/admin/setup' && req.method === 'DELETE') {
      if (!await authenticates(req, this.env.ADMIN_TOKEN)) return json({error: 'unauthorized'}, 401);
      await this.ctx.storage.delete('setup');
      return json({cleared: true});
    }
    if (url.pathname.startsWith('/admin/') && await authenticates(req,this.env.ADMIN_TOKEN)) {
      if (url.pathname==='/admin/invites' && req.method==='POST') {
        const input=await req.json();
        const lifetime=input.expires_in ?? 7*24*3600;
        if (!/^[a-zA-Z0-9_.-]{1,64}$/.test(input.name || '') || !/^[a-f0-9]{64}$/.test(input.hash || ''))
          return json({error:'invalid invite'},400);
        if (!Number.isInteger(lifetime) || lifetime<3600 || lifetime>30*24*3600)
          return json({error:'invitation lifetime must be between one hour and 30 days'},400);
        const key='invite:'+input.hash;
        const prior=await this.ctx.storage.get(key);
        if (prior?.machine_id) return json({error:'cannot extend a redeemed invitation'},409);
        const kinds=input.kinds ?? prior?.kinds ?? ['staging'];
        if (!hostKinds(kinds)) return json({error:'invalid CI classes'},400);
        const expires=Date.now()+lifetime*1000;
        await this.ctx.storage.put(key,{name:input.name,expires,kinds});
        return json({expires_in:lifetime,expires_at:expires});
      }
      if (url.pathname==='/admin/hosts' && req.method==='GET') {
        const hosts=await this.ctx.storage.list({prefix:'host:',limit:1000});
        return json({hosts:Array.from(hosts.values(), h=>({machine_id:h.machine_id,name:h.name,revoked:!!h.revoked,
          suspended:!!h.suspended,suspension_cleanup_pending:!!h.suspension_cleanup_pending,
          kinds:capacity(h).kinds,slots:Object.entries(slots(h)).map(([slot,s])=>({slot:Number(slot),runner_id:s.runner_id || null,
            registration_pending:!!s.pending,pending_since:s.pending?.at ?? null,
            registration_failure:s.pending?.failure ?? null,recovery_error:s.pending?.recovery_error ?? null,
            recovery_attempts:s.pending?.attempts ?? 0,last_recovery:s.last_recovery ?? null,
            kinds:s.kinds || ['staging'],runner_group_id:s.pending?.group ?? groupFor(s.kinds || ['staging'])})),
          created_at:h.created_at}))});
      }
      const suspension=url.pathname.match(/^\/admin\/hosts\/([a-f0-9]{32})\/(suspend|resume)$/);
      if (suspension && req.method==='POST') {
        const host=await this.ctx.storage.get('host:'+suspension[1]);
        if (!host) return json({error:'not found'},404);
        if (host.revoked) return json({error:'revoked hosts require enrollment recovery'},409);
        try { return json(await suspendHost(this.ctx.storage,this.github,host,suspension[2]==='suspend')); }
        catch { return json({error:'runner inventory unavailable; suspension state retained',suspended:!!host.suspended,cleanup_pending:true},503); }
      }
      const policy=url.pathname.match(/^\/admin\/hosts\/([a-f0-9]{32})\/capacity$/);
      if (policy && req.method==='POST') {
        const host=await this.ctx.storage.get('host:'+policy[1]);
        if (!host) return json({error:'not found'},404);
        const input=await req.json();
        if (!hostKinds(input.kinds)) return json({error:'invalid CI classes'},400);
        const previous=capacity(host).kinds;
        // Adding classes keeps every registered runner's classes authorized, so it
        // applies live; removing one still requires retiring the slots first.
        const widening=previous.every(k=>input.kinds.includes(k));
        if (!widening && Object.values(slots(host)).some(s=>s.runner_id || s.pending))
          return json({error:'retire all slots before removing classes'},409);
        host.kinds=input.kinds;
        delete host.max_jobs;
        await this.ctx.storage.put('host:'+host.machine_id,host);
        return json({kinds:host.kinds});
      }
      const revoke=url.pathname.match(/^\/admin\/hosts\/([a-f0-9]{32})$/);
      if (revoke && req.method==='DELETE') {
        const host=await this.ctx.storage.get('host:'+revoke[1]);
        if (!host) return json({error:'not found'},404);
        host.revoked=true;
        const registrations=Object.values(slots(host));
        for (const slot of registrations) delete slot.jit;
        await this.ctx.storage.put('host:'+revoke[1],host);
        let busy=false,cleanupPending=false;
        for (const slot of registrations) {
          if (!slot.runner_id) continue;
          try {
            const runner=await this.github.request(`orgs/${ORG}/actions/runners/${slot.runner_id}`,{kind:'runners'});
            busy=busy || !!runner.busy;
            if (!runner.busy) {
              await this.github.request(`orgs/${ORG}/actions/runners/${slot.runner_id}`,{kind:'runners',method:'DELETE'});
              delete slot.runner_id;
            }
          } catch (e) {
            if (e instanceof UpstreamError && e.status===404) delete slot.runner_id;
            else cleanupPending=true;
          }
          await this.ctx.storage.put('host:'+revoke[1],host);
        }
        return json({revoked:true,runner_busy:busy,cleanup_pending:cleanupPending});
      }
      const reconcile=url.pathname.match(/^\/admin\/hosts\/([a-f0-9]{32})\/reconcile$/);
      if (reconcile && req.method==='POST') {
        const host=await this.ctx.storage.get('host:'+reconcile[1]);
        const input=await req.json();
        const index=input.slot ?? 0;
        if (!Number.isInteger(index) || index<0 || index>=MAX_JOBS) return json({error:'invalid slot'},400);
        const slot=host && slots(host)[String(index)];
        if (!slot?.pending) return json({error:'no pending registration'},409);
        try { return json(await this.recovery.reconcile(host,index)); }
        catch (error) {
          if (error.code==='registration_settling' || error.code==='runner_active') return json({error:error.code},409);
          throw error;
        }
      }
    }
    if (url.pathname==='/v1/enroll' && req.method==='POST') {
      const input=await req.json();
      if (!/^[a-f0-9]{32}$/.test(input.machine_id || '') || !/^[A-Za-z0-9_-]{43,128}$/.test(input.host_token || ''))
        return json({error:'invalid host identity'},400);
      const token=(req.headers.get('Authorization') || '').replace(/^Bearer /,'');
      if (!/^Bearer [A-Za-z0-9_-]{43,128}$/.test(req.headers.get('Authorization') || ''))
        return json({error:'invalid enrollment code'},401);
      const inviteHash=await digest(token);
      const key='invite:'+inviteHash;
      const invite=await this.ctx.storage.get(key);
      const hash=await digest(input.host_token);
      // The host persists its generated credential before redeeming. An exact retry
      // can recover a lost response without admitting a second machine.
      if (!invite || invite.expires<Date.now()) return json({error:'invalid or expired invite'},401);
      const old=await this.ctx.storage.get('host:'+input.machine_id);
      if (invite.machine_id && (invite.machine_id!==input.machine_id || old?.hash!==hash || old.revoked))
        return json({error:'invite already used'},409);
      if (!invite.machine_id && old) return json({error:'host already enrolled'},409);
      await this.ctx.storage.transaction(async tx=>{
        await tx.put(key,{...invite,machine_id:input.machine_id});
        await tx.put('host:'+input.machine_id,old || {machine_id:input.machine_id,hash,name:invite.name,created_at:Date.now(),issued:[],kinds:capacity(invite).kinds});
      });
      return json({machine_id:input.machine_id,runner_group_id:3});
    }
    if (url.pathname.startsWith('/v1/')) {
      const id=req.headers.get('X-Fleet-Machine') || '';
      const token=(req.headers.get('Authorization') || '').replace(/^Bearer /,'');
      const host=/^[a-f0-9]{32}$/.test(id)?await this.ctx.storage.get('host:'+id):null;
      if (!host || host.revoked || host.hash!==await digest(token)) return json({error:'unauthorized'},401);
      // Scale request throughput with active slots, independently of runner count
      // permissions. Bound the rate and exclude abandoned/empty slot records.
      const active=Object.values(slots(host)).filter(s=>s.runner_id || s.pending).length;
      if (!this.admit(id,Math.max(1,Math.min(REQUEST_BURST,active)))) return json({error:'host request limit reached; retry after ten seconds'},429);
      delete host.max_jobs; // Discard obsolete enrollment ceilings on the next save.
      const save=()=>this.ctx.storage.put('host:'+id,host);
      // Hosts compare their local special-slot map with these broker-chosen groups.
      if (url.pathname==='/v1/policy' && req.method==='GET')
        return json({...await this.github.policy(),groups:SPECIAL_GROUPS,...capacity(host)});
      // The same mapping without the group 3 check, so group 3 drift cannot stop
      // special slots; registration still checks the target group freshly.
      if (url.pathname==='/v1/groups' && req.method==='GET')
        return json({groups:SPECIAL_GROUPS,kinds:capacity(host).kinds});
      if (url.pathname==='/v1/runners' && req.method==='GET') {
        const owned=Object.values(slots(host)).filter(s=>s.runner_id);
        const found=owned.length?await this.github.runners(hostGroups(host)):[];
        const runners=[];
        for (const slot of owned) {
          const runner=found.find(r=>r.id===slot.runner_id);
          if (runner) runners.push(runner);
          // Observations never release ownership. A later complete inventory
          // may show this runner again; only explicit retirement clears it.
        }
        await save();
        return json({runners});
      }
      if (url.pathname==='/v1/runners' && req.method==='POST') {
        if (host.suspended) return json({error:'CI placement is suspended by the operator',code:'host_suspended'},409);
        const input=await req.json();
        if (!new RegExp('^fleet-'+id.slice(0,12)+'-[a-f0-9]{16}$').test(input.name || ''))
          return json({error:'invalid runner name'},400);
        const index=input.slot ?? 0, kinds=input.kinds ?? ['staging'], priorityOnly=input.priority_only ?? false;
        const allowed=capacity(host);
        if (!Number.isInteger(index) || index<0 || index>=MAX_JOBS)
          return json({error:'slot must be an integer between 0 and '+(MAX_JOBS-1)},400);
        if (!runnerKinds(kinds) || kinds.some(k=>!allowed.kinds.includes(k)))
          return json({error:'job class exceeds this machine policy'},403);
        if (typeof priorityOnly!=='boolean' || priorityOnly && !kinds.includes('pr'))
          return json({error:'only a PR runner can be priority-only'},400);
        const registrations=slots(host);
        const slot=registrations[String(index)] ||= {};
        if (Object.entries(registrations).some(([i,s])=>i!==String(index) &&
            (s.runner_name===input.name || s.pending?.name===input.name)))
          return json({error:'runner identity belongs to another slot'},409);
        if (slot.pending) {
          await this.recovery.schedule([host]);
          return json({error:'registration recovery pending; retry automatically',code:'registration_recovery_pending'},409);
        }
        if (slot.runner_id) {
          if (slot.runner_name===input.name && slot.jit && JSON.stringify(slot.kinds || ['staging'])===JSON.stringify(kinds)
              && !!slot.priority_only===priorityOnly)
            return json({runner_id:slot.runner_id,encoded_jit_config:slot.jit});
          return json({error:'host already has registered capacity'},409);
        }
        const group=groupFor(kinds);
        await this.github.policy({group,fresh:true});
        // Reserve before the non-idempotent GitHub POST. An ambiguous result fails
        // closed instead of silently creating extra runners on a retry. Recovery
        // rechecks the group recorded here.
        slot.pending={name:input.name,at:Date.now(),group};
        await this.recovery.reserve(host);
        let value;
        try {
          value=await this.github.request(`orgs/${ORG}/actions/runners/generate-jitconfig`,{kind:'runners',method:'POST',
            data:{name:input.name,runner_group_id:group,labels:labels(id,input.name,kinds,host.name,priorityOnly),work_folder:'_work'}});
        } catch (e) {
          if (e instanceof UpstreamError && [400,401,403,404,409,422,429].includes(e.status)) {
            // These are definite rejections, so no runner was created. Only
            // ambiguous transport/server failures keep the reservation pinned.
            delete slot.pending; await save();
          } else {
            slot.pending.failure=diagnosis(e);
            await save();
            console.error(JSON.stringify({event:'ci_registration_uncertain',machine_id:id,slot:index,...slot.pending.failure}));
          }
          throw e;
        }
        slot.runner_id=value.runner.id; slot.runner_name=input.name; slot.jit=value.encoded_jit_config; slot.kinds=kinds;
        if (priorityOnly) slot.priority_only=true; else delete slot.priority_only;
        host.issued=[...host.issued,value.runner.id].slice(-4096);
        delete slot.pending;
        await save();
        return json({runner_id:slot.runner_id,encoded_jit_config:slot.jit});
      }
      const retire=url.pathname.match(/^\/v1\/runners\/([1-9][0-9]*)$/);
      const cancel=url.pathname.match(/^\/v1\/slots\/(0|[1-9][0-9]*)\/cancel-registration$/);
      if (cancel && req.method==='POST') {
        const index=Number(cancel[1]), input=await req.json();
        if (index>=MAX_JOBS || !new RegExp('^fleet-'+id.slice(0,12)+'-[a-f0-9]{16}$').test(input.name || ''))
          return json({error:'invalid registration identity'},400);
        const slot=slots(host)[String(index)];
        if (slot?.pending) {
          await this.recovery.schedule([host]);
          return json({error:'registration recovery pending; draining will retry automatically'},409);
        }
        if (slot?.runner_id) {
          if (slot.runner_name!==input.name) return json({error:'another registration occupies this slot'},409);
          try {
            const runner=await this.github.request(`orgs/${ORG}/actions/runners/${slot.runner_id}`,{kind:'runners'});
            if (runner.busy) return json({error:'registration is busy; retain local ownership'},409);
            await this.github.request(`orgs/${ORG}/actions/runners/${slot.runner_id}`,{kind:'runners',method:'DELETE'});
          } catch (e) { if (!(e instanceof UpstreamError) || e.status!==404) throw e; }
          delete slot.runner_id; delete slot.jit;
        }
        await save();
        return json({retired:true});
      }
      if (retire && req.method==='DELETE') {
        const runnerId=Number(retire[1]);
        const slot=Object.values(slots(host)).find(s=>s.runner_id===runnerId);
        if (!slot) {
          // Repeating retirement of our own old runner is harmless.
          return host.issued.includes(runnerId)?json({retired:true}):json({error:'not found'},404);
        }
        try { await this.github.request(`orgs/${ORG}/actions/runners/${runnerId}`,{kind:'runners',method:'DELETE'}); }
        catch (e) { if (!(e instanceof UpstreamError) || e.status!==404) throw e; }
        delete slot.runner_id; delete slot.jit;
        await save();
        return json({retired:true});
      }
      // Fixed read-only repository endpoints, never an arbitrary GitHub proxy.
      const read=url.pathname.match(/^\/v1\/github\/(actions\/runs\/[1-9][0-9]*(?:\/jobs)?|commits\/[a-f0-9]{40}\/statuses)$/);
      if (read && req.method==='GET') {
        const query=read[1].endsWith('/jobs')?'?filter=all&per_page=100':read[1].endsWith('/statuses')?'?per_page=100':'';
        const result=await this.github.request('repos/TauCetiProject/TauCeti/'+read[1]+query);
        if (read[1].endsWith('/jobs')) {
          if (result.total_count>result.jobs.length) throw new Error('Incomplete job inventory');
          result.jobs=result.jobs.filter(j=>host.issued.includes(j.runner_id));
          result.total_count=result.jobs.length;
        }
        return json(result);
      }
    }
    return json({error: 'not found'}, 404);
  }
}

export default {
  async fetch(req, env) {
    try {
      // A public monitoring observation (128 slots, 128 workers, 32 drives) can exceed 64 KB;
      // monitoring.mjs enforces its own 128,000-byte limit.
      const limit=new URL(req.url).pathname==='/v1/monitoring' ? 128000 : 16384;
      if (Number(req.headers.get('Content-Length') || 0) > limit) return json({error: 'request too large'}, 413);
      if (req.body) {
        const reader=req.body.getReader();
        const chunks=[]; let size=0;
        while (true) {
          const {done,value}=await reader.read();
          if (done) break;
          size+=value.length;
          if (size>limit) { await reader.cancel(); return json({error:'request too large'},413); }
          chunks.push(value);
        }
        const body=new Uint8Array(size); let offset=0;
        for (const chunk of chunks) { body.set(chunk,offset); offset+=chunk.length; }
        req=new Request(req,{body});
      }
      return await env.REGISTRY.get(env.REGISTRY.idFromName('fleet')).fetch(req);
    } catch (error) {
      // Never log callback URLs, setup codes, tokens, or upstream response bodies; failure.mjs
      // keeps only sanitized fields.
      logFailure('request_failed',req,error);
      return json({error: 'request failed'}, 503);
    }
  }
};
