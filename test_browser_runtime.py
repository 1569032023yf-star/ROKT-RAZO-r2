"""Offline runtime/ownership checks; no city, web request or business DB access."""
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import browser_runtime as runtime


class RuntimeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='ROKT runtime 空格 ')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.module=self.root/'node_modules/playwright'
        self.module.mkdir(parents=True)
        (self.module/'package.json').write_text('{"name":"playwright","version":"fixture"}')
        self.node=self.root/'node executable'
        self.node.write_text('fixture');self.node.chmod(0o755)

    def environment(self,**values):
        stack=ExitStack()
        stack.enter_context(patch.dict(os.environ,values,clear=True))
        stack.enter_context(patch.object(runtime.shutil,'which',return_value=str(self.node)))
        stack.enter_context(patch.object(runtime,'_browser_candidates',return_value=[]))
        return stack

    def test_relocatable_root_with_spaces_and_bundled_browser(self):
        with self.environment():value=runtime.resolve_browser_runtime(self.root)
        self.assertEqual(value,{'module':str(self.module),'node':str(self.node),'executable':'','error':''})

    def test_explicit_runtime_overrides(self):
        browser=self.root/'custom browser.exe';browser.write_text('fixture')
        module=self.root/'explicit package';module.mkdir();(module/'package.json').write_text('{}')
        with self.environment(ROKT_NODE_BINARY=str(self.node),ROKT_PLAYWRIGHT_MODULE=str(module),ROKT_PUBLIC_CHROME=str(browser)):
            value=runtime.resolve_browser_runtime(self.root)
        self.assertEqual((value['module'],value['node'],value['executable']),(str(module),str(self.node),str(browser)))

    def test_invalid_explicit_module_does_not_fall_back(self):
        with self.environment(ROKT_PLAYWRIGHT_MODULE='missing package'):
            value=runtime.resolve_browser_runtime(self.root)
        self.assertIn('dependency_unavailable',value['error'])

    def test_invalid_explicit_browser_does_not_fall_back(self):
        with self.environment(ROKT_PUBLIC_CHROME='missing browser.exe'):
            value=runtime.resolve_browser_runtime(self.root)
        self.assertIn('ROKT_PUBLIC_CHROME',value['error'])

    def test_missing_node_is_dependency_failure(self):
        with self.environment(),patch.object(runtime.shutil,'which',return_value=None):
            value=runtime.resolve_browser_runtime(self.root)
        self.assertIn('Node',value['error'])

    def test_packaged_windows_node_and_drivers_without_node_or_npm_on_path(self):
        drivers = self.root/'runtime/node_modules/playwright'
        drivers.mkdir(parents=True)
        (drivers/'package.json').write_text('{}')
        for arch, folder in [('AMD64', 'win-x64'), ('ARM64', 'win-arm64')]:
            node = self.root/'runtime'/folder/'node.exe'
            node.parent.mkdir()
            node.write_bytes(b'fixture')
            with self.subTest(arch=arch), patch.dict(os.environ, {'PROCESSOR_ARCHITEW6432': arch, 'PROCESSOR_ARCHITECTURE': 'x86'}, clear=True), patch.object(runtime.sys, 'platform', 'win32'), patch.object(runtime.shutil, 'which', return_value=None):
                result = runtime.resolve_browser_runtime(self.root)
                self.assertEqual(result['error'], '')
                self.assertEqual(result['node'], str(node))
                self.assertEqual(result['module'], str(drivers))

    def test_windows_edge_detection_in_standard_location(self):
        programs=self.root/'Program Files';edge=programs/'Microsoft/Edge/Application/msedge.exe'
        edge.parent.mkdir(parents=True);edge.write_text('fixture')
        with patch.dict(os.environ,{'ProgramFiles':str(programs)},clear=True),patch.object(runtime.sys,'platform','win32'),patch.object(runtime.shutil,'which',return_value=str(self.node)):
            value=runtime.resolve_browser_runtime(self.root)
        self.assertEqual(value['executable'],str(edge))


class RuntimeExecutionTests(unittest.TestCase):
    def setUp(self):
        self.node=shutil.which('node')
        if not self.node:self.skipTest('Node not installed; discovery checks still run')
        self.config={'module':'unloaded-test-package','node':self.node,'executable':'','error':''}

    def test_stdin_gate_preserves_unicode_and_literal_shell_text(self):
        value='路径 含空格 $(never-run) `never-run`'
        result=runtime.run_browser_script('console.log(JSON.stringify(JSON.parse(globalThis.__ROKT_INPUT__)));',{'value':value},self.config,3)
        self.assertEqual(result['status'],'completed')
        self.assertEqual(json.loads(result['stdout'])['value'],value)

    def test_missing_browser_is_not_reported_as_network_error(self):
        script='console.log(JSON.stringify({error:"browserType.launch: Executable doesn\\\'t exist at test-location"}));'
        result=runtime.run_browser_script(script,{},self.config,3)
        self.assertEqual(result['status'],'dependency_unavailable')

    @unittest.skipIf(sys.platform=='win32','POSIX real-process check; Windows job flow tested separately')
    def test_timeout_stops_owned_node_descendant(self):
        script="const c=require('child_process').spawn(process.execPath,['-e','setInterval(()=>{},1000)'],{stdio:'ignore'});console.log(JSON.stringify({pid:c.pid}));setInterval(()=>{},1000);"
        result=runtime.run_browser_script(script,{},self.config,0.5)
        self.assertTrue(result['timed_out'])
        pid=json.loads(result['stdout'].splitlines()[0])['pid']
        for _ in range(20):
            state=subprocess.run(['ps','-p',str(pid),'-o','stat='],capture_output=True,text=True).stdout.strip()
            if not state or state.startswith('Z'):break
            time.sleep(0.05)
        self.assertTrue(not state or state.startswith('Z'),f'Owned descendant still running: {pid}')

    def test_windows_job_assigned_before_input_and_closed_on_timeout(self):
        events=[]
        class Job:
            active=True
            def assign(self,proc):events.append('assign')
            def close(self):
                if self.active:events.append('close_job');self.active=False
        class Process:
            pid=12345;returncode=None
            def communicate(self,input=None,timeout=None):
                if input is not None:
                    assert 'assign' in events;events.append('release_input')
                    raise subprocess.TimeoutExpired('node',timeout)
                self.returncode=-1;return ('{}','')
            def poll(self):return self.returncode
            def kill(self):events.append('kill_owned_node');self.returncode=-1
        with patch.object(runtime.sys,'platform','win32'),patch.object(runtime,'_OwnedWindowsJob',Job),patch.object(runtime.subprocess,'Popen',return_value=Process()):
            result=runtime.run_browser_script('ignored',{},self.config,1)
        self.assertTrue(result['timed_out'])
        self.assertLess(events.index('assign'),events.index('release_input'))
        self.assertEqual(events.count('close_job'),1)

    def test_windows_job_failure_prevents_unsupervised_launch(self):
        with patch.object(runtime.sys,'platform','win32'),patch.object(runtime,'_OwnedWindowsJob',side_effect=OSError('job unavailable')),patch.object(runtime.subprocess,'Popen') as launch:
            result=runtime.run_browser_script('ignored',{},self.config,1)
        launch.assert_not_called()
        self.assertEqual(result['status'],'dependency_unavailable')

    def test_both_callers_propagate_dependency_unavailable(self):
        import maps_discovery
        import merchant_enrichment
        missing={**self.config,'error':'dependency_unavailable: offline fixture'}
        with tempfile.TemporaryDirectory() as d,patch.object(maps_discovery,'resolve_browser_runtime',return_value=missing):
            result=maps_discovery.MapsDiscovery(d).collect_city('Bellevue')
            self.assertEqual(result['status'],'dependency_unavailable')
            self.assertEqual(len(result['queries']),1)
        service=merchant_enrichment.MerchantEnrichment.__new__(merchant_enrichment.MerchantEnrichment)
        service.timeout_seconds=18
        with patch.object(merchant_enrichment,'resolve_browser_runtime',return_value=missing):
            observation=service._observe({'business_name':'Fixture'},[])
        self.assertEqual(merchant_enrichment.assess({'business_name':'Fixture'},observation)['state'],'dependency_unavailable')

    def test_real_node_launch_failure_is_dependency_for_both_scripts(self):
        import maps_discovery
        import merchant_enrichment
        with tempfile.TemporaryDirectory() as folder:
            module=Path(folder)/'fake playwright';module.mkdir()
            (module/'package.json').write_text('{"main":"index.js"}')
            (module/'index.js').write_text("module.exports={chromium:{launch:async()=>{throw new Error('fixture browser cannot start')}}};")
            config={**self.config,'module':str(module)}
            with patch.object(maps_discovery,'resolve_browser_runtime',return_value=config):
                result=maps_discovery.MapsDiscovery(Path(folder)/'maps')._scrape('offline fixture',1)
            self.assertEqual(result['status'],'dependency_unavailable')
            service=merchant_enrichment.MerchantEnrichment.__new__(merchant_enrichment.MerchantEnrichment)
            service.timeout_seconds=18
            with patch.object(merchant_enrichment,'resolve_browser_runtime',return_value=config):
                observation=service._observe({'business_name':'Fixture'},[])
            self.assertEqual(observation['status'],'dependency_unavailable')

    @unittest.skipUnless(os.environ.get('ROKT_TEST_PLAYWRIGHT_MODULE'),'Optional installed-package import only')
    def test_installed_playwright_import_without_browser_or_network(self):
        module=os.environ['ROKT_TEST_PLAYWRIGHT_MODULE']
        config={**self.config,'module':module}
        script="const p=require(process.env.ROKT_PLAYWRIGHT_MODULE);console.log(JSON.stringify({chromium:typeof p.chromium.launch,version:require(process.env.ROKT_PLAYWRIGHT_MODULE+'/package.json').version}));"
        result=runtime.run_browser_script(script,{},config,10)
        self.assertEqual(result['status'],'completed')
        self.assertEqual(json.loads(result['stdout'])['chromium'],'function')


if __name__=='__main__':unittest.main()
