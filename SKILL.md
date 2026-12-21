---
name: smc2kit
description: 读写欧姆龙 Sysmac Studio 的 .smc2 工程文件。用于解析工程结构、导出全部 POU 源码、查变量或功能块的声明与调用位置及读写方向、比对两个工程版本的差异、修改已有参数值、改控制器设置和 IO 映射变量名、新建程序/功能块/功能空壳、往已有 POU 写 ST 代码、给变量表加声明、新建 STRUCT/ENUM/UNION 数据类型。当用户提到 .smc2 文件、欧姆龙 NJ/NX 工程、Sysmac 工程、查某变量被谁写、对比工程版本、改轴参数、批量写代码或变量时使用。
agent_created: true
---

# smc2kit

直接读写 `.smc2` 压缩包内的 XML，绕开 Sysmac Studio 界面。适合批量改代码、查引用、比版本这类手工做很慢的活。

## 前置确认

1. 脚本位于本技能目录 `scripts/smc2kit.py`
2. 需要 Python 3.8+，无第三方依赖
3. 执行前先确认目标 `.smc2` 路径存在

调用方式（后续所有命令都用这个前缀）：

```bash
python "<技能目录>/scripts/smc2kit.py" <子命令> ...
```

## 能力边界

| 能改 | 不能改 |
|---|---|
| 已有 POU 的 ST 代码体 | 下载到 PLC、在线修改 |
| 已有变量表加声明 | 新建任务、改任务分配 |
| 已有参数字段的数值 | 改模块型号 / 增删模块 / 重建 PDO 映射 |
| 控制器设置（IP 四处同步、OPC UA / FINS / CIP / FTP / SNMP 等字段） | 梯形图本体（会被拒绝） |
| IO 映射变量名（全局变量表中 `AT=ECAT://` 的行） | |
| 新建 POU 空壳（Program / FB / Function） | |
| 新建 STRUCT / ENUM / UNION | |

**前提**：`patch code` / `patch vars` 的目标 POU 必须已存在；`patch newpou` 可以建 ST 类型的空壳 Program / FB / Function 并把 Program 挂到现有任务，但建不了任务本身，也建不了梯形图本体。

## 只读操作

### 解析工程

```bash
python smc2kit.py parse <工程.smc2> <输出目录>
```

输出 `index.json`（POU 清单、任务归属、全局变量、全部变量声明）和 `code\*.st`（全部源码，梯形图转等价 ST）。后续查询都依赖这一步的产物。

### 查引用

```bash
python smc2kit.py xref "<名字>" --out <解析目录> [--regex] [--limit N] [--write-only]
```

先查变量声明，若类型是 FB 会自动反查实例名再搜调用点。输出声明位置 + 源码命中（程序名 / 任务 / 行号 / 读或写 / 原文）。

每条命中会标 `[读]` 或 `[写]`：名字在赋值号 `:=` 左边算写，在右边、IF 条件、FB 实参里算读。加 `--write-only` 只显示写入语句，用来查"谁写这个变量"或判断某变量是不是死通道（零写入）。

### 比对版本

```bash
python smc2kit.py snapshot <A.smc2> [B.smc2] [--out 报告.json]
```

单参数建快照；双参数输出三类差异（只在A / 只在B / 变更）。工程 GUID 已归一化，跨版本可直接比。

## 写入操作

统一格式：`patch <子命令> <输入工程> --out <输出工程> [参数]`

每次都生成新文件，原工程不动；写完自动逐条比对，除目标条目外任何变化立即报错。

### 改参数值

```bash
python smc2kit.py patch param <工程.smc2> --out <新.smc2> \
  --file <文件名片段> --field <XML字段名> --value <新值>
```

`--file` 必须唯一匹配。改轴参数前先用 `snapshot` 确认目标文件，用 `parse` 或文本搜索确认字段名。

### 改控制器设置（setting）

```bash
# 改 IP（自动同步四处）
python smc2kit.py patch setting <工程.smc2> --out <新.smc2> --ip 192.168.0.99

# 改单个字段（--file 省略时默认 EIP 设置实体）
python smc2kit.py patch setting <工程.smc2> --out <新.smc2> \
  --field Opcua.Field.Port --value 4841

# 列出可改字段
python smc2kit.py patch setting <工程.smc2> --out <新.smc2> --list-fields eip --filter FINS

# 双控制器工程（P1/P2 同工程）必须指定改哪台，不指定会报错
python smc2kit.py patch setting <工程.smc2> --out <新.smc2> --ip 192.168.250.8 --controller P2
```

`--ip` 会同时改：
1. `NexControllerSetupEipSetting` 的 `NexCpuEipTcpIpIPAddressSettingIPAddress`（`<CurrentValue>`）
2. `EipConnectionSetting` 的 `Address` 属性
3. 同一文件 `ArchiveData` base64 流里的 ASCII IP（1 处）+ 小端 32 位 IP（2 处）
4. `CommunicationSetting` 的 `CommsRemortIPAddress`

IP 必须新旧等长（`ArchiveData` 是定长字段）。**四处必须全改**：实测只改 `<CurrentValue>` 时 Sysmac 界面也显示新 IP、编译也过 0 错误，但 EIP 连接地址、ArchiveData 快照、上位机通讯目标仍指向旧 IP，运行时连不上且无任何报错。不要为了少改几处只改界面那一处。

### 新建 POU 空壳

```bash
# 程序，挂到现有任务（任务名必须与工程里一致，先 parse 查「任务分布」）
python smc2kit.py patch newpou <工程.smc2> --out <新.smc2> \
  --name TestNewProg --kind program --task <你的任务名>

# 功能块
python smc2kit.py patch newpou <工程.smc2> --out <新.smc2> \
  --name TestNewFB --kind functionblock

# 功能（Function），带返回值类型
python smc2kit.py patch newpou <工程.smc2> --out <新.smc2> \
  --name TestNewFn --kind function --ret-type REAL
```

`--kind` 取 `program` / `functionblock` / `function`。`--task` 只对 program 有效，Function 不能挂任务。`--ret-type` 只对 function 有效，默认 BOOL。

按类型自动处理：程序 `Program_`、功能块 `FB_`、功能 `Fn_` 的源文件名前缀；Variables 实体 subtype 分别是 `StructuredText` / `StructuredTextFunctionBlock` / `StructuredTextFunction`。Function 的变量表会自动带 `RETURN` 组和返回值声明（返回值名 = 函数名）。

从工程里同类 ST POU 复制实体结构，换 GUID/trackingId/名字，代码体清空，自动删两个构建缓存。**空壳代码体为空，编译会报"必须存在至少 1 行有效代码"，属正常**，填了代码就消失。

### 写 ST 代码体

```bash
python smc2kit.py patch code <工程.smc2> --out <新.smc2> \
  --pou <POU名> --st <代码文件.st>
```

代码文件必须 UTF-8。目标 POU 本体必须是 ST 类型。

### 加变量

```bash
python smc2kit.py patch vars <工程.smc2> --out <新.smc2> \
  --pou <POU名|GLOBAL> --name <变量名> --type <类型> --scope <作用域>
```

`--scope` 取值：`VAR` / `VAR_INPUT` / `VAR_OUTPUT` / `VAR_IN_OUT` / `VAR_EXTERNAL` / `VAR_GLOBAL`。

`--pou GLOBAL` 表示全局变量表。

### 改 IO 映射变量名

Sysmac 的「I/O 映射」页里变量列，本质是全局变量表中带 `AT=ECAT://node#[节点,槽位]/…` 的变量名。改变量名时会同步替换工程内所有 XML 里对该变量的引用（POU 代码体、变量表、外部声明），端口绑定 `AT=…` 不动。同时**删除** `NexBuildResults` 和 `NexBuildVerifierGroup` 两个构建缓存——它们里面是按变量名算的哈希/符号表，改名后不能沿用；只改缓存里的名字没用（哈希对不上），Sysmac 打开仍按旧表解析报“错误的名称、数据类型或命名空间”。删掉后 Sysmac 打开工程会全量重建，保存即生成新缓存。

```bash
# 单个改
python smc2kit.py patch io <工程.smc2> --out <新.smc2> \
  --name Chop_StsHigh --new-name Chop_StsHigh_test

# 批量给匹配变量加后缀（默认匹配全部 IO 变量，正则按变量名匹配）
python smc2kit.py patch io <工程.smc2> --out <新.smc2> \
  --match '^Chop_' --suffix _test
```

`--prefix` 加前缀；`--match` 默认 `.*`。只处理带 `AT=ECAT://` 的行，普通全局变量不会动。新变量名与已有变量重名时拒绝。

### 新建数据类型

```bash
python smc2kit.py patch dtype <工程.smc2> --out <新.smc2> \
  --name <类型名> --dtype <STRUCT|ENUM|UNION> \
  --member <成员名>:<类型>[:<枚举值>] [--member ...]
```

## 已知陷阱

1. **字符串必须带长度**：写 `STRING[24]`，不能写 `STRING`，否则 Sysmac 编译报"字符串类型必须指定大小"。
2. **数据类型层级**：DUT 必须是数据类型根节点 `<DataType Name="数据类型">` 的直接子节点；工具已按正确层级插入，不要手改这段 XML。
2b. **枚举成员名全工程唯一**：ENUM 的成员名不能与任何已有类型成员或变量同名，否则编译报"该名称已用于成员 Stop 的一个枚举数据类型"。`patch dtype` 建 ENUM 前会扫全工程校验，撞名直接报错并给出冲突来源。命名建议加类型前缀（`TmIdle`/`TmRun`/`TmStop`）。STRUCT/UNION 的成员名不受此限。
3. **输出变量组头**：Sysmac 的组头只有 `VAR` / `VAR_INPUT` / `VAR_EXTERNAL` / `VAR_GLOBAL`。`VAR_OUTPUT` / `VAR_IN_OUT` 要写在 `VAR_INPUT` 组头下、行内标正确的 `G=`，工具已处理。
4. **全局变量**：组头是 `VAR_GLOBAL`，需带 `NTP=PublicationOnly`，工具已处理。
5. **原工程永不覆盖**：`--out` 必须给新文件名，且不能与源相同（工具会拦截，同路径会把源工程截断成 0 字节）。改坏了不能回滚，动手前先 `snapshot`。
5b. **挂任务的两个格式要求**：任务 XML 的 `AssociatedProgramData.IniFileTrackingId` 必须是 **32 位小写无横线**（等于 Program 实体 trackingId 去横线）；带横线时 Sysmac 编译能过但任务树里不显示该程序，极难发现。oem 里任务的 `NexAssociatedProgram` 缩进沿用同级已有条目。工具已处理。
7. **`parse` 会清空输出目录里的旧 `.st`**：解析到同一目录时不会残留上一次的 POU，`xref` 不会搜到已删除的代码。
8. **加密 POU 无法解析**：个别 POU 的代码体是 Sysmac 加密的 `<EncryptedFile>`，`parse` 会原样输出 XML，`xref` 搜不到其内容，属正常限制。
9. **梯形图只做只读展示**：`parse` 导出的梯形图行统一带 `//[LD] ` 前缀（内容是 `LD:变量 ; ST:变量` 这种指令清单），`xref` 会跳过这些行，不影响 ST 变量的读写判断。梯形图本体不能用 `patch code` 改。
6. **CRC 与 zip 完整性**：写回后跑一次 `snapshot` 和 `parse` 回读，确认只动了预期条目、源码能正常读出。

## 完成后的验证

任何写入操作后按顺序做：

1. `snapshot <原工程> <新工程>` — 确认变更条目数与预期一致
2. `parse <新工程> <目录>` — 确认代码和变量能正常读出
3. 提示用户用 Sysmac Studio 打开新工程编译，确认无报错

不要在未做这三步的情况下告诉用户"已完成"。

## 详细说明

命令参数、错误码、常见问题处理见 `references/使用说明.md`。
