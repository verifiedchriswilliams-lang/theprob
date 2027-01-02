import { WELCOME_SUBJECT, WELCOME_HTML } from './welcome.js';

export default {
  async fetch(request, env, ctx) {
    if (request.method === 'OPTIONS') {
      return corsResponse(null, 204);
    }

    const url = new URL(request.url);
    if (url.pathname === '/votes') return voteCounts(url, env);
    if (url.pathname === '/vote') return castVote(request, env);

    if (request.method !== 'POST') {
      return corsResponse({ error: 'Method not allowed' }, 405);
    }

    let email;
    try {
      const body = await request.json();
      email = (body.email || '').trim().toLowerCase();
    } catch {
      return corsResponse({ error: 'Invalid JSON' }, 400);
    }

    if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      return corsResponse({ error: 'Invalid email address' }, 400);
    }

    // Someone already subscribed gets no second welcome email
    const existing = await fetch(
      `https://api.resend.com/audiences/${env.RESEND_AUDIENCE_ID}/contacts/${encodeURIComponent(email)}`,
      { headers: { 'Authorization': `Bearer ${env.RESEND_API_KEY}` } }
    );
    if (existing.ok && !(await existing.json()).unsubscribed) {
      return corsResponse({ success: true }, 200);
    }

    const res = await fetch(
      `https://api.resend.com/audiences/${env.RESEND_AUDIENCE_ID}/contacts`,
      {
        method: 'POST',
        headers: {
          'Authorization': `Bearer ${env.RESEND_API_KEY}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ email, unsubscribed: false }),
      }
    );

    if (!res.ok) {
      const err = await res.text();
      console.error(`Resend error ${res.status}: ${err}`);
      return corsResponse({ error: 'Signup failed. Please try again.' }, 502);
    }

    // Sent in the background: a failed welcome email must not fail the signup
    ctx.waitUntil(sendWelcome(email, env));
    return corsResponse({ success: true }, 200);
  },
};

// Good/meh on each email. One vote per reader per day: a later tap replaces it.
// Stores a hash of date and IP, never an email address.
async function castVote(request, env) {
  if (request.method !== 'POST') return corsResponse({ error: 'Method not allowed' }, 405);
  let d, r;
  try { ({ d, r } = await request.json()); } catch { return corsResponse({ error: 'Invalid JSON' }, 400); }
  const age = Date.now() - Date.parse(d);
  if (!/^\d{4}-\d\d-\d\d$/.test(d) || !(age > -864e5 && age < 14 * 864e5) || !['good', 'meh'].includes(r)) {
    return corsResponse({ error: 'Invalid vote' }, 400);
  }
  const ip = request.headers.get('CF-Connecting-IP') || '';
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(`${d}|${ip}`));
  const id = [...new Uint8Array(digest)].slice(0, 12).map(b => b.toString(16).padStart(2, '0')).join('');
  await env.VOTES.put(`${d}:${id}`, r, { metadata: { r }, expirationTtl: 60 * 60 * 24 * 400 });
  return corsResponse({ success: true }, 200);
}

async function voteCounts(url, env) {
  const d = url.searchParams.get('d') || '';
  if (!/^\d{4}-\d\d-\d\d$/.test(d)) return corsResponse({ error: 'Invalid date' }, 400);
  const { keys } = await env.VOTES.list({ prefix: `${d}:` });
  const counts = { good: 0, meh: 0 };
  for (const k of keys) if (k.metadata) counts[k.metadata.r] += 1;
  return corsResponse(counts, 200);
}

async function sendWelcome(email, env) {
  const res = await fetch('https://api.resend.com/emails', {
    method: 'POST',
    headers: {
      'Authorization': `Bearer ${env.RESEND_API_KEY}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      from: 'Chris @ The Prob <newsletter@theprob.ai>',
      to: [email],
      reply_to: 'chris@theprob.ai',
      subject: WELCOME_SUBJECT,
      html: WELCOME_HTML,
    }),
  });
  if (!res.ok) console.error(`Welcome email error ${res.status}: ${await res.text()}`);
}

function corsResponse(body, status) {
  const headers = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type',
    'Content-Type': 'application/json',
  };
  return new Response(body ? JSON.stringify(body) : null, { status, headers });
}
