# isoexport

把多批次追加刻录的整盘 ISO 镜像中的**某一个批次**导出为一张可独立读取的
ISO 9660 / Joliet 光盘镜像。

## 背景

档案室的光盘是逐批追加刻录的，手头保存的是整盘镜像。后一批次会刻入新版
《说明》并复用前一批次的部分文件；目录记录里保存的始终是**整盘扇区号**。
因此：

- 直接用 PyCdlib 打开整盘镜像，只能看到第一批的目录；
- 单独切出第二批的字节，凡是仍引用前面扇区的目录/文件都无法读取。

`isoexport` 解析选定批次自己的卷描述符、路径表与两套目录，把该批次仍在
引用的（含更早批次的）数据扇区一并搬迁、去重后重新布局，生成一张从第 0
扇区起即可被普通 ISO 读取器打开的自包含镜像。**源镜像只读，不会被修改。**

## 范围

- 每扇区 2048 字节的数据光盘；
- 含 ISO 9660 主卷描述符（PVD）与 Joliet 补充卷描述符（SVD）；
- 支持普通文件、空文件、空目录，文件可由多个数据区间（multi-extent）组成；
- 两套目录分别以选定批次所见的树为准，各自保留名字、路径与文件字节，
  视图间名字与层级可以不同，也可引用同一份数据；
- 引导目录、Rock Ridge、UDF、混合数据/音轨盘不在范围内。

## 安装与依赖

仅使用 Python 3 标准库，无第三方运行时依赖。直接把 `isoexport/` 放到
`PYTHONPATH` 上即可。

## 用法

### 作为库

```python
from isoexport import export_batch, ExportError

try:
    result = export_batch(
        image_path="/path/to/whole.iso",
        start_sector=196608,   # 含
        end_sector=393216,     # 不含
        output_path="/path/to/batch2.iso",
    )
except ExportError as exc:
    print("导出失败：", exc)
else:
    print(result.output_bytes, "字节；源读取", result.source_bytes_read, "字节")
```

`export_batch` 参数：

| 参数 | 含义 |
| --- | --- |
| `image_path` | 内容固定、可按位置读取、长度已知的整盘镜像路径 |
| `start_sector` | 目标批次在整盘上的起始扇区（包含） |
| `end_sector` | 目标批次在整盘上的结束扇区（不包含） |
| `output_path` | 尚不存在的输出路径；以独占方式创建 |

返回 `ExportResult(output_path, output_sectors, output_bytes,
source_bytes_read)`，其中 `source_bytes_read` 是从源镜像实际读取的累计字节
数（含元数据与重复读取），可用于按读取量计费的存储成本核算。

### 命令行

```
python -m isoexport WHOLE.ISO START_SECTOR END_SECTOR OUTPUT.ISO
```

## 批量提交、只读快照与归并

除一次性导出某个追加批次外，`isoexport` 还提供一个本地 ISO 工作区，用来把
“清单 + 校验文件”这类必须同时生效的原地修改做成事务批次。它不复制 1 GiB
未改动数据：提交只保存发生变化的 2 KiB 扇区映像和目录长度补丁；归并时才把
这些扇区就地写回原路径镜像，并用锚点支持崩溃回滚和旧快照继续读取。

```python
from isoexport import Workspace, BatchValidationError

ws = Workspace("/path/to/archive.iso")  # 状态目录默认是 archive.iso.workspace/
snapshot_before = ws.snapshot()        # 打开时的最近已提交版本，seq=0

try:
    result = ws.commit({
        "/MANIFEST.TXT;1": new_manifest_bytes,
        "/CHECKSUMS.TXT;1": new_checksum_bytes,
    })
except BatchValidationError:
    # 坏路径、新长度扇区数变化、同批不同路径指向同一区段等：整批拒绝。
    raise

snapshot_after_32 = ws.snapshot()     # 固定在第 32 个已确认批次
print(snapshot_before.read("/清单.txt"))
print(snapshot_after_32.read("/清单.txt"))

ws.merge()                              # 把已确认版本发布到原路径
# 此后普通 PyCdlib/iso9660 读取器可直接打开 /path/to/archive.iso。
snapshot_before.close()
snapshot_after_32.close()
ws.close()
```

### 提交规则

- 输入是单会话、逻辑扇区 2048 字节的 ISO 9660 镜像，可带 Joliet。
- 目标必须是现存、非空、未压缩、单区段普通文件；新长度的
  `ceil(new_length / 2048)` 必须等于原区段占用扇区数（允许在最后一个扇区内
  缩短）。
- 路径可使用 ISO 9660 路径（如 `/MANIFEST.TXT;1`，大小写和省略 `;1` 有
  兼容匹配）或 Joliet 路径（如 `/清单.txt`）。
- 一个路径解析到某个文件区段后，两套目录中所有完整共用该区段的目录记录都会
  更新同一个新长度和内容。
- 同一批中两个不同路径解析到同一文件区段时拒绝整批；所有校验都在写入批次
  事务文件之前完成。
- `commit()` 成功返回即表示批次已持久化确认。失败批次不会产生序号空洞影响；
  恢复时没有 `COMMITTED` 标记的临时批次会被整批丢弃。

也可以传入 `[(path, content), ...]`、`CommitRequest(path, content, view=...)`
或包含 `path/content` 的字典序列。常用别名：

```python
ws.commit_batch(changes)
ws.submit_batch(changes)
ws.create_snapshot()
ws.take_snapshot()
ws.compact()          # 等同于 merge()
ws.consolidate()
```

### 快照读取

`Snapshot` 是不可变版本视图：

```python
snap = ws.snapshot()
data = snap.read("/清单.txt")          # 或 snap.read_file(...) / snap.get(...)
stream = snap.open_file("/清单.txt")   # seek/read 的二进制流
iso_view = snap.as_iso_file()          # 完整 ISO 的类文件随机读视图

with snap.pycdlib() as iso:            # 直接用本地 PyCdlib 打开虚拟快照
    buf = io.BytesIO()
    iso.get_file_from_iso_fp(buf, joliet_path="/清单.txt")
```

同一个快照的重复读取始终来自同一提交序号。两个不同版本的快照可以在同一进程
中长期持有；后续提交和归并不会改变它们。归并就地覆盖原镜像前，会把将要改写
的旧扇区写入 epoch 锚点；旧快照通过“批次覆盖层 + epoch 锚点 + 未改动原扇区”
重建自己的版本，因此归并后仍可读取。

### 归并与崩溃恢复

`merge()` 将截至当前已确认的全部批次扇区映像应用到原路径：

1. 对实际变化的扇区保存归并锚点（旧扇区字节和清单）；
2. 写归并日志，然后逐扇区 `pwrite`、`fsync` 并回读校验；
3. 原子更新 `state.json` 的 epoch/merged_seq；
4. 清理归并事务目录。

若进程在提交或归并中途退出，重新 `Workspace(image_path)` 会自动恢复：

- 已有 `COMMITTED` 标记且校验和完整的批次保留，序号不会复用；
- 未确认的临时批次整批删除；
- 未发布的归并使用锚点把原镜像回滚到归并前，已确认提交仍在批次日志中；
- 恢复后可继续 `commit()` 和 `merge()`，读到的始终是完整版本。

工作区设计为单进程管理；状态目录使用文件锁和进程内锁串行化操作。没有活动
快照时，再次调用无新提交的 `merge()` 会删除已并入镜像的批次日志和旧锚点，
把额外磁盘占用回收为状态文件本身。

### 命令行

```bash
python -m isoexport workspace status  /path/to/archive.iso
python -m isoexport workspace commit  /path/to/archive.iso '/MANIFEST.TXT;1' manifest.new '/清单.txt' checks.new
python -m isoexport workspace snapshot /path/to/archive.iso /清单.txt --output manifest.new
python -m isoexport workspace merge   /path/to/archive.iso
```

旧的单批次导出 CLI 保持不变：

```bash
python -m isoexport WHOLE.ISO START_SECTOR END_SECTOR OUTPUT.ISO
```

## 校验与报错

下列情况会抛出 `ExportError`，错误信息指出受影响的区域或路径，并且**不会
留下输出文件**；同一进程随后仍可导出合法盘：

- 选定批次的卷描述符格式标识无效；
- 目录记录截断（长度为 0、过短、越界或跨越扇区边界）；
- 下级目录引用成环，或同一目录扇区被多个父目录引用；
- 多区间文件的记录链未正常结束（中途丢失多区间标志，或最后一条仍带标志）；
- 目录/文件引用落在镜像中不存在、或超过目标批末尾的扇区；
- 文件数据与选定批次使用的卷描述符、路径表或目录区域重叠；
- 输出路径已存在、批次范围非法、镜像无法打开等输入错误。

## 读取量控制

所有源读取都经过一个按扇区缓存的只读层：

- 卷描述符、路径表、两套目录等元数据扇区只在首次访问时计费，后续复用缓存；
- 文件数据按“整盘字节位置”`(起始扇区, 扇区数)` 去重，同一份数据即使被两套
  目录或多个文件引用，也只读取、只写出一次；
- 数据搬迁使用一次性的流式读取，不把整盘载入内存。

对一份不小于 384 MiB 的整盘镜像，当目标批次元数据合计不超过 1 MiB、两套
目录引用的文件数据合计 48 MiB（其中至少 24 MiB 来自更早批次且在两套目录中
均被引用）时，源镜像实际读取量约为 48 MiB 元数据+数据，远低于 52 MiB 上限
（测试实测约 48.03 MiB）。

## 测试

测试位于 `isoexport_tests/`，用独立的手写镜像构造器 `imagemaker.py` 以及
PyCdlib 自身的写盘能力生成样例镜像，再用 PyCdlib 作为独立读取器验收：

```
python -I isoexport_tests/test_functional.py
python -I isoexport_tests/test_errors.py
python -I isoexport_tests/test_overlap_and_cli.py
python -I isoexport_tests/test_interop.py
python -I isoexport_tests/test_fuzz.py
python -I isoexport_tests/test_budget.py
python -I isoexport_tests/test_batch_workspace.py
```

`test_batch_workspace.py` 覆盖整批拒绝、双视图别名一致、快照版本隔离、
归并后 PyCdlib 独立读取、崩溃/失败归并恢复和小批量磁盘占用。1 GiB 实际
数据、64 批 × 两份 16 KiB、第 40/64 批归并及双快照保留的定量场景已用独立
脚本实测：状态目录峰值约 3.1 MiB（上限 32 MiB），释放快照后的最终归并净增
占用为 0。
