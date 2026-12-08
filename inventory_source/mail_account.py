"""Local Windows credential setup and TLS authentication check for internal mail."""

import argparse
import ctypes
from ctypes import wintypes
import getpass
import imaplib
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import tempfile
import warnings


def file_settings(path):
    if not path or not path.is_file():
        return {}
    settings = {}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        key, separator, value = line.partition('=')
        if separator and not key.lstrip().startswith('#') and value.strip() and not value.strip().startswith('__'):
            settings[key.strip()] = value.strip()
    return settings


def _mailbox(value):
    return value if re.fullmatch(r'[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+', value) else ''


SETTINGS_PATH = Path(__file__).with_name('.env')
_local_profile = file_settings(SETTINGS_PATH)
ACCOUNT = _mailbox(_local_profile.get('BD_SMTP_USER', ''))
TEST_RECIPIENT = _mailbox(_local_profile.get('BD_TEST_EMAIL', ''))
del _local_profile
TARGET = 'ROKT-RAZO-r2/mail/' + ACCOUNT
PROFILE = {
    'BD_SMTP_HOST': 'smtp.exmail.qq.com',
    'BD_SMTP_PORT': '465',
    'BD_SMTP_SSL': 'true',
    'BD_SMTP_USER': ACCOUNT,
    'BD_FROM_EMAIL': ACCOUNT,
    'BD_IMAP_HOST': 'imap.exmail.qq.com',
    'BD_IMAP_PORT': '993',
    'BD_IMAP_SSL': 'true',
    'BD_IMAP_USER': ACCOUNT,
    'BD_TEST_EMAIL': TEST_RECIPIENT,
    'BD_TEST_MODE': 'true',
    'ROKT_INTERNAL_QA_ENABLED': 'true',
}
PASSWORD_KEYS = ('BD_SMTP_PASS', 'BD_IMAP_PASS')


class Credential(ctypes.Structure):
    _fields_ = [
        ('flags', wintypes.DWORD), ('type', wintypes.DWORD),
        ('target', wintypes.LPWSTR), ('comment', wintypes.LPWSTR),
        ('last_written', wintypes.FILETIME), ('size', wintypes.DWORD),
        ('blob', ctypes.POINTER(ctypes.c_ubyte)), ('persist', wintypes.DWORD),
        ('attribute_count', wintypes.DWORD), ('attributes', ctypes.c_void_p),
        ('target_alias', wintypes.LPWSTR), ('username', wintypes.LPWSTR),
    ]


def _credential_api():
    api = ctypes.WinDLL('Advapi32', use_last_error=True)
    api.CredReadW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(ctypes.POINTER(Credential)))
    api.CredReadW.restype = wintypes.BOOL
    api.CredWriteW.argtypes = (ctypes.POINTER(Credential), wintypes.DWORD)
    api.CredWriteW.restype = wintypes.BOOL
    api.CredFree.argtypes = (ctypes.c_void_p,)
    api.CredFree.restype = None
    return api


def read_password():
    if sys.platform != 'win32' or not ACCOUNT or not TEST_RECIPIENT:
        return ''
    api = _credential_api()
    pointer = ctypes.POINTER(Credential)()
    if not api.CredReadW(TARGET, 1, 0, ctypes.byref(pointer)):
        if ctypes.get_last_error() == 1168:
            return ''
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        value = pointer.contents
        if value.username != ACCOUNT:
            return ''
        return ctypes.string_at(value.blob, value.size).decode('utf-16-le')
    finally:
        api.CredFree(pointer)


def write_password(password):
    if not password or len(password) > 256 or not password.isascii() or not password.isprintable():
        raise ValueError('授权码格式无效。')
    data = password.encode('utf-16-le')
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    credential = Credential(type=1, target=TARGET, size=len(buffer), blob=buffer,
                            persist=2, username=ACCOUNT)
    try:
        if not _credential_api().CredWriteW(ctypes.byref(credential), 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        ctypes.memset(buffer, 0, len(buffer))


def mail_settings(path):
    if not ACCOUNT or not TEST_RECIPIENT:
        return {}
    keys = (*PROFILE, *PASSWORD_KEYS, 'ROKT_MAIL_WINDOWS_CREDENTIAL')
    values = file_settings(path)
    settings = {key: os.environ.get(key) or values[key] for key in keys
                if os.environ.get(key) or key in values}
    if values.get('ROKT_MAIL_WINDOWS_CREDENTIAL') == ACCOUNT:
        # Never forward this stored credential to a host or account changed by
        # environment variables or a subsequent edit.
        identity_keys = set(PROFILE) - {'BD_TEST_MODE', 'ROKT_INTERNAL_QA_ENABLED'}
        if all(settings.get(key) == PROFILE[key] for key in identity_keys):
            password = read_password()
            if password:
                settings.update({key: password for key in PASSWORD_KEYS})
        else:
            for key in PASSWORD_KEYS:
                settings.pop(key, None)
    return settings


def save_profile(path):
    profile = {**PROFILE, 'ROKT_MAIL_WINDOWS_CREDENTIAL': ACCOUNT}
    mode = file_settings(path).get('BD_TEST_MODE')
    if mode in ('true','false'):
        profile['BD_TEST_MODE'] = mode
    previous = path.read_text(encoding='utf-8-sig').splitlines() if path.exists() else []
    retained = [line for line in previous if line.partition('=')[0].strip() not in (*profile, *PASSWORD_KEYS)]
    lines = [*retained, *(f'{key}={value}' for key, value in profile.items())]
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     prefix='.mail-profile-', delete=False) as stream:
        pending = Path(stream.name)
        stream.write('\n'.join(lines) + '\n')
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def check_connections(settings):
    if not settings:
        print('尚未保存本机邮箱配置。', flush=True)
        return False
    if (settings.get('BD_TEST_MODE') not in ('true','false')
            or any(settings.get(key) != value for key, value in PROFILE.items() if key != 'BD_TEST_MODE')):
        print('配置与指定账号、服务器或内部测试范围不一致。', flush=True)
        return False
    if not all(settings.get(key) for key in PASSWORD_KEYS):
        print('当前 Windows 用户没有已保存的授权码。', flush=True)
        return False
    context = ssl.create_default_context()
    smtp_ok = imap_ok = False
    try:
        with smtplib.SMTP_SSL(PROFILE['BD_SMTP_HOST'], int(PROFILE['BD_SMTP_PORT']),
                              context=context, timeout=12) as smtp:
            smtp.login(ACCOUNT, settings['BD_SMTP_PASS'])
        smtp_ok = True
        print('SMTP TLS 与账号登录通过。', flush=True)
    except smtplib.SMTPAuthenticationError as error:
        print(f'SMTP 登录未通过，服务器状态码 {error.smtp_code}。', flush=True)
    except (OSError, smtplib.SMTPException) as error:
        print(f'SMTP 连接未通过（{type(error).__name__}）。', flush=True)
    try:
        with imaplib.IMAP4_SSL(PROFILE['BD_IMAP_HOST'], int(PROFILE['BD_IMAP_PORT']),
                              ssl_context=context, timeout=12) as imap:
            imap.login(ACCOUNT, settings['BD_IMAP_PASS'])
            imap_ok = imap.select('INBOX', readonly=True)[0] == 'OK'
        print('IMAP TLS、账号登录及收件箱只读访问通过。' if imap_ok
              else 'IMAP 登录通过，收件箱只读访问未通过。', flush=True)
    except (OSError, imaplib.IMAP4.error) as error:
        print(f'IMAP 登录或访问未通过（{type(error).__name__}）。', flush=True)
    return smtp_ok and imap_ok


def main():
    parser = argparse.ArgumentParser(description='r2 企业邮箱本机配置')
    parser.add_argument('--check', action='store_true', help='只核验现有 SMTP 与 IMAP 配置')
    args = parser.parse_args()
    try:
        if not ACCOUNT or not TEST_RECIPIENT:
            print('请先在 inventory_source/.env 填写 BD_SMTP_USER 与 BD_TEST_EMAIL。')
            return 1
        if not args.check:
            if sys.platform != 'win32' or not sys.stdin.isatty():
                print('请在 Windows 本地交互终端打开此工具。')
                return 1
            print(f'发件账号 {ACCOUNT}，内部测试收件人 {PROFILE["BD_TEST_EMAIL"]}。')
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                password = getpass.getpass('请输入新授权码（不回显），按 Enter 保存：')
            if not password:
                print('未输入授权码，配置未改动。')
                return 1
            write_password(password)
            del password
            save_profile(SETTINGS_PATH)
            print('授权码已存入当前 Windows 用户的凭据管理器。')
        return 0 if check_connections(mail_settings(SETTINGS_PATH)) else 1
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        print('\n输入已取消。')
        return 1
    except (OSError, ValueError) as error:
        print(f'邮箱配置未完成（{type(error).__name__}）。')
        return 1


if __name__ == '__main__':
    sys.exit(main())
