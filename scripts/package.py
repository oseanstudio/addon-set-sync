"""Build the installable ZIP published on GitHub Releases."""
import argparse
import ast
from pathlib import Path
import re
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", required=True)
    parser.add_argument("--output", type=Path, default=Path("dist"))
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1] / "addon_set_sync"
    manifest = tomllib.loads((source / "blender_manifest.toml").read_text("utf-8"))
    version = manifest["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or args.tag != f"v{version}":
        parser.error("The release tag must match the extension manifest version.")

    init = ast.parse((source / "__init__.py").read_text("utf-8"))
    for node in init.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "bl_info" for target in node.targets):
            if ".".join(map(str, ast.literal_eval(node.value)["version"])) != version:
                parser.error("The Python add-on version must match the manifest.")
            break
    else:
        parser.error("The add-on is missing bl_info.")

    args.output.mkdir(parents=True, exist_ok=True)
    target = args.output / f"addon_set_sync-{version}.zip"
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for path in sorted(source.iterdir()):
            if path.is_file() and (path.suffix == ".py" or path.name in {"README.md", "LICENSE", "blender_manifest.toml"}):
                if path.suffix == ".py":
                    ast.parse(path.read_text("utf-8"))
                archive.write(path, path.name)
    print(target)


if __name__ == "__main__":
    main()
