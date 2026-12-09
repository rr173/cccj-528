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
```
