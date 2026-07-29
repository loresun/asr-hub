/* 全站公用小工具：取数、格式化。挂到 window.ah 上给各页面 Alpine 组件用。 */
window.ah = (function () {
    'use strict';

    async function api(path, options) {
        const resp = await fetch(path, options);
        if (!resp.ok) {
            let detail = resp.statusText;
            try { detail = (await resp.json()).detail || detail; } catch (e) { /* 非 JSON 错误体 */ }
            throw new Error(`${resp.status} ${detail}`);
        }
        return resp.json();
    }

    function post(path, body) {
        return api(path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {})
        });
    }

    function patch(path, body) {
        return api(path, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {})
        });
    }

    function del(path) {
        return api(path, { method: 'DELETE' });
    }

    function num(value) {
        const n = Number(value || 0);
        if (n >= 100000000) return (n / 100000000).toFixed(1).replace(/\.0$/, '') + '亿';
        if (n >= 10000) return (n / 10000).toFixed(1).replace(/\.0$/, '') + '万';
        return String(n);
    }

    /* 字节 → 人类可读。下载管理页到处在用。 */
    function bytes(value) {
        const n = Number(value || 0);
        if (!n) return '—';
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let i = 0;
        let v = n;
        while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
        return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)}${units[i]}`;
    }

    function duration(sec) {
        const s = Math.round(Number(sec || 0));
        if (!s) return '—';
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        if (h) return `${h}:${String(m).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
        return `${m}:${String(s % 60).padStart(2, '0')}`;
    }

    function date(value) {
        if (!value) return '—';
        return String(value).slice(0, 16).replace('T', ' ');
    }

    const STATUS_LABEL = {
        queued: '排队中', fetching: '取音频', transcribing: '转写中',
        polish_pending: '待润色', polishing: '润色中', done: '已完成',
        failed: '失败', skipped: '已跳过', cancelled: '已取消'
    };
    const SINK_LABEL = { none: '自取', sqlite: '写回库', webhook: '回调' };

    function statusClass(status) {
        if (status === 'done') return 'badge-done';
        if (status === 'failed') return 'badge-failed';
        if (status === 'queued') return 'badge-registered';
        if (status === 'cancelled' || status === 'skipped') return 'badge-deleted';
        return 'badge-running';
    }

    function toast(message) {
        const el = document.createElement('div');
        el.className = 'toast';
        el.textContent = message;
        document.body.appendChild(el);
        setTimeout(() => el.remove(), 2600);
    }

    const helpers = {
        api, post, patch, del, num, bytes, duration, date, toast, statusClass,
        statusLabel: s => STATUS_LABEL[s] || s || '—',
        sinkLabel: s => SINK_LABEL[s] || s || '—'
    };

    /* 模板里用 $ah.bytes(...) 之类。common.js 是普通脚本、Alpine 是 defer，
       所以这个监听一定早于 Alpine 启动注册上。 */
    document.addEventListener('alpine:init', () => {
        window.Alpine.magic('ah', () => helpers);
    });

    return helpers;
})();
