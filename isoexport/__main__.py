"""Command line entry point:

    python -m isoexport IMAGE START_SECTOR END_SECTOR OUTPUT_ISO
"""

from __future__ import annotations

import argparse
import sys

from .core import ExportError, export_batch


def main(argv=None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # New transactional workspace CLI:
    #   python -m isoexport workspace COMMAND ...
    # A leading "workspace" (or common aliases) routes to the workspace CLI.
    if raw_argv and raw_argv[0] in {"workspace", "ws", "batch"}:
        from .workspace_cli import main as workspace_main

        return workspace_main(raw_argv[1:])

    parser = argparse.ArgumentParser(
        prog="python -m isoexport",
        description=(
            "从多批次整盘 ISO 镜像中导出一个批次，生成可独立读取的 ISO。"
        ),
    )
    parser.add_argument("image", help="整盘镜像路径")
    parser.add_argument("start_sector", type=int, help="批次起始扇区（包含）")
    parser.add_argument("end_sector", type=int, help="批次结束扇区（不包含）")
    parser.add_argument("output", help="尚不存在的输出 ISO 路径")
    args = parser.parse_args(argv)

    try:
        result = export_batch(
            args.image, args.start_sector, args.end_sector, args.output
        )
    except ExportError as exc:
        print("导出失败：%s" % exc, file=sys.stderr)
        return 1
    print(
        "已导出 %s：%d 个扇区（%d 字节），源镜像读取 %d 字节"
        % (
            result.output_path,
            result.output_sectors,
            result.output_bytes,
            result.source_bytes_read,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
