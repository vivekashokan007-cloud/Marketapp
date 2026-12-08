import pathlib
import re
import subprocess
import unittest


class BnfWebViewBridge(unittest.TestCase):
    def test_injected_bridge_forwards_bnf_methods_and_results(self):
        root = pathlib.Path(__file__).resolve().parents[5]
        source = (root / 'app/src/main/java/com/marketradar/app/MainActivity.kt').read_text()
        injected = source.split('private fun injectNativeBridge()', 1)[1]
        script = re.search(r'val js = """(.*?)"""', injected, re.S).group(1)
        methods = {
            'getBnfPaperCard': [], 'getBnfPaperSettings': [],
            'setBnfPaperSettings': ['{}'], 'resetBnfPaperAccount': [250000],
            'requestBnfPaperAdmission': ['decision', 'legs'],
            'requestBnfPaperClose': ['plan'],
            'setBnfPaperSettlementValue': ['expiry', 50000, 'source'],
        }
        import json
        harness = '''const assert = require('node:assert/strict');
global.window = globalThis;
const calls = [];
global.AndroidBridge = new Proxy({}, {get: (_, name) => (...args) => {
    calls.push([name, args]); return 'native-result';
}});
'''
        harness += script + '\n'
        harness += 'const methods = ' + json.dumps(methods) + ';\n'
        harness += '''for (const [name, args] of Object.entries(methods)) {
    assert.equal(typeof window.NativeBridge[name], 'function', name);
    assert.equal(window.NativeBridge[name](...args), 'native-result');
    assert.deepEqual(calls.pop(), [name, args]);
}
'''
        subprocess.run(['node', '-e', harness], check=True)
