/**
 * Cloudflare Worker：反向代理 PythonAnywhere 源站 + 每日备份 Cron
 *
 * 无需 cloudflared、无需本机连接器：
 *   用户访问 https://<worker>.workers.dev  ──> Worker 反代 ──> https://<username>.pythonanywhere.com
 *   Cloudflare Cron (UTC 18:00 = 北京时间次日 02:00)
 *        ──> 直连 https://<username>.pythonanywhere.com/api/cron/daily-backup
 *        ──> SQLite 在线备份 + gzip + 邮件附件发送
 *
 * Worker Secrets：
 *   ORIGIN_URL   PythonAnywhere 应用地址，例如 https://yourname.pythonanywhere.com
 *   CRON_SECRET  与 PythonAnywhere 应用环境变量 CRON_SECRET 一致
 */

const MAX_ATTEMPTS = 3;

function getOrigin(env) {
  const raw = String(env.ORIGIN_URL || '').trim();
  if (!raw || !/^https?:\/\//i.test(raw)) {
    throw new Error('Missing or invalid ORIGIN_URL secret');
  }
  const url = new URL(raw);
  return { url, host: url.host };
}

function originHeaders(request, originHost, extra = {}) {
  const headers = new Headers(request.headers);
  headers.set('Host', originHost);
  headers.set('X-Forwarded-Host', new URL(request.url).host);
  headers.set('X-Forwarded-Proto', 'https');
  const clientIp = request.headers.get('CF-Connecting-IP');
  if (clientIp) {
    headers.set('X-Forwarded-For', clientIp);
  }
  for (const [k, v] of Object.entries(extra)) {
    headers.set(k, v);
  }
  return headers;
}

async function proxyToOrigin(request, env) {
  const { url: originBase, host: originHost } = getOrigin(env);
  const incoming = new URL(request.url);

  // 定时任务入口仅允许 Workers scheduled() 内部调用，不对公网开放
  if (incoming.pathname === '/api/cron/daily-backup' ||
      incoming.pathname === '/api/cron/dispatch-notifications') {
    return new Response('Not Found', { status: 404 });
  }

  const target = new URL(incoming.pathname + incoming.search, originBase);
  const init = {
    method: request.method,
    headers: originHeaders(request, originHost),
    redirect: 'manual',
  };
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    init.body = request.body;
  }

  const originResp = await fetch(new Request(target.toString(), init));

  // 若源站生成了指向 PythonAnywhere 域名的绝对跳转，改写成 Worker 域名
  const location = originResp.headers.get('Location');
  if (location && location.includes(originHost)) {
    const rewritten = new Response(originResp.body, originResp);
    rewritten.headers.set('Location', location.replace(originHost, incoming.host));
    return rewritten;
  }
  return originResp;
}

async function runDailyBackup(env) {
  const { url: originBase, host: originHost } = getOrigin(env);
  const secret = String(env.CRON_SECRET || '');
  if (!secret) {
    throw new Error('Missing CRON_SECRET worker secret');
  }
  const url = new URL('/api/cron/daily-backup', originBase).toString();
  let lastError = '';

  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    try {
      const resp = await fetch(url, {
        method: 'POST',
        headers: {
          'Host': originHost,
          'Authorization': `Bearer ${secret}`,
          'Content-Type': 'application/json',
        },
        body: '{}',
        redirect: 'manual',
      });
      const body = await resp.text();
      if (resp.ok) {
        console.log(`[daily-backup] ok (attempt ${attempt}): ${body}`);
        return { ok: true, body };
      }
      lastError = `HTTP ${resp.status}: ${body}`;
      console.error(`[daily-backup] attempt ${attempt} failed: ${lastError}`);
      // 鉴权或服务端未配置密钥时重试无意义
      if (resp.status === 401 || resp.status === 403 || resp.status === 503) {
        throw new Error(lastError);
      }
    } catch (err) {
      lastError = err instanceof Error ? err.message : String(err);
      console.error(`[daily-backup] attempt ${attempt} error: ${lastError}`);
      if (lastError.startsWith('HTTP 401') || lastError.startsWith('HTTP 403') || lastError.startsWith('HTTP 503')) {
        throw err;
      }
    }
    if (attempt < MAX_ATTEMPTS) {
      await new Promise((resolve) => setTimeout(resolve, 1000 * attempt));
    }
  }
  throw new Error(`daily backup trigger failed after ${MAX_ATTEMPTS} attempts: ${lastError}`);
}

async function runPendingDispatch(env) {
  const { url: originBase, host: originHost } = getOrigin(env);
  const secret = String(env.CRON_SECRET || '');
  if (!secret) {
    return;
  }
  try {
    const resp = await fetch(new URL('/api/cron/dispatch-notifications', originBase).toString(), {
      method: 'POST',
      headers: {
        'Host': originHost,
        'Authorization': `Bearer ${secret}`,
        'Content-Type': 'application/json',
      },
      body: '{}',
      redirect: 'manual',
    });
    console.log(`[dispatch-notifications] HTTP ${resp.status}: ${await resp.text()}`);
  } catch (err) {
    // 外发失败不计入备份任务的成败，源站已将失败原因写入外发记录
    console.error(`[dispatch-notifications] error: ${err instanceof Error ? err.message : String(err)}`);
  }
}

export default {
  async fetch(request, env) {
    return proxyToOrigin(request, env);
  },

  async scheduled(_event, env, ctx) {
    ctx.waitUntil(runDailyBackup(env));
    ctx.waitUntil(runPendingDispatch(env));
  },
};
