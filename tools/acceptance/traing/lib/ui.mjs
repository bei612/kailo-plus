// Kailo web and API helpers shared by the steps (zh-CN first, English accepted where a string may not be translated yet,
// so a missing translation fails the TE-16 text checks, not the flow).
import { createFromMenu } from './collab.mjs';
import { afterMessage, findByTitle, FAILURE_RE, hasAnswer, oneTimeMarker, pickRow } from './util.mjs';

export const L = {
  login: /^(Continue|继续)$/,
  onboarding: /^(Get started|Continue|Skip|Skip for now|Next|Not now|Maybe later|Finish|Done|Continue with Free|Continue to workspace|开始使用|开始|继续|跳过|暂时跳过|下一步|稍后|完成|以后再说|创建团队|创建工作区|继续使用免费版|继续使用 Free|进入工作区)$/,
  invite: /^(邀请工作区成员|Invite workspace members)$/,
  emailPh: /^(输入邮箱地址|Enter email address)$/,
  addAnother: /^(再添加一个|Add another)$/,
  sendInvite: /(发送.*邀请|^Send)/,
  join: /^(加入|Join)$/,
  accept: /^(接受邀请|接受|加入|Accept|Join)$/,
  addAgent: /^(添加 Agent|Add agent)$/,
  createAgent: /^(创建 Agent|Create agent)$/,
  codex: /^(在 Kailo Codex 中|In Kailo Codex)$/,
  teamVisibility: /^(团队|Team)$/,
  // Copy fallbacks only; channel tabs are found by their stable value (channelTab below). TG-04: 成员.
  participants: /^(成员|参与者|Participants)$/,
  messagesTab: /^(消息|Messages)$/,
  searchBots: /^(按名称或句柄搜索机器人|Search bots by name or handle)$/,
  inviteBot: /^(邀请机器人|Invite bot)$/,
  openSession: /^(打开会话|Open Session)$/,
  edit: /^(编辑|Edit)$/,
  ok: /^(确定|OK|Apply)$/,
  cancel: /^(取消|Cancel)$/,
  save: /^(保存|Save)$/,
  approve: /^(批准|Approve)$/,
  exportEvents: /^(导出事件|Export events)$/,
  exportSubmit: /^(申请导出|Request export)$/,
  pickWorkspace: /^(选择工作区…|Choose a Workspace…|Pick a Workspace…)$/,
};

export const AGENTS = {
  doc: { name: '文档助理', handle: 'tg-doc', ins: '你是 Kailo 工作区的文档助理。被提及时，根据频道里的讨论用 Kailo 工具新建或修改文档，写入完整的中文内容，完成后在频道里用中文回复文档标题和要点。' },
  research: { name: '资料员', handle: 'tg-research', ins: '你是 Kailo 工作区的资料员。被提及时，用 Kailo 的搜索与读取工具查找工作区里已有的文档和任务，阅读后用中文给出简明汇总，并列出引用的文档/任务标题。' },
  task: { name: '任务协调', handle: 'tg-task', ins: '你是 Kailo 工作区的任务协调员。被提及时，按要求用 Kailo 工具创建任务、指派负责人、设置截止日期；需要稍后跟进时用跟进工具设定提醒；需要定时或周期执行的事项用 Routine 工具创建；需要人确认的事项用 RenderSurface 出确认卡片，等人确认后再执行。完成后用中文回复。' },
  kailo: { name: 'Kailo 助手', handle: 'kailo' },
};

/**
 * Open a channel tab by its stable value (features/channel/Channel/channel-tabs.ts: messages | attachments | calls |
 * participants): the tabs are a Kobalte segmented control, one radio input per tab carrying that value. The visible
 * copy (成员 / 参与者 / Participants …) is only the fallback.
 */
export async function channelTab(page, value) {
  const radio = page.locator(`[role=radiogroup] input[type=radio][value="${value}"]`).first();
  if (await radio.count()) {
    await radio.locator('xpath=..').click();
    return true;
  }
  const copy = { participants: L.participants, messages: L.messagesTab }[value];
  if (!copy) return false;
  const t = page.getByText(copy).first();
  if (!(await t.count())) return false;
  await t.click();
  return true;
}

export async function settings(h, page, slug, wait = 5000) {
  await page.goto(`${h.BASE}/app/settings${slug ? '/' + slug : ''}`, { waitUntil: 'load' });
  await page.waitForTimeout(wait);
}

export async function workspaces(h, user) {
  const r = await h.api(user, 'GET', '/auth/team/workspaces');
  return Array.isArray(r.body) ? r.body : [];
}

export async function setCurrent(h, user, teamId) {
  const r = await h.api(user, 'PUT', '/auth/team/current', { team_id: teamId });
  h.log(user, 'current ->', teamId, r.status);
  return r.status;
}

/**
 * A new markdown document from Home (the "c" launcher, its 文档 entry), titled `title`, with `body` typed into it.
 * The entry is picked by name: the launcher lists recently used kinds first (command/core/launcher-history.ts), so
 * once a database or form was created from it, Enter on the first entry makes one of those.
 */
export async function newDoc(h, page, title, body) {
  await page.goto(`${h.BASE}/app/home`, { waitUntil: 'load' });
  await page.waitForTimeout(4000);
  await createFromMenu(h, page, 'document');
  await page.waitForURL(/\/app\/drive\/md\//, { timeout: 30000 });
  await page.waitForFunction(() => document.querySelectorAll('[contenteditable=true]').length >= 3, null, { timeout: 60000 });
  await page.waitForTimeout(1000);
  const eds = page.locator('[contenteditable=true]');
  await eds.nth(0).click(); await page.keyboard.type(title, { delay: 20 });
  await eds.nth(1).click(); await page.waitForTimeout(500);
  if (body) { await page.keyboard.type(body, { delay: 8 }); await page.waitForTimeout(3000); }
  const id = page.url().match(/\/md\/([0-9a-f-]{36})/)?.[1];
  return { url: page.url(), id };
}

/**
 * The message composer of the channel at `chanUrl` (Input/Root.tsx `data-input-id="channel-input-<cid>"`). Never the
 * page's last textbox: a thread's reply box, the header's inline rename field or another editor can come after it
 * (s6acc: a message typed into the rename field became the channel's name).
 */
export function channelComposer(p, chanUrl) {
  const cid = chanUrl.match(/\/channels\/([0-9a-f-]{36})/)?.[1];
  if (!cid) throw new Error(`not a channel URL: ${chanUrl}`);
  return { cid, box: p.locator(`[data-input-id="channel-input-${cid}"] div[role="textbox"][contenteditable="true"]`).first() };
}

/** Whether a message with `msg`'s text (mentions aside, whitespace ignored) is among the channel's latest. */
async function landed(h, user, cid, msg) {
  const squash = (text) => String(text ?? '').replace(/@\S+/g, '').replace(/\s+/g, '');
  const tail = squash(msg).slice(-16);
  const selection = encodeURIComponent(JSON.stringify({ limit: 20 }));
  for (let i = 0; i < 8; i++) {
    const r = await h.api(user, 'GET', `/dss/messages/channel/${cid}?selection=${selection}`);
    const items = (r.body?.items ?? []).map((item) => item.message ?? item);
    if (items.some((m) => squash(m.content).includes(tail))) return true;
    await h.sleep(1500);
  }
  return false;
}

export async function say(h, user, chanUrl, msg) {
  const p = h.u(user).page;
  const { cid, box } = channelComposer(p, chanUrl);
  // As the person's only composer meanwhile (see askTurn: their pages share the channel's stored draft).
  await holding(h, `draft:${user}`, async () => {
    // On the channel's other tabs (参与者 etc.) the URL still starts with the channel URL but there is no composer.
    if (!p.url().startsWith(chanUrl) || !(await box.isVisible().catch(() => false))) {
      await p.goto(chanUrl, { waitUntil: 'load' }); await p.waitForTimeout(6000);
      if (!(await box.isVisible().catch(() => false))) { await channelTab(p, 'messages').catch(() => {}); await p.waitForTimeout(3000); }
    }
    await box.click(); await box.pressSequentially(msg, { delay: 15 }); await p.waitForTimeout(500);
    await box.press('Enter'); await p.waitForTimeout(2500);
  });
  if (!(await landed(h, user, cid, msg))) throw new Error(`the message did not reach the channel: ${msg.slice(0, 60)}`);
}

/**
 * Mention `agent` in the channel with `msg` and wait for its answer: `okRe` over what follows the message, a non-empty
 * reply by the agent's name (TE-01), and no failure text. Screenshots: menu, sent, result.
 */
/**
 * The Agent's turn is still running: the thread ends on its live status (the narration of a running turn can contain
 * the words a step waits for, 2026-11-23 ⑦: "Now appending the 风险与应对 section … Working on it…").
 */
const BUSY_RE = /(Working on it…|Thinking it through…|Thinking|思考中|正在处理)\s*$/;
function turnBusy(after) {
  const tail = String(after).replace(/\s*(未读通知\s*\d+\s*)?输入 @ 与 #\S+ 分享\s*$/, '').replace(/\s*未读通知\s*\d+\s*$/, '');
  return BUSY_RE.test(tail);
}

/**
 * What follows our message `marker` in the channel page `p`, as `{ after, scoped }`.
 * Serial run: the page text after the message (the channel is ours alone). Parallel run: the text of the thread that
 * message roots only (`scoped`), because other steps post their own prompts, answers, reminders and routine output into
 * the same channel meanwhile, and the page text after our message would hold theirs too. When no thread row holds the
 * marker the page text is returned with `scoped: false`, which a parallel caller must not accept as an answer.
 */
export async function readAfter(h, p, marker) {
  if (h.parallel) {
    const rows = () => p.locator('[data-channel-thread-row]').evaluateAll((els) => els.map((e) => e.innerText)).catch(() => []);
    let row = pickRow(await rows(), marker);
    // The channel's thread list is virtualized (ThreadList.tsx, overscan 6): when other steps posted many messages
    // since ours, our thread is above the rendered rows. Scroll up to it (the list keeps that position until reloaded).
    for (let i = 0; i < 10 && row == null && typeof p.mouse?.wheel === 'function'; i++) {
      await p.mouse.move(720, 450); await p.mouse.wheel(0, -900); await p.waitForTimeout(800);
      row = pickRow(await rows(), marker);
    }
    if (row != null && (await revealMentions(p, marker))) row = pickRow(await rows(), marker) ?? row;
    if (row != null) return { after: afterMessage(row.replace(/\n{2,}/g, '\n'), marker), scoped: true };
  }
  await revealMentions(p, marker);
  return { after: afterMessage(await h.text(p), marker), scoped: !h.parallel };
}

/**
 * Bring the entity mentions of our thread into view, as a person reading the answer does. A message's mention chip is
 * a viewport-gated placeholder until it comes within 400px of the viewport (apps/web LazyDecorator.tsx, used by
 * StaticMarkdown); a chip whose mention carries no stored name reads "Loading..." until then. In a parallel run other
 * steps' messages push our thread out of view while the list keeps it rendered (overscan), so its text was read with
 * the chip never resolved (2026-11-26 full-b8-r1 step 30: the document existed and was readable). Returns whether a
 * chip was scrolled to (the caller reads again).
 */
async function revealMentions(p, marker) {
  if (typeof p.evaluate !== 'function') return false;
  const found = await p.evaluate(async (m) => {
    const rows = [...document.querySelectorAll('[data-channel-thread-row]')].filter((e) => e.innerText.includes(m));
    // Without thread rows (a serial run reads the page), the latest chips are the answer's.
    const chips = [...(rows.at(-1) ?? document).querySelectorAll('[data-document-mention]')].slice(-12);
    for (const chip of chips) {
      chip.scrollIntoView({ block: 'center' });
      await new Promise((r) => setTimeout(r, 300));
    }
    return chips.length;
  }, marker).catch(() => 0);
  if (found) await p.waitForTimeout(2500);
  return found > 0;
}

/** Run `fn` holding `resource` (h.exclusive), or just run it in a harness without locks (selftest stubs). */
const holding = (h, resource, fn) => (typeof h.exclusive === 'function' ? h.exclusive(resource, fn) : fn());

export async function ask(h, user, chanUrl, agent, msg, label, okRe, maxS = h.cfg.askTimeoutS) {
  // One step talks to one Agent at a time: the turn holds the Agent (a no-op when the step declared the lock).
  return holding(h, `agent:${agent.handle}`, () => askTurn(h, user, chanUrl, agent, msg, label, okRe, maxS));
}

async function askTurn(h, user, chanUrl, agent, msg, label, okRe, maxS) {
  const p = h.u(user).page;
  // Every prompt carries a one-time marker; the answer is read only after the message that carries it.
  const marker = oneTimeMarker(h.cfg.runId, label);
  const prompt = msg;
  msg = `${prompt} ${marker}`;
  // Opening the composer through sending holds the person's composers: every page of theirs shares the channel's
  // stored draft (Input/shared-draft.ts), so another step typing as them meanwhile would mix into this prompt.
  let t0 = 0;
  const composed = await holding(h, `draft:${user}`, async () => {
    await p.goto(chanUrl, { waitUntil: 'load' }); await p.waitForTimeout(5000);
    const { box } = channelComposer(p, chanUrl);
    let menuOk = false;
    for (let attempt = 0; attempt < 4 && !menuOk; attempt++) {
      await box.click(); await p.keyboard.press('Control+a'); await p.keyboard.press('Backspace'); await p.waitForTimeout(400);
      await box.pressSequentially('@' + agent.handle, { delay: 150 }); await p.waitForTimeout(3500);
      menuOk = (await p.getByText(agent.name, { exact: false }).count()) > 0 || (await p.locator('[role=listbox],[role=option],[role=menu]').count()) > 0;
    }
    await h.shot(p, `${label}-a-menu`);
    await p.keyboard.press('Enter'); await p.waitForTimeout(1200);
    await box.click(); await p.keyboard.press('End'); await p.waitForTimeout(300);
    await box.pressSequentially(' ' + msg, { delay: 20 }); await p.waitForTimeout(800);
    const text = (await box.innerText()).replace(/\s+/g, ' ');
    await p.keyboard.press('Enter'); t0 = Date.now();
    // Sent once the composer is empty again (its stored draft cleared): then another step may type as this person.
    for (let i = 0; i < 8 && (await box.innerText({ timeout: 1000 }).catch(() => '')).trim(); i++) await p.waitForTimeout(500);
    return text;
  });
  await p.waitForTimeout(Math.max(0, 4000 - (Date.now() - t0)));
  await h.shot(p, `${label}-b-sent`);
  let ok = false; let after = ''; let scoped = false;
  while ((Date.now() - t0) / 1000 < maxS) {
    await p.waitForTimeout(10000);
    ({ after, scoped } = await readAfter(h, p, marker));
    if (!scoped) continue;
    if (FAILURE_RE.test(after) || (okRe.test(after) && hasAnswer(after, agent.name) && !turnBusy(after))) { ok = !FAILURE_RE.test(after); break; }
  }
  await p.waitForTimeout(6000);
  ({ after, scoped } = await readAfter(h, p, marker));
  await h.shot(p, `${label}-c-result`);
  const seconds = Math.round((Date.now() - t0) / 1000);
  // In a parallel run an answer read from the page instead of our thread could be another step's: not an answer.
  if (!scoped) h.check(`${label}：回复在本消息的话题内读取（并行时与其他步骤隔离）`, false, 'no [data-channel-thread-row] holds the marker; re-run with --serial');
  const answered = scoped && hasAnswer(after, agent.name);
  const failed = FAILURE_RE.test(after);
  h.log(label, 'composer', composed.slice(0, 160));
  h.log(label, 'after', seconds, 's:', after.slice(0, 900).replace(/\n/g, ' | '));
  return { ok: ok && answered && !failed, answered, failed, after, scoped, seconds, sentAt: t0, marker, sent: msg, prompt,
    markerSent: composed.includes(marker), mentioned: composed.includes(agent.handle) || composed.includes(agent.name) };
}

/** Invite the Agents `handles` into the channel through its participants panel. */
export async function inviteBots(h, user, chanUrl, handles, label) {
  const a = h.u(user).page;
  await a.goto(chanUrl, { waitUntil: 'load' }); await a.waitForTimeout(5000);
  if (!(await channelTab(a, 'participants'))) throw new Error('channel participants tab not found');
  await a.waitForTimeout(4000);
  for (const hd of handles) {
    const bi = a.getByPlaceholder(L.searchBots);
    await bi.click(); await bi.fill(''); await a.keyboard.type(hd, { delay: 80 }); await a.waitForTimeout(3000);
    const opt = a.getByText('@' + hd, { exact: true }).last();
    if (await opt.count()) {
      await opt.click(); await a.waitForTimeout(1000);
      const btn = a.getByRole('button', { name: L.inviteBot });
      // A bot already in the channel leaves the invite button disabled (re-runs).
      if (await btn.isEnabled().catch(() => false)) { await btn.click(); await a.waitForTimeout(3000); } else h.log('already in the channel', hd);
    }
    else h.warn('bot option missing', hd);
  }
  await a.reload({ waitUntil: 'load' }); await a.waitForTimeout(5000);
  await channelTab(a, 'participants'); await a.waitForTimeout(4000);
  await h.shot(a, label);
  return h.text(a);
}

/** Every Agent installation `user` can see (GET /dss/bots). */
export async function bots(h, user) {
  const r = await h.api(user, 'GET', '/dss/bots');
  return Array.isArray(r.body) ? r.body : [];
}

/** Documents (and tasks, which are documents) of `user` whose title matches `re`. */
export async function findDocs(h, user, re) {
  const out = [];
  for (const p of ['/dss/documents?limit=200', '/dss/documents/list']) {
    const r = await h.api(user, 'GET', p);
    if (r.status === 200) out.push(...findByTitle(r.body, re));
  }
  const seen = new Set();
  return out.filter((d) => !seen.has(d.id) && seen.add(d.id));
}

export async function docText(h, user, id) {
  const r = await h.api(user, 'GET', `/dss/documents/${id}/text-content`);
  return { status: r.status, text: r.body?.text ?? '' };
}

/**
 * Poll the channel until `re` matches the text after `anchor` (or the whole page); returns when it first matched.
 * In a parallel run the text after `anchor` is that of its thread only (readAfter); a page without that thread row
 * never matches.
 */
export async function waitChannel(h, user, chanUrl, re, untilMs, anchor, pollMs = 15000) {
  const p = h.u(user).page;
  let warned = false;
  while (Date.now() < untilMs) {
    await p.goto(chanUrl, { waitUntil: 'load' }); await p.waitForTimeout(6000);
    let scope;
    if (anchor) {
      const r = await readAfter(h, p, anchor);
      if (!r.scoped) { if (!warned) h.warn('thread of the anchor not found; not read from the whole channel in a parallel run', anchor.slice(0, 60)); warned = true; }
      scope = r.scoped ? r.after : '';
    } else scope = await h.text(p);
    if (scope && re.test(scope)) return { at: Date.now(), text: scope };
    await p.waitForTimeout(pollMs);
  }
  return { at: null, text: '' };
}

/** Audit events through the governed API (`/dss/audit/events`). */
export async function audit(h, user, q) {
  const qs = new URLSearchParams(Object.entries(q).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)])).toString();
  const r = await h.api(user, 'GET', `/dss/audit/events?${qs}`);
  return { status: r.status, events: Array.isArray(r.body?.events) ? r.body.events : [], body: r.body };
}

/** Text of the page minus the sidebar noise, for zh-CN checks. */
export async function mainText(h, page) {
  const m = page.locator('main, [role=main]');
  if (await m.count()) return (await m.first().innerText().catch(() => '')) || h.text(page);
  return h.text(page);
}
