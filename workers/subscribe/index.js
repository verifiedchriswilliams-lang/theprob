import { WELCOME_SUBJECT, WELCOME_HTML } from './welcome.js';

export default {
  async fetch(request, env, ctx) {
    if (request.method === 'OPTIONS') {
      return corsResponse(null, 204);
    }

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
      headers: { 'List-Unsubscribe': '<mailto:newsletter@theprob.ai?subject=Unsubscribe>' },
    }),
  });
  if (!res.ok) console.error(`Welcome email error ${res.status}: ${await res.text()}`);
}

function corsResponse(body, status) {
  const headers = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type',
    'Content-Type': 'application/json',
  };
  return new Response(body ? JSON.stringify(body) : null, { status, headers });
}
