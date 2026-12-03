"""Check installed project runtime; optional browser probe opens only about:blank."""
from pathlib import Path
import argparse
import json
import subprocess
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from browser_runtime import resolve_browser_runtime,run_browser_script

PROBE=r'''
const input=JSON.parse(globalThis.__ROKT_INPUT__);
const {chromium}=require(process.env.ROKT_PLAYWRIGHT_MODULE);
(async()=>{let browser;try{
 browser=await chromium.launch({headless:true,...(input.executable?{executablePath:input.executable}:{}),timeout:20000});
 const page=await browser.newPage();await page.goto('about:blank');
 console.log(JSON.stringify({ok:true,browser_version:browser.version(),page:page.url()}));
}catch(e){console.log(JSON.stringify({ok:false,error:String(e).slice(0,600)}));process.exitCode=1}
finally{if(browser)await browser.close()}})();
'''
def probe_browser(runtime):
    result = run_browser_script(PROBE, {'executable': runtime['executable']}, runtime, 35)
    try:
        return json.loads(result['stdout'].strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'ok': False, 'error': result.get('error') or result.get('stderr', '')[-600:]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--launch-browser', action='store_true')
    parser.add_argument('--install-missing-browser', action='store_true')
    args = parser.parse_args()
    runtime = resolve_browser_runtime(ROOT)
    report = {'runtime': runtime, 'python': sys.version.split()[0]}
    ok = not runtime['error']
    if ok:
        module = Path(runtime['module'])
        report['playwright_version'] = json.loads((module/'package.json').read_text(encoding='utf-8'))['version']
        if args.launch_browser:
            probe = probe_browser(runtime)
            missing = "executable doesn't exist" in str(probe.get('error', '')).lower()
            if missing and args.install_missing_browser and not runtime['executable']:
                print('Downloading project Chromium...', flush=True)
                subprocess.run([runtime['node'], str(module/'cli.js'), 'install', 'chromium'], check=True)
                probe = probe_browser(runtime)
            report['browser_probe'] = probe
            ok = probe.get('ok', False)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if ok else 1)
