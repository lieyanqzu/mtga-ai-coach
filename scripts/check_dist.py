"""检查源码包和 wheel 的许可、入口与文件清单。"""

import ast
import tarfile
import tomllib
import zipfile
from configparser import ConfigParser
from email.parser import BytesParser
from email.policy import default
from pathlib import Path, PurePosixPath


def main() -> None:
    """检查 dist 中的一对发布包，缺文件、许可不符或混入非源码文件时抛出异常。"""
    dist = Path("dist")
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    package = ast.parse(Path("src/mtga_coach/__init__.py").read_text(encoding="utf-8"))
    exported = {
        target.id: ast.literal_eval(node.value)
        for node in package.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name) and target.id in ("APP_NAME", "__version__")
    }
    assert exported["__version__"] == project["version"], "源码版本与包版本不一致"
    assert (
        Path("README.md").read_text(encoding="utf-8").startswith("# " + exported["APP_NAME"] + "\n")
    ), "README 的中文名称不一致"
    readme = Path("README.md").read_text(encoding="utf-8").splitlines()
    (sdist,) = dist.glob("*.tar.gz")
    (wheel,) = dist.glob("*.whl")
    modules = {p.relative_to("src").as_posix() for p in Path("src/mtga_coach").rglob("*.py")}
    assets = {
        p.relative_to("src").as_posix()
        for p in Path("src/mtga_coach/assets").rglob("*")
        if p.is_file()
    }
    allowed_assets = {
        f"mtga_coach/assets/gpt_niang/{name}.png"
        for name in (
            "neutral",
            "thinking",
            "warning",
            "happy",
            "wink",
            "determined",
            "blink",
            "sleep",
        )
    } | {
        "mtga_coach/assets/gpt_niang/LICENSE.txt",
        "mtga_coach/assets/gpt_niang/NOTICE.txt",
        "mtga_coach/assets/obs/index.html",
        "mtga_coach/assets/obs/overlay.css",
        "mtga_coach/assets/obs/overlay.js",
    }
    assert assets == allowed_assets, "素材目录含未确认的发行文件：" + str(assets ^ allowed_assets)
    docs = {
        ".gitignore",
        "README.md",
        "CONTRIBUTING.md",
        "pyproject.toml",
        "LICENSE",
        "uv.lock",
        "PKG-INFO",
    }
    expected = docs | {"src/" + item for item in modules | assets}
    for directory in ("scripts", "tests"):
        expected.update(p.as_posix() for p in Path(directory).glob("*.py"))
    with tarfile.open(sdist) as archive:
        names = {
            PurePosixPath(m.name).relative_to(sdist.name.removesuffix(".tar.gz")).as_posix()
            for m in archive
            if m.isfile()
        }
        source_readme = archive.extractfile(f"{sdist.name.removesuffix('.tar.gz')}/README.md")
        assert source_readme.read().decode().splitlines() == readme, "源码包 README 已过期"
        assert names == expected, names ^ expected
        info = BytesParser(policy=default).parsebytes(
            archive.extractfile(f"{sdist.name.removesuffix('.tar.gz')}/PKG-INFO").read()
        )
        assert info["Name"] == project["name"]
        assert info["Version"] == project["version"]
        assert info["Summary"] == project["description"], "源码包中文描述不一致"
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        (metadata,) = [item for item in names if item.endswith(".dist-info/METADATA")]
        directory = metadata.removesuffix("METADATA")
        allowed = {
            directory + item
            for item in ("METADATA", "WHEEL", "entry_points.txt", "RECORD", "licenses/LICENSE")
        }
        assert names == modules | assets | allowed, names ^ (modules | assets | allowed)
        info = BytesParser(policy=default).parsebytes(archive.read(metadata))
        assert info["Name"] == project["name"]
        assert info["Version"] == project["version"]
        assert info["Summary"] == project["description"], "wheel 中文描述不一致"
        assert info.get_payload(decode=True).decode().splitlines() == readme, "wheel 项目说明已过期"
        assert info["License-Expression"] == "GPL-3.0-only"
        assert archive.read(directory + "licenses/LICENSE") == Path("LICENSE").read_bytes()
        entries = ConfigParser()
        entries.read_string(archive.read(directory + "entry_points.txt").decode())
        assert dict(entries["console_scripts"]) == {
            "mtga-coach-mcp": "mtga_coach.mcp_server:main",
            "mtga-coach-overlay": "mtga_coach.overlay:main",
        }
    print(f"已核对 {sdist.name} 和 {wheel.name}，共 {len(modules)} 个模块。")


if __name__ == "__main__":
    main()
