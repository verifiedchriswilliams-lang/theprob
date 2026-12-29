// Welcome email, carried over from the old Beehiiv one. Sent once, to new contacts only.
export const WELCOME_SUBJECT = "Don't tell everyone about this.";
const PREVIEW = 'Prediction markets. Sharp takes. No fluff. See you tomorrow morning.';

// Mirrors the daily newsletter design (scripts/send_newsletter.py)
const BRAND = '#0077B6', INK = '#0B0E14', INK2 = '#4A5568', INK3 = '#718096';
const BG = '#F8F9FA', LINE = '#E8ECF0', SITE = 'https://theprob.ai';
const SERIF = "'Instrument Serif',Georgia,'Times New Roman',serif";
const SANS = 'Arial,Helvetica,sans-serif', MONO = "'Courier New',monospace";

const eyebrow = (t) =>
  `<div style="margin-bottom:14px;"><span style="display:inline-block;background:#E6F4FB;color:${BRAND};font-family:${MONO};font-size:9px;font-weight:600;letter-spacing:0.12em;text-transform:uppercase;padding:4px 10px;border-radius:999px;">% ${t}</span></div>`;
const p = (t, color = INK2) =>
  `<p style="font-family:${SANS};font-size:14px;line-height:1.75;color:${color};margin:0 0 12px;">${t}</p>`;
const block = (inner, bg = '#FFFFFF') =>
  `<tr><td style="padding:24px;background:${bg};border-bottom:1px solid ${LINE};">${inner}</td></tr>`;
const item = (n, name, text) =>
  `<table role="presentation" cellpadding="0" cellspacing="0" style="margin-bottom:14px;"><tr>` +
  `<td style="vertical-align:top;width:28px;font-family:${MONO};font-size:12px;font-weight:700;color:${BRAND};padding-top:4px;">0${n}</td>` +
  `<td style="font-family:${SANS};font-size:14px;line-height:1.7;color:${INK2};"><strong style="color:${INK};">${name}.</strong> ${text}</td></tr></table>`;
const link = (href, t, color = INK3) => `<a href="${href}" style="color:${color};text-decoration:none;">${t}</a>`;
const chip = (size, radius, font) =>
  `<div style="width:${size}px;height:${size}px;background:${BRAND};border-radius:${radius}px;text-align:center;line-height:${size}px;font-family:Georgia,serif;font-size:${font}px;font-weight:700;color:#fff;">%</div>`;
const wordmark = (chipHtml, fontSize) =>
  `<table role="presentation" cellpadding="0" cellspacing="0" style="display:inline-table;"><tr><td style="vertical-align:middle;">${chipHtml}</td>` +
  `<td style="vertical-align:middle;padding-left:8px;font-family:${SERIF};font-size:${fontSize}px;color:${INK};letter-spacing:-0.5px;">The Prob</td></tr></table>`;

export const WELCOME_HTML = `<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&display=swap" rel="stylesheet"></head>
<body style="margin:0;padding:0;background:${BG};">
<div style="display:none;max-height:0;overflow:hidden;">${PREVIEW}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:${BG};"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;">
<tr><td style="background:#FFFFFF;padding:24px 24px 20px;border-bottom:3px solid ${BRAND};">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
    <td><a href="${SITE}" style="text-decoration:none;">${wordmark(chip(32, 8, 20), 26)}</a></td>
    <td style="text-align:right;font-family:${MONO};font-size:9px;letter-spacing:0.12em;text-transform:uppercase;color:${INK3};">Welcome</td>
  </tr></table>
</td></tr>
${block(
  `<div style="font-family:${SERIF};font-size:30px;line-height:1.2;color:${INK};margin-bottom:18px;">The probability of you finding this newsletter was less than <span style="color:${BRAND};">0.0001%</span>.</div>` +
  p("Which means you're already beating the odds. That's kind of the whole point of being here.") +
  p("How you ended up in this particular corner of the internet, I'll never know. But since you're here, let's have some fun predicting the future together.") +
  p('<strong>Welcome to The Prob.</strong>', INK) +
  `<div style="font-family:${SERIF};font-style:italic;font-size:18px;color:${INK};">Chris</div>`)}
${block(eyebrow('What this is') +
  p('Every day, millions of dollars get wagered on prediction markets. Will there be a recession? Who wins the next election? Where does Bitcoin go next?') +
  p('People put real money on these questions. When real money moves, it means something.') +
  `<div style="border-left:3px solid ${BRAND};background:rgba(0,119,182,.08);padding:12px 16px;font-family:${SERIF};font-style:italic;font-size:17px;line-height:1.5;color:${INK};">The crowd isn't always right. But it's usually faster than the headlines.</div>`, BG)}
${block(eyebrow('What lands in your inbox') +
  item(1, 'Market Intelligence', 'The most interesting things the crowd is betting on right now, with odds and our read on what it means.') +
  item(2, 'The News That Moves Markets', 'Stories filtered for signal, not noise. The stuff worth knowing before the rest of the internet figures it out.') +
  item(3, 'Portfolio Experiments', 'We run real paper-trading strategies against live markets and publish every result, win or loss. No spin.') +
  item(4, "The Builder's Take", 'What the data actually means. Not just the numbers. The interpretation, what to watch, and what the market might be missing.'))}
${block(eyebrow('The philosophy') +
  p("Polls get gamed. Pundits get it wrong. Experts have incentives you can't see.", '#CBD5E0') +
  p("But people betting their own money? That's a different signal. Not perfect. But honest in a way most forecasting isn't.", '#CBD5E0') +
  `<div style="font-family:${SERIF};font-size:20px;line-height:1.4;color:#FFFFFF;">We read that signal and translate it for people who'd rather know the odds than guess.</div>`, INK)}
${block(`<div style="text-align:center;">` + p('Your first issue is on its way. In the meantime, the full board is live.') + `</div>`)}
<tr><td style="padding:28px 24px;background:${BRAND};text-align:center;">
  <div style="font-family:${SERIF};font-size:18px;font-style:italic;color:#ffffff;margin-bottom:16px;">"The crowd doesn't spin. It bets."</div>
  <a href="${SITE}" style="display:inline-block;background:#ffffff;color:${BRAND};font-family:${MONO};font-size:10px;font-weight:600;letter-spacing:0.12em;text-transform:uppercase;padding:12px 28px;text-decoration:none;border-radius:4px;">See what the crowd is betting on &#8594;</a>
</td></tr>
<tr><td style="padding:20px 24px;background:#FFFFFF;border-top:1px solid ${LINE};text-align:center;font-family:${SANS};font-size:12px;line-height:2;color:${INK3};">
  ${wordmark(chip(20, 5, 13), 16)}<br>
  Prediction market intelligence, daily.<br>
  Not financial advice. For informational purposes only.<br>
  ${link(SITE, 'theprob.ai', BRAND)} &middot; ${link(SITE + '/portfolio.html', 'Portfolio')} &middot; ${link(SITE + '/prediction-markets-101.html', 'Markets 101')}<br>
  <a href="mailto:newsletter@theprob.ai?subject=Unsubscribe" style="color:${INK3};">Unsubscribe</a>
</td></tr>
</table></td></tr></table></body></html>`;
