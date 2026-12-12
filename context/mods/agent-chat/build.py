#!/usr/bin/env python3
"""Stage the pinned Agent Chat mod with the opt-in HOS view."""

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path


HERE = Path(__file__).resolve().parent
MOD_TREE_SHA256 = "7881c36588e73f0a070550f917dc369aa3d98dce0408cc705b55b0015b59f1eb"


def verify_tree(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"unsupported Agent Chat entry {path.relative_to(root)}")
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\x00")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    if digest.hexdigest() != MOD_TREE_SHA256:
        raise ValueError("Agent Chat files differ from the pinned source tree")


def patch_main(text):
    anchors = (
        (
            'import { View, div, svg, image } from "gpui-kit";',
            'import { View, div, svg, image } from "gpui-kit";\n'
            'import { initHosManaged, renderHosManaged } from "./hos-managed-view.js";',
        ),
        (
            "    const p = props();\n    this.terminal = resolveTerminal();",
            '    const p = props();\n    if (p && Object.hasOwn(p, "hosManagedWorker")) {\n'
            "      initHosManaged(this, p.hosManagedWorker, cx);\n      return;\n    }\n"
            "    this.terminal = resolveTerminal();",
        ),
        (
            "  render(cx) {\n    const t = theme();",
            "  render(cx) {\n    if (this.hosManaged) return renderHosManaged(this);\n"
            "    const t = theme();",
        ),
    )
    for old, new in anchors:
        if text.count(old) != 1:
            raise ValueError("Agent Chat patch no longer matches the pinned source")
        text = text.replace(old, new)
    return text


def build(source, client, output):
    if source.is_symlink() or not source.is_dir():
        raise ValueError("provide the pinned Agent Chat source directory")
    if not client.is_absolute() or not client.is_file() or not os.access(client, os.X_OK):
        raise ValueError("provide the absolute installed hos-managed-chat executable")
    client = client.resolve(strict=True)
    if output.name != "agent-chat" or not output.parent.is_dir():
        raise ValueError("provide a new agent-chat directory in an existing staging folder")
    if output.exists() or output.is_symlink():
        raise ValueError("the staging destination already exists")

    with tempfile.TemporaryDirectory(prefix=".hos-managed-chat-", dir=output.parent) as temp:
        root = Path(temp) / "agent-chat"
        shutil.copytree(source, root, symlinks=True)
        verify_tree(root)
        main = root / "main.js"
        main.write_text(patch_main(main.read_text(encoding="utf-8")), encoding="utf-8")
        for name in ("hos-managed-state.js", "hos-managed-view.js"):
            shutil.copyfile(HERE / name, root / name)
        (root / "hos-managed-config.js").write_text(
            f"export const CLIENT = {json.dumps(str(client))};\n", encoding="utf-8",
        )
        shutil.copytree(root, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        build(args.source, args.client, args.output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
