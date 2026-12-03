import {test} from 'node:test';
import assert from 'node:assert/strict';
import {failure,logFailure,route,RegistryFailure,sanitized} from '../src/failure.mjs';
import {InventoryError,UpstreamError} from '../src/github.mjs';

const request=(path,method='GET')=>new Request('https://fleet.taucetiproject.org'+path,{method});

test('routes mask identifiers and drop query strings and fragments', ()=>{
  assert.equal(route('https://x/v1/runners'), '/v1/runners');
  assert.equal(route('https://x/v1/runners/12345'), '/v1/runners/:n');
  assert.equal(route('https://x/admin/hosts/'+'a'.repeat(32)+'/suspend'), '/admin/hosts/:id/suspend');
  assert.equal(route('https://x/registration-complete?state=secret&code=abc#token'), '/registration-complete');
  assert.equal(route('https://x/v1/github/commits/'+'f'.repeat(40)+'/statuses'), '/v1/github/commits/:sha/statuses');
  assert.equal(route('https://x/v1/monitoring-policy'), '/v1/monitoring-policy');
  // Anything outside the known routes, which may carry a token, is never logged.
  for (const path of ['/v1/ghs_secretToken_ABCDEFGHIJKLMNOPQRSTUVWXYZ','/'+'z'.repeat(100),'/%20weird',
    '/v1/runners/'+'a'.repeat(40),'/admin/hosts/'+'a'.repeat(40),'/v1/runners/0'])
    assert.equal(route('https://x'+path), 'other', path);
});

test('GitHub failures keep the status and request ID only', ()=>{
  const record=failure('registry_request_failed',request('/v1/runners'),new UpstreamError(502,'ABCD:1234'));
  assert.deepEqual(record,{event:'registry_request_failed',method:'GET',route:'/v1/runners',error:'UpstreamError',
    github_status:502,github_request_id:'ABCD:1234'});
  assert.equal(failure('x',request('/v1/runners'),new InventoryError()).error,'InventoryError');
});

test('messages are kept only for Durable Object platform errors', ()=>{
  const ours=Object.assign(new Error('Unexpected token in {"token":"ghs_secret"}'),{remote:true,retryable:false});
  const logged=failure('request_failed',request('/v1/runners'),ours);
  assert.equal(logged.remote,true);
  assert.equal(logged.message,undefined);
  assert.doesNotMatch(JSON.stringify(logged),/secret/);
  assert.doesNotMatch(JSON.stringify(failure('x',request('/v1/runners'),new SyntaxError('ghs_secret'))),/secret/);
  const platform=Object.assign(new Error('Durable Object is overloaded. Too many requests queued.'),
    {retryable:false,overloaded:true});
  assert.deepEqual(failure('request_failed',request('/v1/runners','POST'),platform),{event:'request_failed',method:'POST',
    route:'/v1/runners',error:'Error',retryable:false,overloaded:true,message:'Durable Object is overloaded. Too many requests queued.'});
  const mixed=Object.assign(new Error('ghs_secret'),{remote:true,overloaded:true,retryable:true});
  assert.equal(failure('request_failed',request('/v1/runners'),mixed).message,undefined);
  const reset=Object.assign(new Error('Network connection lost.'),{remote:false,retryable:true});
  assert.equal(failure('request_failed',request('/v1/runners'),reset).message,'Network connection lost.');
});

test('logging writes one JSON line and never throws', t=>{
  const lines=[];
  t.mock.method(console,'error',line=>lines.push(line));
  logFailure('request_failed',request('/v1/policy'),new UpstreamError(503,null));
  assert.deepEqual(JSON.parse(lines[0]),{event:'request_failed',method:'GET',route:'/v1/policy',error:'UpstreamError',
    github_status:503,github_request_id:null});
  console.error.mock.mockImplementation(()=>{ throw new Error('closed'); });
  assert.doesNotThrow(()=>logFailure('request_failed',request('/v1/policy'),undefined));
});

test('exceptions leave the Durable Object without their message, after one record', async t=>{
  const lines=[];
  t.mock.method(console,'error',line=>lines.push(line));
  const thrown=await sanitized('registry_request_failed',request('/admin/setup','POST'),
    async()=>{ throw new SyntaxError('Unexpected token in {"token":"ghs_secretExampleBody"}'); }).catch(e=>e);
  assert.ok(thrown instanceof RegistryFailure);
  assert.equal(thrown.message,'Registry request failed');
  assert.equal(thrown.cause_class,'SyntaxError');
  assert.doesNotMatch(JSON.stringify({...thrown,message:thrown.message,stack:thrown.stack})+lines.join(),/secret/);
  assert.deepEqual(JSON.parse(lines[0]),{event:'registry_request_failed',method:'POST',route:'/admin/setup',error:'SyntaxError'});
  // A synchronous throw is caught too, and success passes through untouched.
  assert.ok(await sanitized('x',request('/v1/monitoring'),()=>{ throw new Error('sync'); }).catch(e=>e) instanceof RegistryFailure);
  const ok=new Response('fine');
  assert.equal(await sanitized('x',request('/v1/monitoring'),async()=>ok),ok);
  assert.equal(lines.length,2);
});
