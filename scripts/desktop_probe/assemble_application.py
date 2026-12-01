"""Assemble the managed desktop validation app; users launch only Qiban.exe.

The desktop input is copied with its own ``desktop-sources.zip`` and ``desktop-build.json``, which
record the shell's local sources and the published executable of that same ``build.ps1`` run. Both
the input directory and the assembled one are verified, so a program that does not match the
recorded build is refused before any output is written and again after the copy. The record keeps
the published file name ``Qiban.DesktopProbe.exe``; ``Qiban.exe`` is that same file renamed with
unchanged bytes, and ``uninstall.exe`` is one byte-identical copy of it. The alias is never a second
build: it only forwards to the neighbouring ``Qiban.exe --uninstall`` (see Program.cs), so every
digest - the build record, the installer identity and the installer's own re-check - stays about the
one published program.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path

from build_desktop_sources import PUBLISHED_EXE
from build_desktop_sources import verify as verify_desktop_build

MAIN_EXE = 'Qiban.exe'
ALIAS_EXE = 'uninstall.exe'


def resource_manifest(directory, entrypoint):
    manifest = json.loads((directory/'runtime-manifest.json').read_text(encoding='utf8'))
    if manifest['format'] != 1 or manifest['entrypoint'] != entrypoint:
        raise ValueError('Wrong resource package')
    return manifest['files']


def validate(directory, entrypoint):
    for row in resource_manifest(directory, entrypoint):
        file = (directory/row['path']).resolve(strict=True)
        if not file.is_relative_to(directory) or hashlib.sha256(file.read_bytes()).hexdigest() != row['sha256']:
            raise ValueError('Resource mismatch')


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_alias(directory):
    """The published uninstall entry: one byte-identical copy of the assembled main program.

    No build toolchain is added for it and no second program is published: the copy is refused when
    it is not exactly the main executable, so a stale or hand-edited alias can never ship.
    """
    directory = Path(directory)
    main, alias = directory/MAIN_EXE, directory/ALIAS_EXE
    if not main.is_file():
        raise ValueError('缺少已组装的 Qiban.exe，无法生成卸载入口')
    expected = digest(main)
    shutil.copyfile(main, alias)
    if digest(alias) != expected:
        alias.unlink()
        raise ValueError('卸载入口与主程序不是同一份程序文件')
    return alias


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ['desktop','storage','postgres','output']:
        parser.add_argument('--'+name, type=Path, required=True)
    qq = parser.add_mutually_exclusive_group()
    qq.add_argument('--qq-runtime', type=Path, help='Complete locally licensed QQ component directory')
    qq.add_argument('--qq-support', type=Path, help='Include Node.js and the Qiban adapter for local QQ import')
    parser.add_argument('--speech', type=Path)
    args = parser.parse_args()
    if json.loads((args.desktop/'managed-application.json').read_text(encoding='utf-8-sig')) != {'mode':'managed','format':1}:
        raise ValueError('Use build.ps1 -ManagedApplication for the desktop input')
    desktop = args.desktop.resolve(strict=True)
    storage, postgres = args.storage.resolve(strict=True), args.postgres.resolve(strict=True)
    validate(storage,'Qiban.Storage.exe')
    validate(postgres,'bin/postgres.exe')
    # The input shell is checked before any output exists, so a bad package leaves nothing behind.
    verify_desktop_build(desktop, desktop/PUBLISHED_EXE)
    output = args.output.resolve()
    shutil.copytree(desktop,output)
    (output/PUBLISHED_EXE).rename(output/MAIN_EXE)
    verify_desktop_build(output, output/MAIN_EXE)
    write_alias(output)
    shutil.copytree(storage,output/'resources/storage')
    shutil.copytree(postgres,output/'resources/postgres')
    if args.speech is not None:
        speech = args.speech.resolve(strict=True)
        validate(speech, 'Qiban.Speech.exe')
        shutil.copytree(speech, output/'resources/speech')
    if args.qq_runtime is not None:
        from companion_qq.native_resources import prepare_local_runtime, verify_runtime

        verify_runtime(args.qq_runtime)
        prepare_local_runtime(args.qq_runtime, output/'resources/qq')
    if args.qq_support is not None:
        from companion_qq.native_resources import matches, runtime_lock
        from qiban.desktop_qq_components import SUPPORT_FILES

        support = output/'resources/qq-support'
        support.mkdir()
        for entry in runtime_lock()['files']:
            if entry['path'] in SUPPORT_FILES:
                original = args.qq_support/entry['path']
                if not matches(original, entry):
                    raise ValueError('QQ support component digest mismatch: ' + entry['path'])
                shutil.copyfile(original, support/entry['path'])
        license_file = Path(__file__).with_name('upstream')/'node-24.15.0-LICENSE.txt'
        shutil.copyfile(license_file, support/'Node-LICENSE.txt')
    (output/'README.txt').write_text(
        '栖伴 Qiban\n'
        '双击 Qiban.exe 选择打开本机或连接 Linux 服务器。打开本机时，首次启动会在个人资料目录内初始化数据库与加密资料后台。\n'
        '远程模式使用 Windows OpenSSH 和经核对的服务器主机公钥，读取服务器账号的栖伴资料；断开后 Linux 后台继续运行。\n'
        '右上角「应用设置」可以启动或停止应用后台、收至托盘、打开应用使用说明、打开卸载准备和退出应用。\n'
        '关闭窗口时可选择退出应用、后台运行或取消。\n'
        '使用订阅版角色时，请在「模型与档位」登录 ChatGPT，授权栖伴并选择账号有权使用的模型。角色回复无需安装 Codex CLI。\n'
        '历史工具仅在调用 Codex App Server 时查找本机 Codex CLI。\n'
        '你的套餐可用于自己的活动和事先明确授权的后台任务。其他人的来信或评论不得触发使用你套餐的模型请求。\n'
        '在「平台与会话」配置 QQ 和 B 站。远程连接 Linux 时也可在此为 QQ、微信扫码及配对；官方客户端由服务器的用户服务运行。\n'
        '公开安装包的 QQ 客户端组件取自用户本机。在开始菜单打开「配置栖伴 QQ 组件」，选择 QQ 9.9.28-46928 安装目录或旧版栖伴的 resources/qq。\n'
        '安装、升级与卸载请使用配套安装包；卸载请从开始菜单的「卸载栖伴」、Windows 应用列表或本目录的\n'
        'uninstall.exe 进入卸载准备页，先保存备份或明确跳过，再确认卸载。\n'
        '免安装目录可先备份，再退出应用并手动删除程序文件夹。\n'
        '个人资料默认保留。卸载准备页可选择同时清空当前用户的 Qiban 个人资料；自己导出的备份请放在资料目录之外。\n'
        '必须保留整个应用目录，不能只复制 EXE。\n'
        'desktop-build.json 与 desktop-sources.zip 记录本包桌面外壳的源码与清单。\n',
        encoding='utf8')
    print(json.dumps({'application':str(output/MAIN_EXE),'alias':str(output/ALIAS_EXE),
                      'bytes':sum(p.stat().st_size for p in output.rglob('*') if p.is_file())}))


if __name__ == '__main__':
    main()
