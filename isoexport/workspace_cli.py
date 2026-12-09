"""Command line interface for batch ISO workspaces.

This is a thin convenience wrapper around :class:`isoexport.Workspace`.  The
long-lived snapshot workflow is primarily a library API because a snapshot
must remain in the same process while later commits and merges happen.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from .errors import WorkspaceError
from .workspace import Workspace, allocated_bytes


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m isoexport workspace",
        description="对本地 ISO 镜像执行批量提交、快照读取和归并。",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("image", help="原 ISO 9660/Joliet 镜像路径")
    common.add_argument("--state-dir", help="工作区状态目录（默认为 <镜像>.workspace）")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[common], help="显示工作区版本和占用")

    p_commit = sub.add_parser(
        "commit", parents=[common], help="提交一个完整批次"
    )
    p_commit.add_argument(
        "pairs",
        nargs="+",
        metavar=("PATH", "CONTENT_FILE"),
        help="盘内路径与新内容文件，按 PATH CONTENT_FILE 成对出现",
    )

    p_snapshot = sub.add_parser(
        "snapshot", parents=[common], help="从最近已提交快照读取一个文件"
    )
    p_snapshot.add_argument("path", help="盘内路径（ISO 或 Joliet）")
    p_snapshot.add_argument("--output", help="输出文件；默认写入标准输出")
    p_snapshot.add_argument("--view", choices=("iso", "joliet"), default=None)

    sub.add_parser("merge", parents=[common], help="把已确认批次归并到原路径镜像")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "status":
            ws = Workspace(args.image, state_dir=args.state_dir)
            try:
                info = {
                    "image": ws.image_path,
                    "state_dir": ws.state_dir,
                    "committed_seq": ws.current_seq,
                    "merged_seq": int(ws._state.get("merged_seq", 0)),
                    "epoch": int(ws._state.get("current_epoch", 0)),
                    "image_allocated_bytes": allocated_bytes(ws.image_path),
                    "state_allocated_bytes": allocated_bytes(ws.state_dir),
                }
            finally:
                ws.close()
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0

        if args.command == "commit":
            if len(args.pairs) % 2 != 0:
                parser.error("PATH/CONTENT_FILE 必须成对给出")
            changes = {}
            for index in range(0, len(args.pairs), 2):
                path = args.pairs[index]
                content_path = args.pairs[index + 1]
                with open(content_path, "rb") as fp:
                    changes[path] = fp.read()
            ws = Workspace(args.image, state_dir=args.state_dir)
            try:
                result = ws.commit(changes)
            finally:
                ws.close()
            print(
                "已提交批次 %s：%d 个路径，%d 个扇区，载荷 %d 字节"
                % (
                    result.batch_id,
                    len(result.paths),
                    result.sector_count,
                    result.payload_bytes,
                )
            )
            return 0

        if args.command == "snapshot":
            ws = Workspace(args.image, state_dir=args.state_dir)
            try:
                snapshot = ws.snapshot()
                try:
                    data = snapshot.read(args.path, view=args.view)
                finally:
                    snapshot.close()
            finally:
                ws.close()
            if args.output:
                with open(args.output, "wb") as fp:
                    fp.write(data)
                print("已读取 %d 字节到 %s" % (len(data), args.output))
            else:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            return 0

        if args.command == "merge":
            ws = Workspace(args.image, state_dir=args.state_dir)
            try:
                result = ws.merge()
            finally:
                ws.close()
            print(
                "归并完成：seq=%d epoch=%d 写入扇区=%d 锚点字节=%d "
                "清理批次=%d 清理锚点文件=%d"
                % (
                    result.merged_seq,
                    result.epoch,
                    result.sectors_written,
                    result.anchor_bytes,
                    result.garbage_batches_removed,
                    result.garbage_anchors_removed,
                )
            )
            return 0

    except WorkspaceError as exc:
        print("工作区操作失败：%s" % exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print("工作区读写失败：%s" % exc, file=sys.stderr)
        return 1

    parser.error("未知命令")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())


if __name__ == "__main__":
    raise SystemExit(main())
