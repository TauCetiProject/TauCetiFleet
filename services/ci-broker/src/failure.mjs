// Structured, sanitized records of requests that fail with HTTP 503, so Workers Logs can explain
// an episode afterwards (3 Dec 2026: three bursts of 503s with no record of the cause). They keep
// the method, a route with identifiers masked, the error class, GitHub's HTTP status and request
// ID, and the platform's retry flags. Never tokens, query strings, request or upstream bodies, or
// messages our own code builds; a Durable Object platform error's own message is kept (it names
// the overload, reset or lost connection), as it contains no request data.
import {UpstreamError} from './github.mjs';

export function route(url) {
  const path=new URL(url).pathname.replace(/[a-f0-9]{32}/g,':id').replace(/\/\d+(?=\/|$)/g,'/:n');
  return /^[A-Za-z0-9/:_.-]{1,80}$/.test(path) ? path : 'other';
}

export function failure(event, req, error) {
  const record={event,method:req.method,route:route(req.url),error:error?.constructor?.name || typeof error};
  if (error instanceof UpstreamError) Object.assign(record,{github_status:error.status,github_request_id:error.requestId});
  for (const flag of ['remote','retryable','overloaded'])
    if (typeof error?.[flag]==='boolean') record[flag]=error[flag];
  // Exceptions thrown by our Durable Object code arrive with remote=true and are logged there.
  if (error?.remote===false || error?.retryable===true || error?.overloaded===true)
    record.message=String(error.message).slice(0,200);
  return record;
}

export function logFailure(event, req, error) {
  try { console.error(JSON.stringify(failure(event,req,error))); } catch { /* logging never fails a request */ }
}
