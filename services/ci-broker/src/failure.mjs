// Structured, sanitized records of requests that fail with HTTP 503, so Workers Logs can explain
// an episode afterwards (3 Dec 2026: three bursts of 503s with no record of the cause). They keep
// the method, a known route template, the error class, GitHub's HTTP status and request ID, and
// the platform's retry flags. Never tokens, paths outside the known routes, query strings, request
// or upstream bodies, or messages our own code builds; a Durable Object platform error's own
// message is kept (it names the overload, reset or lost connection), as it contains no request data.
import {UpstreamError} from './github.mjs';

const ROUTES=[
  ['/healthz',/^\/healthz$/],
  ['/setup/register',/^\/setup\/register$/],
  ['/setup/manifest',/^\/setup\/manifest$/],
  ['/registration-complete',/^\/registration-complete$/],
  ['/admin/setup',/^\/admin\/setup$/],
  ['/admin/invites',/^\/admin\/invites$/],
  ['/admin/hosts',/^\/admin\/hosts$/],
  ['/admin/hosts/:id',/^\/admin\/hosts\/[a-f0-9]{32}$/],
  ['/admin/hosts/:id/suspend',/^\/admin\/hosts\/[a-f0-9]{32}\/suspend$/],
  ['/admin/hosts/:id/resume',/^\/admin\/hosts\/[a-f0-9]{32}\/resume$/],
  ['/admin/hosts/:id/capacity',/^\/admin\/hosts\/[a-f0-9]{32}\/capacity$/],
  ['/admin/hosts/:id/reconcile',/^\/admin\/hosts\/[a-f0-9]{32}\/reconcile$/],
  ['/v1/enroll',/^\/v1\/enroll$/],
  ['/v1/policy',/^\/v1\/policy$/],
  ['/v1/groups',/^\/v1\/groups$/],
  ['/v1/runners',/^\/v1\/runners$/],
  ['/v1/runners/:n',/^\/v1\/runners\/[1-9][0-9]*$/],
  ['/v1/slots/:n/cancel-registration',/^\/v1\/slots\/(0|[1-9][0-9]*)\/cancel-registration$/],
  ['/v1/github/actions/runs/:n',/^\/v1\/github\/actions\/runs\/[1-9][0-9]*$/],
  ['/v1/github/actions/runs/:n/jobs',/^\/v1\/github\/actions\/runs\/[1-9][0-9]*\/jobs$/],
  ['/v1/github/commits/:sha/statuses',/^\/v1\/github\/commits\/[a-f0-9]{40}\/statuses$/],
  ['/v1/monitoring',/^\/v1\/monitoring$/],
  ['/v1/monitoring-policy',/^\/v1\/monitoring-policy$/],
];

export function route(url) {
  let path;
  try { path=new URL(url).pathname; } catch { return 'other'; }
  return ROUTES.find(([,pattern])=>pattern.test(path))?.[0] ?? 'other';
}

export function failure(event, req, error) {
  const record={event,method:/^[A-Z]{1,10}$/.test(req.method)?req.method:'other',route:route(req.url),
    error:typeof error?.constructor?.name==='string'?error.constructor.name.slice(0,40):typeof error};
  if (error instanceof UpstreamError) Object.assign(record,{github_status:error.status,github_request_id:error.requestId});
  for (const flag of ['remote','retryable','overloaded'])
    if (typeof error?.[flag]==='boolean') record[flag]=error[flag];
  // Only a platform error, never one thrown by our Durable Object code (remote=true), keeps its message.
  if (error?.remote!==true && (error?.remote===false || error?.retryable===true || error?.overloaded===true))
    record.message=String(error.message).slice(0,200);
  return record;
}

export function logFailure(event, req, error) {
  try { console.error(JSON.stringify(failure(event,req,error))); } catch { /* logging never fails a request */ }
}

// What leaves the Durable Object instead of the original exception: Cloudflare records an uncaught
// exception's message even with invocation logs off, and ours may quote a request or upstream body.
export class RegistryFailure extends Error {
  constructor(error) {
    super('Registry request failed');
    this.name='RegistryFailure';
    this.cause_class=typeof error?.constructor?.name==='string'?error.constructor.name.slice(0,40):typeof error;
  }
}

export function sanitized(event, req, promise) {
  return Promise.resolve().then(()=>promise()).catch(error=>{
    logFailure(event,req,error);
    throw new RegistryFailure(error);
  });
}
