// Service Worker - 仓库管理 PWA
// 版本号，更新缓存时递增
const CACHE_VERSION = 'v1.1.0';
const CACHE_NAME = `warehouse-pwa-${CACHE_VERSION}`;
const STATIC_CACHE = `${CACHE_NAME}-static`;
const DYNAMIC_CACHE = `${CACHE_NAME}-dynamic`;

// 需要预缓存的静态资源
const PRECACHE_URLS = [
    '/',
    '/dashboard',
    '/login',
    '/manifest.json',
    '/static/icons/icon-192.png',
    '/static/icons/icon-512.png',
    'https://cdn.jsdelivr.net/npm/bootstrap@5.1.3/dist/css/bootstrap.min.css',
    'https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css',
    'https://code.jquery.com/jquery-3.6.0.min.js',
    'https://cdn.jsdelivr.net/npm/bootstrap@5.1.3/dist/js/bootstrap.bundle.min.js'
];

// CDN 资源域名
const CDN_HOSTS = ['cdn.jsdelivr.net', 'code.jquery.com'];

// ============ 安装：预缓存核心资源 ============
self.addEventListener('install', (event) => {
    console.log('[SW] Install event');
    event.waitUntil(
        caches.open(STATIC_CACHE).then((cache) => {
            // 逐个缓存，失败的资源不会阻断安装
            return Promise.allSettled(
                PRECACHE_URLS.map(url => cache.add(url).catch(err => {
                    console.warn('[SW] Precache failed:', url, err.message);
                }))
            );
        }).then(() => {
            console.log('[SW] Precache complete');
            return self.skipWaiting();
        })
    );
});

// ============ 激活：清理旧缓存 ============
self.addEventListener('activate', (event) => {
    console.log('[SW] Activate event');
    event.waitUntil(
        caches.keys().then((cacheNames) => {
            return Promise.all(
                cacheNames
                    // 注意：这里必须按 CACHE_NAME 前缀判断。
                    // 之前误写成 CACHE_VERSION（'v1.0.0'），而缓存名是 'warehouse-pwa-v1.0.0-static'，
                    // 前缀永远匹配不上，导致旧缓存从未被清理，页面会一直拿到旧数据。
                    .filter(name => !name.startsWith(CACHE_NAME))
                    .map(name => {
                        console.log('[SW] Deleting old cache:', name);
                        return caches.delete(name);
                    });
            );
        }).then(() => {
            console.log('[SW] Activation complete');
            return self.clients.claim();
        })
    );
});

// ============ 请求拦截：缓存策略 ============
self.addEventListener('fetch', (event) => {
    const request = event.request;

    // 只处理 GET 请求
    if (request.method !== 'GET') {
        return;
    }

    const url = new URL(request.url);

    // 网络优先策略：页面导航请求
    if (request.mode === 'navigate') {
        event.respondWith(
            fetch(request)
                .then((response) => {
                    // 缓存成功的页面响应
                    if (response && response.status === 200) {
                        const responseClone = response.clone();
                        caches.open(DYNAMIC_CACHE).then((cache) => {
                            cache.put(request, responseClone);
                        });
                    }
                    return response;
                })
                .catch(() => {
                    // 离线时返回缓存的页面
                    return caches.match(request).then((cached) => {
                        if (cached) return cached;
                        // 如果是导航请求且没有缓存，返回 dashboard 缓存或离线页面
                        return caches.match('/dashboard').then(dash => {
                            return dash || caches.match('/').then(home => {
                                return home || createOfflinePage();
                            });
                        });
                    });
                })
        );
        return;
    }

    // CDN 资源：缓存优先（CDN 资源不变）
    if (CDN_HOSTS.includes(url.hostname)) {
        event.respondWith(
            caches.match(request).then((cached) => {
                return cached || fetch(request).then((response) => {
                    if (response && response.status === 200) {
                        const responseClone = response.clone();
                        caches.open(STATIC_CACHE).then((cache) => {
                            cache.put(request, responseClone);
                        });
                    }
                    return response;
                }).catch(() => cached);
            })
        );
        return;
    }

    // 本地静态资源：缓存优先
    if (url.pathname.startsWith('/static/')) {
        event.respondWith(
            caches.match(request).then((cached) => {
                return cached || fetch(request).then((response) => {
                    if (response && response.status === 200) {
                        const responseClone = response.clone();
                        caches.open(STATIC_CACHE).then((cache) => {
                            cache.put(request, responseClone);
                        });
                    }
                    return response;
                }).catch(() => cached);
            })
        );
        return;
    }

    // API 请求：只走网络，绝不读缓存。
    // 出入库明细、操作日志这类业务数据必须每次都是最新的；
    // 之前会把响应写进 DYNAMIC_CACHE，网络稍有波动就返回旧数据，
    // 表现为"看不到刚刚录入的操作"。这里改为不缓存，宁可离线时无数据。
    if (url.pathname.startsWith('/api/')) {
        event.respondWith(
            fetch(request, { cache: 'no-store' })
        );
        return;
    }

    // 其他请求：stale-while-revalidate 策略
    event.respondWith(
        caches.match(request).then((cached) => {
            const fetchPromise = fetch(request).then((response) => {
                if (response && response.status === 200) {
                    const responseClone = response.clone();
                    caches.open(DYNAMIC_CACHE).then((cache) => {
                        cache.put(request, responseClone);
                    });
                }
                return response;
            }).catch(() => cached);
            return cached || fetchPromise;
        })
    );
});

// ============ 离线页面 ============
function createOfflinePage() {
    const body = `
        <!DOCTYPE html>
        <html lang="zh-CN">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>离线 - 仓库管理</title>
            <style>
                * { margin: 0; padding: 0; box-sizing: border-box; }
                body {
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
                    background: #f4f6f9;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    min-height: 100vh;
                    color: #333;
                }
                .offline-card {
                    background: white;
                    border-radius: 16px;
                    padding: 40px 30px;
                    text-align: center;
                    box-shadow: 0 4px 20px rgba(0,0,0,0.08);
                    max-width: 360px;
                    width: 90%;
                }
                .offline-icon {
                    font-size: 64px;
                    margin-bottom: 16px;
                }
                .offline-card h1 {
                    font-size: 20px;
                    margin-bottom: 8px;
                    color: #0d6efd;
                }
                .offline-card p {
                    font-size: 14px;
                    color: #6c757d;
                    margin-bottom: 24px;
                    line-height: 1.6;
                }
                .retry-btn {
                    background: #0d6efd;
                    color: white;
                    border: none;
                    border-radius: 8px;
                    padding: 12px 32px;
                    font-size: 15px;
                    cursor: pointer;
                    transition: background 0.2s;
                }
                .retry-btn:hover { background: #0b5ed7; }
                .retry-btn:active { background: #0a58ca; }
            </style>
        </head>
        <body>
            <div class="offline-card">
                <div class="offline-icon">📶</div>
                <h1>当前处于离线状态</h1>
                <p>无法连接到服务器，请检查网络连接后重试。<br>部分已缓存的页面仍可访问。</p>
                <button class="retry-btn" onclick="window.location.reload()">重新连接</button>
            </div>
        </body>
        </html>
    `;
    return new Response(body, {
        headers: { 'Content-Type': 'text/html; charset=utf-8' }
    });
}

// ============ 消息通信：支持手动更新 ============
self.addEventListener('message', (event) => {
    if (event.data === 'SKIP_WAITING') {
        self.skipWaiting();
    }
    if (event.data === 'GET_VERSION') {
        event.ports[0].postMessage({ version: CACHE_VERSION });
    }
});
