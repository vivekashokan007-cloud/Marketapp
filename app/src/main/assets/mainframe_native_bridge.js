(function installMainFrameBridge(methods) {
    'use strict';
    if (window.top !== window || location.origin !== 'https://vivekashokan007-cloud.github.io' ||
        !['/MarketVivi/', '/MarketVivi/index.html'].includes(location.pathname)) return;
    if (window.__mrBridgeInstalled) return;
    const rpc = window.__MrNativeRpc;
    const channel = window.__MrNativeGrant;
    if (!rpc || !channel || !window.crypto || !window.crypto.getRandomValues) return;
    const bytes = new Uint8Array(32);
    window.crypto.getRandomValues(bytes);
    const capability = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    channel.postMessage(JSON.stringify({ version: 1, capability, document: location.href }));
    const bridge = Object.create(null);
    for (const name of methods) {
        Object.defineProperty(bridge, name, { value: function () {
            const reply = JSON.parse(rpc.call(capability, name, JSON.stringify(Array.from(arguments))));
            if (!reply || reply.ok !== true) throw new Error(reply?.error || 'Native bridge unavailable');
            return reply.void ? undefined : reply.value;
        }, enumerable: true });
    }
    Object.freeze(bridge);
    Object.defineProperty(window, 'AndroidBridge', { value: bridge, configurable: false, writable: false });
    Object.defineProperty(window, '__mrBridgeInstalled', { value: true });
})(__MR_METHOD_NAMES__);
