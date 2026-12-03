"""Discover a relocatable, uncredentialed Playwright runtime and own its children.

Only explicit runtime overrides, standard application paths and PATH are read.
No user browser profiles, private app configuration or credentials are inspected.
"""
from __future__ import annotations

from pathlib import Path
import json
import os
import platform
import shutil
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parent


def _browser_candidates():
    if sys.platform == 'win32':
        bases=[os.environ.get(k,'') for k in ('ProgramFiles','ProgramFiles(x86)','LOCALAPPDATA')]
        return [Path(base)/suffix for suffix in (
            'Google/Chrome/Application/chrome.exe','Microsoft/Edge/Application/msedge.exe'
        ) for base in bases if base]
    if sys.platform == 'darwin':
        return [Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'),
                Path('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge'),
                Path.home()/'Applications/Google Chrome.app/Contents/MacOS/Google Chrome']
    return [Path(p) for name in ('google-chrome','google-chrome-stable','chromium','chromium-browser','microsoft-edge') if (p:=shutil.which(name))]


def resolve_browser_runtime(root=ROOT):
    """Return module/node/executable/error; an empty executable means bundled Chromium.

    Explicit invalid overrides are errors, never silently replaced. The package
    directory is relative to root by default, so copying/installing the project on
    another machine needs no developer-home paths.
    """
    root=Path(root).resolve()
    result={'module':'','node':'','executable':'','error':''}
    node_override=os.environ.get('ROKT_NODE_BINARY','').strip()
    runtime_dir=root/'runtime'
    bundled=sys.platform=='win32' and runtime_dir.is_dir()
    if bundled and not node_override:
        arch=(os.environ.get('PROCESSOR_ARCHITEW6432') or os.environ.get('PROCESSOR_ARCHITECTURE') or platform.machine()).lower()
        directory={'amd64':'win-x64','x86_64':'win-x64','arm64':'win-arm64','aarch64':'win-arm64'}.get(arch)
        if not directory:
            result['error']=f'dependency_unavailable: 此交付包支持 64 位 Windows，当前架构为 {arch}'
            return result
        binary=runtime_dir/directory/'node.exe'
        if not binary.is_file():
            result['error']='dependency_unavailable: 包内缺少 '+str(binary)+'，请完整解压新版安装包'
            return result
        node=str(binary)
    else:
        node=shutil.which(node_override or 'node')
    if not node and node_override:
        candidate=Path(node_override).expanduser()
        if not candidate.is_absolute():candidate=root/candidate
        if candidate.is_file():node=str(candidate.resolve())
    if not node:
        result['error']='dependency_unavailable: Node 可执行程序不存在；请安装 Node 或设置 ROKT_NODE_BINARY'
        return result
    result['node']=str(Path(node).resolve())
    module_override=os.environ.get('ROKT_PLAYWRIGHT_MODULE','').strip()
    module=Path(module_override).expanduser() if module_override else (runtime_dir if bundled else root)/'node_modules'/'playwright'
    if not module.is_absolute():module=root/module
    if not (module/'package.json').is_file():
        result['error']='dependency_unavailable: Playwright 包不存在；请在项目目录运行 npm install 或核对 ROKT_PLAYWRIGHT_MODULE'
        return result
    result['module']=str(module.resolve())
    browser_override=os.environ.get('ROKT_PUBLIC_CHROME','').strip()
    if browser_override:
        browser=Path(browser_override).expanduser()
        if not browser.is_absolute():browser=root/browser
        if not browser.is_file():
            result['error']='dependency_unavailable: ROKT_PUBLIC_CHROME 指定的浏览器不存在'
            return result
        result['executable']=str(browser.resolve())
    else:
        result['executable']=next((str(p) for p in _browser_candidates() if p.is_file()),'')
    return result


def is_dependency_failure(message):
    text=str(message or '').lower()
    return any(token in text for token in (
        'dependency_unavailable','cannot find module','cannot find package',
        "executable doesn't exist",'executable does not exist','browser executable not found',
        'please run the following command to download new browsers',
        'error while loading shared libraries','host system is missing dependencies',
        'failed to launch the browser process','spawn enoent','spawn eacces',
        'invalid package config','enoent','eacces',
    ))


class _OwnedWindowsJob:
    """Kill-on-close Job Object for just this task's Node/Chrome descendants."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._ctypes=ctypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        self._kernel=kernel
        class BASIC(ctypes.Structure):
            _fields_=[('PerProcessUserTimeLimit',ctypes.c_int64),('PerJobUserTimeLimit',ctypes.c_int64),
                ('LimitFlags',wintypes.DWORD),('MinimumWorkingSetSize',ctypes.c_size_t),
                ('MaximumWorkingSetSize',ctypes.c_size_t),('ActiveProcessLimit',wintypes.DWORD),
                ('Affinity',ctypes.c_size_t),('PriorityClass',wintypes.DWORD),('SchedulingClass',wintypes.DWORD)]
        class IO(ctypes.Structure):
            _fields_=[(name,ctypes.c_uint64) for name in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
        class EXTENDED(ctypes.Structure):
            _fields_=[('BasicLimitInformation',BASIC),('IoInfo',IO),('ProcessMemoryLimit',ctypes.c_size_t),
                ('JobMemoryLimit',ctypes.c_size_t),('PeakProcessMemoryUsed',ctypes.c_size_t),('PeakJobMemoryUsed',ctypes.c_size_t)]
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype=wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD]
        kernel.SetInformationJobObject.restype=wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype=wintypes.BOOL
        kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        kernel.CloseHandle.restype=wintypes.BOOL
        self.handle=kernel.CreateJobObjectW(None,None)
        if not self.handle:raise ctypes.WinError(ctypes.get_last_error())
        limits=EXTENDED();limits.BasicLimitInformation.LimitFlags=0x00002000
        if not kernel.SetInformationJobObject(self.handle,9,ctypes.byref(limits),ctypes.sizeof(limits)):
            error=ctypes.WinError(ctypes.get_last_error());self.close();raise error

    def assign(self,proc):
        if not self._kernel.AssignProcessToJobObject(self.handle,int(proc._handle)):
            raise self._ctypes.WinError(self._ctypes.get_last_error())

    def close(self):
        if self.handle:
            self._kernel.CloseHandle(self.handle);self.handle=None


def _stop_owned(proc,job):
    if job is not None:
        job.close()
        if proc.poll() is None:proc.kill()
    elif sys.platform=='win32':
        # This path is only used before input is released, so no browser exists.
        if proc.poll() is None:proc.kill()
    else:
        try:os.killpg(proc.pid,signal.SIGTERM)
        except ProcessLookupError:pass
    try:
        return proc.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        if sys.platform!='win32':
            try:os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError:pass
        elif proc.poll() is None:proc.kill()
        return proc.communicate(timeout=3)


def run_browser_script(script,payload,runtime,timeout_seconds):
    """Execute Node with a stdin gate before any Playwright/browser startup.

    On Windows the process is attached to its own kill-on-close Job Object before
    releasing stdin. Thus Chrome cannot launch before subtree ownership exists.
    Closing that job kills only these created descendants, never all Chrome tasks.
    """
    base={'stdout':'','stderr':'','returncode':None,'timed_out':False,'status':'dependency_unavailable','error':''}
    if runtime.get('error'):
        return {**base,'error':runtime['error']}
    bootstrap="globalThis.__ROKT_INPUT__=require('fs').readFileSync(0,'utf8');\nprocess.env.ROKT_PLAYWRIGHT_MODULE="+json.dumps(runtime['module'])+";\n"+script
    job=None;proc=None
    try:
        if sys.platform=='win32':job=_OwnedWindowsJob()
        kwargs={'start_new_session':True} if sys.platform!='win32' else {'creationflags':getattr(subprocess,'CREATE_NO_WINDOW',0x08000000)}
        proc=subprocess.Popen([runtime['node'],'-e',bootstrap],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding='utf-8',errors='replace',**kwargs)
        if job is not None:job.assign(proc)
        try:
            out,err=proc.communicate(json.dumps(payload),timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            out,err=_stop_owned(proc,job)
            return {**base,'status':'timeout','timed_out':True,'stdout':out,'stderr':err,'returncode':proc.returncode,'error':'public_browser_timeout'}
        message=err
        try:
            record=json.loads(out.strip().splitlines()[-1])
            if isinstance(record,dict):message+=' '+str(record.get('error',''))
        except (ValueError,IndexError):pass
        dependency=is_dependency_failure(message)
        return {**base,'stdout':out,'stderr':err,'returncode':proc.returncode,
            'status':'dependency_unavailable' if dependency else 'completed',
            'error':'dependency_unavailable: 浏览器或 Playwright 启动依赖不可用，请检查安装与显式运行时配置' if dependency else ''}
    except (OSError,ValueError) as exc:
        if proc is not None:_stop_owned(proc,job)
        return {**base,'error':'dependency_unavailable: 无法建立独立浏览器运行时（'+type(exc).__name__+'）'}
    except BaseException:
        if proc is not None:_stop_owned(proc,job)
        raise
    finally:
        if job is not None:job.close()
