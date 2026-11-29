"""Check source versions and, optionally, the installed plugin without starting it."""

import argparse
import hashlib
import json
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from bili_assistant import __version__  # noqa: E402
from companion_codex import __version__ as codex_version  # noqa: E402
from companion_core import __version__ as core_version  # noqa: E402
from qiban.linux_bridge import __version__ as linux_version  # noqa: E402


def inspect(project, installed=None):
    plugin = project / "plugins" / "qiban"
    versions = {"python": __version__, "core": core_version, "codex_bridge": codex_version,
                "core_package": tomllib.loads((project / "packages/companion-core/pyproject.toml").read_text(
                    encoding="utf-8"))["project"]["version"], "package": tomllib.loads(
        (project / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]}
    for name in ("plugin.json", ".codex-plugin/plugin.json"):
        versions[name] = json.loads((plugin / name).read_text(encoding="utf-8"))["version"]
    for name in ("companion-qq", "companion-wechat"):
        versions[name] = tomllib.loads((project / "packages" / name / "pyproject.toml").read_text(
            encoding="utf-8"))["project"]["version"]
    desktop = ET.parse(project / "scripts/desktop_probe/Qiban.DesktopProbe.csproj")
    versions["desktop"] = desktop.findtext("./PropertyGroup/Version", "")
    versions["desktop_product"] = desktop.findtext("./PropertyGroup/InformationalVersion", "$(Version)").replace(
        "$(Version)", versions["desktop"])
    file_version = desktop.findtext("./PropertyGroup/FileVersion")
    mismatches = []
    versions["linux"] = linux_version
    package_version = versions["package"]
    if file_version != package_version + ".0" * (4 - len(package_version.split("."))):
        mismatches.append("desktop FileVersion")
    if installed is not None:
        for relative in ("plugin.json", ".codex-plugin/plugin.json", ".mcp.json", "mcp.json",
                         "scripts/run.py", "scripts/browser-login.mjs", "hooks/lifecycle.py", "hooks/hooks.json",
                         "skills/qiban-bilibili/SKILL.md", "skills/qiban-bilibili/agents/openai.yaml",
                          "skills/qiban-wechat/SKILL.md", "skills/qiban-wechat/agents/openai.yaml",
                          "skills/qiban-qq/SKILL.md", "skills/qiban-qq/agents/openai.yaml",
                          "skills/qiban-local/SKILL.md", "skills/qiban-local/agents/openai.yaml",
                         "skills/qiban/SKILL.md", "skills/qiban/agents/openai.yaml",
                         "skills/qiban-admin/SKILL.md", "skills/qiban-admin/agents/openai.yaml"):
            source, target = plugin / relative, installed / relative
            if not target.is_file() or hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(
                target.read_bytes()
            ).digest():
                mismatches.append(relative)
        source_runtime, target_runtime = plugin / "runtime.json", installed / "runtime.json"
        if source_runtime.exists() and (
            not target_runtime.exists() or json.loads(source_runtime.read_text(encoding="utf-8")) !=
            json.loads(target_runtime.read_text(encoding="utf-8"))
        ):
            mismatches.append("runtime.json")
    return {"ok": len(set(versions.values())) == 1 and not mismatches, "versions": versions,
            "windows_file_version": file_version,
            "installed_checked": installed is not None, "mismatches": mismatches}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", type=Path)
    args = parser.parse_args()
    result = inspect(Path(__file__).resolve().parents[1], args.installed)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["ok"] else 1)
