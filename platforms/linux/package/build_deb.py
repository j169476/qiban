"""Build the Ubuntu 24.04 amd64 platform bridge package in a clean staging tree."""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BRIDGES = ROOT / "platforms/linux/bridges"
DEPENDENCIES = "python3 (>= 3.12), python3 (<< 3.13), openssh-client, libpq5"
OPTIONAL = ("python3-gi, gir1.2-atspi-2.0, gir1.2-gtk-3.0, gir1.2-webkit2-4.1, "
            "xvfb, xauth, openbox, xdotool, x11-utils, at-spi2-core, python3-pyzbar, gnome-keyring")


def put(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(mode)


def copy(root, relative, destination):
    src = root / relative
    if src.is_symlink() or not src.is_file() or not src.resolve().is_relative_to(root):
        raise ValueError(f"Expected a regular source file: {relative}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, destination)
    destination.chmod(0o644)


def stage(tree, wheels, version):
    lib = tree / "usr/lib/qiban"
    vendor = lib / "vendor"
    subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", "install",
                    "--isolated", "--no-index", "--only-binary=:all:", "--find-links", str(wheels),
                    "--ignore-installed", "--no-compile", "--target", str(vendor),
                    "-r", str(BRIDGES / "requirements.txt")], check=True)
    # The product exposes its own entry point. Wheel-generated launchers reference the build interpreter.
    generated_bin = vendor / "bin"
    if generated_bin.is_dir():
        shutil.rmtree(generated_bin)
    sources = ROOT / "src"
    patterns = (
        "qiban/__init__.py", "qiban/linux_bridge/*.py", "qiban/remote_host*.py",
        "qiban/archived_account_settings.py", "qiban/desktop_*.py", "companion_core/*.py",
        "companion_core/*.json", "companion_core/sql/*.sql", "companion_core/history_model/LICENSE.txt",
        "companion_core/history_model/tokenizer.json", "companion_core/history_model/model_quantized.onnx",
        "bili_assistant/*.py",
        "bili_assistant/defaults/*.yaml", "companion_codex/*.py", "companion_service/__init__.py",
        "companion_service/local_adapter.py", "companion_service/task_runner.py", "companion_service/recovery.py",
        "companion_qq/__init__.py", "companion_qq/native_process.py", "companion_qq/config.py",
        "companion_qq/file_replies.py", "companion_qq/voice_settings.py",
    )
    for pattern in patterns:
        files = sorted(sources.glob(pattern))
        if not files:
            raise ValueError(f"No sources match {pattern}")
        for file in files:
            if file.name.startswith(("desktop_wechat", "desktop_qq")):
                continue  # OS-specific clients are provided by linux_bridge.
            relative = file.relative_to(sources)
            copy(sources, relative, lib / "app" / relative)
    for command, launcher, module in (("qiban-bridges", "main.py", "qiban.linux_bridge.__main__"),
                                      ("qiban-management", "management.py", "qiban.remote_host"),
                                      ("qiban-clients", "clients.py", "qiban.linux_bridge.managed_clients"),
                                      ("qiban-connect", "connect.py", "qiban.linux_bridge.control_window")):
        put(lib / launcher, "import sys\nfrom pathlib import Path\n"
            "root = Path(__file__).resolve().parent\n"
            "sys.path[:0] = [str(root / 'app'), str(root / 'vendor')]\n"
            f"from {module} import main\nraise SystemExit(main())\n")
        put(tree / "usr/bin" / command,
            f'#!/bin/sh\nexec /usr/bin/python3 -IB /usr/lib/qiban/{launcher} "$@"\n', 0o755)
    unit = (BRIDGES / "qiban-bridges.service").read_text(encoding="utf-8")
    old_entry = "ExecStart=%h/.local/bin/qiban-bridges watch"
    if unit.count(old_entry) != 1:
        raise ValueError("Unexpected source service entry point")
    put(tree / "usr/lib/systemd/user/qiban-bridges.service",
        unit.replace(old_entry, "ExecStart=/usr/bin/qiban-bridges watch"))
    copy(BRIDGES, "qiban-management.service", tree / "usr/lib/systemd/user/qiban-management.service")
    copy(BRIDGES, "qiban-connect.desktop", tree / "usr/share/applications/qiban-connect.desktop")
    for filename in ("qiban-client-display.service", "qiban-client@.service"):
        copy(BRIDGES, filename, tree / "usr/lib/systemd/user" / filename)
    docs = tree / "usr/share/doc/qiban"
    copy(ROOT, "LICENSE", docs / "copyright")
    copy(ROOT, "THIRD_PARTY_NOTICES.md", docs / "THIRD_PARTY_NOTICES.md")
    copy(BRIDGES, "README.md", docs / "README.md")
    for filename in ("bilibili_api_python-17.4.2.tar.gz", "qrcode-terminal-0.8.tar.gz"):
        copy(ROOT, Path("scripts/desktop_probe/upstream") / filename, docs / "upstream" / filename)
    files = sorted(p for p in tree.rglob("*") if p.is_file())
    size = (sum(p.stat().st_size for p in files) + 1023) // 1024
    put(tree / "DEBIAN/control",
        f"Package: qiban\nVersion: {version}\nSection: net\nPriority: optional\n"
        "Architecture: amd64\nMaintainer: Qiban maintainers <noreply@users.noreply.github.com>\n"
        f"Installed-Size: {size}\nDepends: {DEPENDENCIES}\n"
        f"Recommends: postgresql-16, dbus-user-session\nSuggests: {OPTIONAL}\nHomepage: https://github.com/j169476/qiban\n"
        "Description: Qiban role service, SSH management and platform bridges for Ubuntu 24.04\n"
        " Shared conversation runtime and user-session transports backed by PostgreSQL.\n")
    put(tree / "DEBIAN/md5sums", "".join(
        f"{hashlib.md5(p.read_bytes(), usedforsecurity=False).hexdigest()}  {p.relative_to(tree)}\n" for p in files))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheels", type=Path, required=True, help="Resolved Linux wheels for bridges/requirements.txt")
    parser.add_argument("--output", type=Path, required=True, help="Directory for the finished .deb")
    args = parser.parse_args()
    if (sys.version_info[:2] != (3, 12)
            or subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip() != "amd64"):
        parser.error("Build on Ubuntu 24.04 amd64 with Python 3.12")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "package"
        tree.mkdir()
        stage(tree, args.wheels.resolve(strict=True), version)
        output = args.output / f"qiban_{version}_amd64.deb"
        artifact = Path(tmp) / output.name
        env = dict(os.environ, SOURCE_DATE_EPOCH=os.environ.get("SOURCE_DATE_EPOCH", "0"))
        subprocess.run(["dpkg-deb", "--root-owner-group", "--threads-max=2", "--build", tree, artifact],
                       env=env, check=True)
        with tempfile.NamedTemporaryFile(dir=args.output, delete=False) as staged:
            try:
                with artifact.open("rb") as source:
                    shutil.copyfileobj(source, staged)
                os.chmod(staged.name, 0o644)
                os.replace(staged.name, output)
            finally:
                Path(staged.name).unlink(missing_ok=True)
        print(f"{hashlib.sha256(output.read_bytes()).hexdigest()}  {output.name}")


if __name__ == "__main__":
    main()
