# -*- coding: utf-8 -*-
"""smc2 工程工具集
parse / xref / snapshot 只读；patch 定点写入（code / vars / dtype / param / io / setting）
用法见同目录 使用说明.md
"""
import sys, os, re, json, zipfile, hashlib, argparse, base64
import xml.etree.ElementTree as ET

POU_TYPES = {'Program', 'FunctionBlock', 'Function'}
# 梯形图导出的行统一加这个前缀，仅供阅读；xref 会跳过，不影响 ST 变量的读写判断
LD_TAG = '//[LD] '
SKIP_TYPES = {'SolutionCustomColors', 'EntityDefinedColor', 'EntityDefinedCheckBox',
              'ProjectShortcut', 'AccessInfos', 'DebugProgramSetting'}


def decode_st(text):
    return (text.replace('&#xD;', '\r').replace('&#xA;', '\n')
                .replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&'))


def extract_source(name):
    """从 zip 条目内容提取可读源码，返回 (text, kind)"""
    s = name  # 由调用方传入 str
    if '<StructuredTextModel' in s:
        m = re.search(r'<Text>(.*?)</Text>', s, re.S)
        if m:
            return decode_st(m.group(1)).replace('\r\n', '\n'), 'st'
    body = s.lstrip('\ufeff')
    if body.startswith('{'):
        # 一个 PouBody 里可能有多段梯形图，每段是一行独立 JSON，逐行解析。
        # 梯形图只作只读展示：每行加 LD_TAG 前缀，xref 会跳过，避免干扰 ST 的读写判断。
        lines = []
        parsed = 0
        for ln in body.split('\n'):
            ln = ln.strip()
            if not ln.startswith('{'):
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            parsed += 1
            for cl in obj.get('CLs', []):
                t = cl.get('TXT', '')
                if t:
                    for one in t.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
                        if one.strip():
                            lines.append(LD_TAG + one)
        if parsed:
            # 所有段都没 TXT（纯梯形图逻辑），用指令清单代替，至少能看出用了哪些变量和指令
            if not lines:
                for ln in body.split('\n'):
                    ln = ln.strip()
                    if not ln.startswith('{'):
                        continue
                    try:
                        obj = json.loads(ln)
                    except Exception:
                        continue
                    parts = []
                    for cl in obj.get('CLs', []):
                        ty = cl.get('__type', '')
                        var = cl.get('Var') or cl.get('Name') or ''
                        if ty and var:
                            parts.append(f'{ty}:{var}')
                        elif ty:
                            parts.append(ty)
                    if parts:
                        lines.append(LD_TAG + ' ; '.join(parts))
            if lines:
                return '\n'.join(lines), 'json-st'
    return s, 'raw-xml'


def load_project(smc2):
    z = zipfile.ZipFile(smc2)
    oems = [n for n in z.namelist() if n.endswith('.oem')]
    if not oems:
        raise RuntimeError('未找到 .oem 实体清单')
    oem = oems[0]
    base = oem.split('/')[0]
    root = ET.fromstring(z.read(oem))
    return z, base, root


def walk_pous(root):
    """返回 [{type,name,id,subtype,body_ids,var_ids,task}]"""
    task_of = {}
    for task in root.iter('Entity'):
        if task.get('type') != 'NexTask':
            continue
        tname = (task.get('name') or '').strip()
        kids = task.find('ChildEntities')
        if kids is None:
            continue
        for ch in kids:
            if ch.tag == 'Entity' and ch.get('type') == 'NexAssociatedProgram':
                task_of[(ch.get('name') or '').strip()] = tname

    out = []
    def walk(el):
        for ch in el:
            if ch.tag != 'Entity':
                continue
            ty = ch.get('type', '')
            name = (ch.get('name') or '').strip()
            if ty in POU_TYPES and name:
                item = {'type': ty, 'name': name, 'id': ch.get('id', ''),
                        'subtype': ch.get('subtype', ''),
                        'body_ids': [], 'var_ids': [],
                        'task': task_of.get(name, '')}
                kids = ch.find('ChildEntities')
                if kids is not None:
                    for cc in kids.iter('Entity'):
                        if cc.get('type') == 'PouBody':
                            item['body_ids'].append(cc.get('id', ''))
                        elif cc.get('type') == 'Variables':
                            item['var_ids'].append(cc.get('id', ''))
                out.append(item)
            kids = ch.find('ChildEntities')
            if kids is not None:
                walk(kids)
    walk(root)
    return out


def parse_smc2(smc2, outdir):
    z, base, root = load_project(smc2)
    os.makedirs(outdir, exist_ok=True)
    codedir = os.path.join(outdir, 'code')
    os.makedirs(codedir, exist_ok=True)
    # 清掉上一次的 .st，否则解析到同一目录会残留旧 POU 代码，xref 会搜到已删除的内容
    for old in os.listdir(codedir):
        if old.endswith('.st'):
            os.remove(os.path.join(codedir, old))

    pous = walk_pous(root)
    index = {'source': os.path.abspath(smc2),
             'project_md5': hashlib.md5(open(smc2, 'rb').read()).hexdigest(),
             'entries': len(z.namelist()), 'pous': [], 'globals': [], 'decls': []}

    def parse_slwd(raw, owner):
        out = []
        for line in raw.split('\n'):
            m = re.search(r'\bN=([^\t\r\n]+)', line)
            d = re.search(r'\bD=([^\t\r\n]+)', line)
            if m:
                out.append({'owner': owner, 'name': m.group(1).strip(),
                            'type': d.group(1).strip() if d else ''})
        return out

    for p in pous:
        chunks, kinds = [], []
        for bid in p['body_ids']:
            entry = f'{base}/{bid}.xml'
            if entry not in z.namelist():
                continue
            txt, kind = extract_source(z.read(entry).decode('utf-8', 'replace'))
            if txt.strip():
                chunks.append(txt)
                kinds.append(kind)
        src = '\n\n// ===== 分段 =====\n\n'.join(chunks)
        safe = re.sub(r'[\\/:*?"<>|]', '_', p['name'])
        fn = f"{p['type']}_{safe}.st"
        with open(os.path.join(codedir, fn), 'w', encoding='utf-8', newline='\n') as f:
            f.write(src)
        index['pous'].append({'type': p['type'], 'name': p['name'], 'subtype': p['subtype'],
                              'task': p['task'], 'file': 'code/' + fn,
                              'kinds': kinds, 'lines': len(src.split('\n')) if src else 0})

        for vid in p['var_ids']:
            entry = f'{base}/{vid}.xml'
            if entry in z.namelist():
                index['decls'].extend(
                    parse_slwd(z.read(entry).decode('utf-8', 'replace'), p['name']))

    # 全局变量表 SLWD
    for el in root.iter('Entity'):
        if el.get('type') == 'Variables' and el.get('subtype') == 'Global':
            entry = f"{base}/{el.get('id', '')}.xml"
            if entry in z.namelist():
                raw = z.read(entry).decode('utf-8', 'replace')
                index['globals'] = [{'name': x['name'], 'type': x['type']}
                                    for x in parse_slwd(raw, 'GLOBAL')]
                break

    with open(os.path.join(outdir, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
    return index


def cmd_parse(args):
    idx = parse_smc2(args.smc2, args.out)
    print(f"解析完成：POU {len(idx['pous'])}，全局变量 {len(idx['globals'])}，zip 条目 {idx['entries']}")
    print(f"输出：{os.path.abspath(args.out)}")
    from collections import Counter
    print('类型分布：', dict(Counter(p['type'] for p in idx['pous'])))
    print('任务分布：', dict(Counter(p['task'] or '(未分配)' for p in idx['pous'])))


def cmd_xref(args):
    outdir = args.out
    idxpath = os.path.join(outdir, 'index.json')
    if not os.path.exists(idxpath):
        raise SystemExit('先运行 parse')
    idx = json.load(open(idxpath, encoding='utf-8'))
    pat = re.compile(args.pattern if args.regex else re.escape(args.pattern), re.I)
    decls = idx.get('decls', [])
    decl_hits = [d for d in decls if pat.search(d['name']) or pat.search(d['type'])]
    instances = sorted({d['name'] for d in decl_hits if d['name']})

    pats = [pat]
    if instances:
        pats.append(re.compile('|'.join(re.escape(i) for i in instances), re.I))
    hitpat = re.compile('|'.join(p.pattern for p in pats), re.I)

    hits = []
    for p in idx['pous']:
        fp = os.path.join(outdir, p['file'])
        if not os.path.exists(fp):
            continue
        for n, line in enumerate(open(fp, encoding='utf-8'), 1):
            # 梯形图导出的行是只读展示，跳过，避免误判读写方向
            if line.lstrip().startswith(LD_TAG.strip()):
                continue
            for mm in hitpat.finditer(line):
                name = mm.group()
                # 读写判据：名字后面紧跟 := 且在赋值目标侧 → 写；
                # 在 := 右边 → 读；IF 条件、参数实参都算读。
                after = line[mm.end():]
                m_w = re.match(r'\s*(?::=|\bOUT\b)', after)
                before = line[:mm.start()]
                is_write = False
                if m_w:
                    is_write = True
                else:
                    # := 左侧整段是赋值目标：名字在 := 之前且中间只有空格/下标/点
                    left = re.split(r':=', before, maxsplit=1)
                    if len(left) == 1 and re.match(r'^[\w\s.\[\]]+$', before):
                        # 还没遇到 :=，往后看是否紧跟 :=（上面 m_w 已覆盖），
                        # 这里处理 "a.b[1] := " 中名字在左侧但后面还有字符的情况
                        tail = after
                        if re.match(r'^[\w.\[\]]*\s*:=', tail):
                            is_write = True
                hits.append((p['type'], p['name'], p['task'], n, line.rstrip('\n'), name, is_write))
                break  # 每行只记一次

    if getattr(args, 'write_only', False):
        hits = [h for h in hits if h[6]]

    g = [x for x in idx['globals'] if pat.search(x['name']) or pat.search(x['type'])]
    wcnt = sum(1 for h in hits if h[6])
    print(f'声明 {len(decl_hits)} 处（实例 {len(instances)} 个），源码命中 {len(hits)} 处（写 {wcnt} / 读 {len(hits)-wcnt}），全局 {len(g)} 个')
    if decl_hits:
        print('\n[变量声明]')
        for x in decl_hits[:40]:
            print(f"  {x['owner']}: {x['name']} : {x['type']}")
    if g:
        print('\n[全局变量]')
        for x in g[:40]:
            print(f"  {x['name']} : {x['type']}")
    for typ, name, task, n, line, mname, is_write in hits[:args.limit]:
        tag = '写' if is_write else '读'
        print(f'\n[{typ}] {name}  task={task or "-"}  行{n}  [{tag}] {mname}')
        print('  ' + line[:300])
    if len(hits) > args.limit:
        print(f'\n... 共 {len(hits)} 处，加 --limit 调大')


def md5_snapshot(smc2):
    """键统一去掉工程 GUID 前缀，跨版本可直接比对"""
    z = zipfile.ZipFile(smc2)
    names = [n for n in z.namelist() if not n.endswith('/')]
    oems = [n for n in names if n.endswith('.oem')]
    pguid = oems[0].split('/')[0] if oems and '/' in oems[0] else ''
    def norm(n):
        parts = n.split('/')
        if pguid and len(parts) > 1 and parts[0] == pguid:
            n = '/'.join(parts[1:])
        if pguid:
            n = n.replace(pguid, '{PROJECT}')
        return n
    return {norm(n): hashlib.md5(z.read(n)).hexdigest() for n in names}


def cmd_snapshot(args):
    a = md5_snapshot(args.a)
    if not args.b:
        out = args.out or (os.path.splitext(args.a)[0] + '.snapshot.json')
        json.dump({'source': os.path.abspath(args.a), 'entries': a},
                  open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
        print(f'快照 {len(a)} 条 → {out}')
        return
    b = md5_snapshot(args.b)
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    print(f'A={len(a)} 条，B={len(b)} 条')
    print(f'只在 A：{len(only_a)}；只在 B：{len(only_b)}；内容变更：{len(changed)}')
    for tag, rows in (('只在A', only_a), ('只在B', only_b), ('变更', changed)):
        for k in rows[:args.limit]:
            print(f'  [{tag}] {k}')
    if args.out:
        json.dump({'a': os.path.abspath(args.a), 'b': os.path.abspath(args.b),
                   'only_a': only_a, 'only_b': only_b, 'changed': changed},
                  open(args.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
        print(f'报告 → {args.out}')


def esc_xml(s):
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def st_to_body(st):
    """用户 ST 文本 → StructuredTextModel <Text> 内容"""
    lines = st.replace('\r\n', '\n').split('\n')
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<StructuredTextModel xmlns="http://schemas.datacontract.org/2004/07/'
            'Omron.Cxap.Modules.StructuredText.Core" '
            'xmlns:i="http://www.w3.org/2001/XMLSchema-instance">'
            '<Text>' + '&#xD;\n'.join(esc_xml(l) for l in lines) + '&#xD;</Text>'
            '</StructuredTextModel>').encode('utf-8')


def find_pou(z, base, root, name):
    for p in walk_pous(root):
        if p['name'] == name:
            return p
    return None


def rewrite_zip(src, dst, changes):
    """changes: {entry_name: bytes}，value=None 表示删除该条目，其余原样复制。
    changes 里原工程没有的条目会作为新文件写入。"""
    zin = zipfile.ZipFile(src)
    with zipfile.ZipFile(dst, 'w') as zout:
        for info in zin.infolist():
            if info.filename in changes and changes[info.filename] is None:
                continue
            zout.writestr(info, changes.get(info.filename, zin.read(info.filename)))
        # 新增条目（原工程不存在）
        for name, data in changes.items():
            if name not in zin.namelist() and data is not None:
                zout.writestr(name, data)


def verify_only_changed(src, dst, allowed):
    a, b = md5_snapshot(src), md5_snapshot(dst)
    diff = {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
    extra = diff - set(allowed)
    if extra:
        raise RuntimeError('意外变更条目（已回滚）：' + ', '.join(sorted(extra)[:10]))
    if not diff:
        raise RuntimeError('没有实际改动')
    return diff


def dtype_xml(name, dtype, members):
    """生成一个 DataType 节点。members: [(成员名, 类型, 枚举值或'')]"""
    base = {'STRUCT': '', 'ENUM': 'DINT', 'UNION': ''}.get(dtype)
    if base is None:
        raise SystemExit(f'未知数据类型种类：{dtype}')
    inner = []
    for mname, mtype, eval_ in members:
        inner.append(
            f'      <DataType Name="{mname}" BaseType="{mtype}" ArrayType="" Length="" '
            f'InitialValue="" EnumValue="{eval_}" Comment="" OffsetChannel="" OffsetBit="" '
            f'IsControllerDefinedType="false" Order="0" OffsetType="" />')
    return (f'    <DataType Name="{name}" BaseType="{dtype}" ArrayType="" Length="" '
            f'InitialValue="" EnumValue="" Comment="" OffsetChannel="" OffsetBit="" '
            f'IsControllerDefinedType="false" Order="0" OffsetType="NJ">\n'
            + '\n'.join(inner) + '\n    </DataType>')


def cmd_patch(args):
    src = args.smc2
    # 硬保护：输出路径不能与源相同，否则 ZipFile(dst,'w') 会先截断源文件
    try:
        same = os.path.exists(args.out) and os.path.samefile(src, args.out)
    except OSError:
        same = False
    if os.path.abspath(src) == os.path.abspath(args.out) or same:
        raise SystemExit(f'--out 不能与源工程相同：{args.out}\n请换一个输出文件名，原工程必须保持不变')
    z, base, root = load_project(src)
    names = z.namelist()
    change_entry = None

    if args.what == 'dtype':
        ent = None
        for el in root.iter('Entity'):
            if el.get('type') == 'DataType':
                ent = el; break
        if ent is None:
            raise SystemExit('未找到数据类型表')
        entry = f"{base}/{ent.get('id')}.xml"
        raw = z.read(entry).decode('utf-8', 'replace')
        if f'Name="{args.name}"' in raw:
            raise SystemExit(f'数据类型 {args.name} 已存在')
        members = []
        for spec in args.member:
            parts = spec.split(':')
            _mt = (parts[1] if len(parts) > 1 else '').strip()
            _mu = _mt.upper().replace(' ', '')
            if _mu == 'STRING' or _mu.endswith(' OF STRING'):
                raise SystemExit(
                    f'成员 {parts[0]} 的类型写成 {_mt}，STRING 必须带长度（如 STRING[24]），'
                    f'否则 Sysmac 编译报“字符串类型必须指定大小”')
            members.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ''))

        # 枚举成员在 Sysmac 里是全工程唯一的：与已有类型成员或变量同名会编译报错
        # （报“该名称已用于成员 Stop 的一个枚举数据类型”这类）。建 ENUM 前先查。
        if args.dtype == 'ENUM':
            used = {}
            for el in z.namelist():
                if not el.endswith('.xml'):
                    continue
                try:
                    txt = z.read(el).decode('utf-8')
                except UnicodeDecodeError:
                    continue
                for mm in re.finditer(r'<DataType Name="([^"]+)" BaseType="[^"]*"', txt):
                    used.setdefault(mm.group(1), el.split('/')[-1])
                for mm in re.finditer(r'\bN=([^\t\r\n]+)', txt):
                    used.setdefault(mm.group(1).strip(), el.split('/')[-1])
            clash = [(m, used[m]) for m, _, _ in members if m in used]
            if clash:
                detail = '\n'.join(f'  {m} 已被 {f} 使用' for m, f in clash)
                raise SystemExit(
                    f'枚举成员名与工程已有符号冲突（枚举成员全工程唯一）：\n{detail}\n'
                    f'请改成不冲突的名字，例如加类型前缀：{clash[0][0]}_x')

        node = dtype_xml(args.name, args.dtype, members)
        # 必须插在根 <DataType Name="数据类型"> 的 </DataType> 前，
        # 不能插在最外层 </data> 前（那样 Sysmac 不识别）
        tag = re.search(r'^  <DataType Name="[^"]*"', raw, re.M)
        if not tag:
            raise SystemExit('未找到数据类型根节点')
        close = raw.find('\n  </DataType>', tag.end())
        if close < 0:
            raise SystemExit('未找到数据类型根节点结束标签')
        new = raw[:close + 1] + node + '\n' + raw[close + 1:]
        z.close()
        rewrite_zip(src, args.out, {entry: new.encode('utf-8')})
        verify_only_changed(src, args.out, [entry.split('/')[-1]])
        print(f'已建 {args.dtype} 数据类型 {args.name}（{len(members)} 成员）')
        print(f'输出：{args.out}（原文件未动）')
        return

    if args.what == 'code':
        p = find_pou(z, base, root, args.pou)
        if not p:
            raise SystemExit(f'未找到 POU：{args.pou}')
        if not p['body_ids']:
            raise SystemExit(f'POU {args.pou} 没有 PouBody')
        entry = f"{base}/{p['body_ids'][0]}.xml"
        raw = z.read(entry).decode('utf-8', 'replace')
        if '<StructuredTextModel' not in raw:
            raise SystemExit(f'{args.pou} 的本体是梯形图，不能直接用 --st 覆盖')
        new = st_to_body(open(args.st, encoding='utf-8').read())
        change_entry = entry
        z.close()
        rewrite_zip(src, args.out, {entry: new})
        verify_only_changed(src, args.out, [entry.split('/')[-1]])
        print(f"已写 {args.pou} 代码体：{entry.split('/')[-1]}")
        print(f'输出：{args.out}（原文件未动）')
        return

    if args.what == 'vars':
        if args.pou == 'GLOBAL':
            # 多控制器工程（P1/P2）里每台 PLC 各有一张全局变量表，按 Device 子树区分
            cands = []
            seen_g = set()
            for dev in root.iter('Entity'):
                if dev.get('type') != 'Device':
                    continue
                for el in dev.iter('Entity'):
                    if el.get('type') == 'Variables' and el.get('subtype') == 'Global' \
                            and el.get('id') not in seen_g:
                        seen_g.add(el.get('id'))
                        cands.append((dev.get('name'), el.get('id')))
            ent = None
            want = getattr(args, 'controller', None)
            if want:
                hit = [c for c in cands if c[0] == want]
                if not hit:
                    names_ = ', '.join(str(c[0]) for c in cands) or '（未找到任何全局变量表）'
                    raise SystemExit(f'没有名为 {want} 的控制器，可选：{names_}')
                vid = hit[0][1]
            elif len(cands) > 1:
                names_ = ', '.join(str(c[0]) for c in cands)
                raise SystemExit(
                    f'这个工程有 {len(cands)} 台控制器，各有独立全局变量表（{names_}），'
                    f'必须用 --controller 指定加到哪一张，否则可能加错 PLC')
            elif len(cands) == 1:
                vid = cands[0][1]
            else:
                for el in root.iter('Entity'):
                    if el.get('type') == 'Variables' and el.get('subtype') == 'Global':
                        ent = el; break
                if ent is None:
                    raise SystemExit('未找到全局变量表')
                vid = ent.get('id')
            owner = 'GLOBAL' if not want else f'GLOBAL({want})'
        else:
            p = find_pou(z, base, root, args.pou)
            if not p or not p['var_ids']:
                raise SystemExit(f'未找到 {args.pou} 的变量表')
            vid = p['var_ids'][0]
            owner = args.pou
        entry = f'{base}/{vid}.xml'
        raw = z.read(entry).decode('utf-8', 'replace')
        lines = raw.replace('\r\n', '\n').replace('\r', '\n').split('\n')
        if any(re.search(r'\bN=' + re.escape(args.name) + r'\b', l) for l in lines):
            raise SystemExit(f'{owner} 已存在变量 {args.name}')
        scope = getattr(args, 'scope', None) or args.group
        header = {'VAR': 'VAR', 'VAR_INPUT': 'VAR_INPUT',
                  'VAR_OUTPUT': 'VAR_INPUT', 'VAR_IN_OUT': 'VAR_INPUT',
                  'VAR_EXTERNAL': 'VAR_EXTERNAL', 'VAR_GLOBAL': 'VAR_GLOBAL'}.get(scope)
        if not header:
            raise SystemExit(f'未知 scope：{scope}')
        start = None
        for i, l in enumerate(lines):
            m = re.match(r'^\+GN=([^\t]+)', l.strip())
            if m and m.group(1).strip() == header:
                start = i; break
        if start is None:
            raise SystemExit(f'{owner} 没有变量组头 {header}')
        end = len(lines)
        for i in range(start + 1, len(lines)):
            if re.match(r'^\+GN=', lines[i].strip()):
                end = i; break
        # 裸 STRING 写进去能过工具，但 Sysmac 编译必然报“字符串类型必须指定大小”，
        # 与其让人到编译阶段才发现，不如这里直接拦住
        _t = (args.type or '').strip()
        _tu = _t.upper().replace(' ', '')
        if _tu == 'STRING' or _tu.endswith(' OF STRING'):
            raise SystemExit(
                f'STRING 必须带长度：写 STRING[24] 这样，不能只写 {_t}。'
                f'否则 Sysmac 编译报“字符串类型必须指定大小”')

        # 插在组内最后一条变量之后：跳过尾部空串，否则会多一个空行、
        # 并把文件结尾原有的 \r\n 吃掉
        insert_at = end
        while insert_at > start + 1 and lines[insert_at - 1].strip() == '':
            insert_at -= 1
        # NTP 是"发布到上位机"的标记，只有接口变量才带，普通变量不该有，
        # 因此默认不加，用 --ntp 显式指定
        ntp_part = '\tNTP=PublicationOnly' if getattr(args, 'ntp', False) else ''
        # VAR_INPUT / VAR_OUTPUT / VAR_IN_OUT 必须有 Ord，否则 Function/FB 的实参顺序会乱
        ord_part = ''
        if scope in ('VAR_INPUT', 'VAR_OUTPUT', 'VAR_IN_OUT'):
            used = [int(x) for x in re.findall(r'\bOrd=(\d+)', '\n'.join(lines[start:end]))]
            ord_part = '\tOrd=%d' % (max(used) + 1 if used else 0)
        # 字段顺序照工程实际规范：D → N → Ord/NTP → G
        newline = f'++D={args.type}\tN={args.name}{ord_part}{ntp_part}\tG={scope}'
        lines.insert(insert_at, newline)
        new = '\r\n'.join(lines).encode('utf-8')
        change_entry = entry
        z.close()
        rewrite_zip(src, args.out, {entry: new})
        verify_only_changed(src, args.out, [vid + '.xml'])
        print(f'已给 {owner} 加变量：{newline}')
        print(f'输出：{args.out}（原文件未动）')
        return

    if args.what == 'io':
        if getattr(args, 'name', None) and not getattr(args, 'new_name', None):
            raise SystemExit('--name 需要同时给 --new-name')
        ent = None
        for el in root.iter('Entity'):
            if el.get('type') == 'Variables' and el.get('subtype') == 'Global':
                ent = el; break
        if ent is None:
            raise SystemExit('未找到全局变量表')
        entry = f"{base}/{ent.get('id')}.xml"
        raw = z.read(entry).decode('utf-8', 'replace')
        lines = raw.replace('\r\n', '\n').replace('\r', '\n').split('\n')

        existing = set()
        for l in lines:
            mm = re.search(r'\bN=([^\t\r\n]+)', l)
            if mm:
                existing.add(mm.group(1).strip())

        if getattr(args, 'name', None):
            pairs = [(args.name, args.new_name)]
        else:
            rx = re.compile(args.match)
            pairs = []
            for l in lines:
                if 'AT=ECAT://' not in l:
                    continue
                mm = re.search(r'\bN=([^\t\r\n]+)', l)
                if mm and rx.search(mm.group(1)):
                    old = mm.group(1).strip()
                    pairs.append((old, args.prefix + old + args.suffix))
        if not pairs:
            raise SystemExit('没有匹配的 IO 映射变量')
        for old, new in pairs:
            if old not in existing:
                raise SystemExit(f'变量 {old} 不存在')
            if new in existing:
                raise SystemExit(f'新变量名 {new} 已存在，拒绝重名')

        mapping = dict(pairs)
        # 按变量名长度倒序，配合 \b 防止 Chop_Status 误改 Chop_Status2
        alt = '|'.join(re.escape(k) for k in sorted(mapping, key=len, reverse=True))
        ref_pat = re.compile(r'\b(' + alt + r')\b')

        edits = {}
        stats = {}
        for n in names:
            if not n.endswith('.xml'):
                continue
            try:
                txt = z.read(n).decode('utf-8')
            except UnicodeDecodeError:
                continue
            new_txt, cnt = ref_pat.subn(lambda m: mapping[m.group(1)], txt)
            if cnt:
                edits[n] = new_txt.encode('utf-8')
                stats[n.split('/')[-1]] = cnt

        if entry not in edits:
            raise SystemExit('全局变量表中未找到目标变量，已回滚')

        # 构建缓存里是按变量名算的哈希/符号表，改名字后不能沿用，必须删掉让 Sysmac 重建。
        # 改缓存里的名字没用（哈希对不上），Sysmac 打开仍按旧表解析并报链接错误。
        cache_suffix = ('.NexBuildResults', '.NexBuildVerifierGroup')
        dropped = []
        for n in names:
            if n.endswith(cache_suffix):
                edits[n] = None
                dropped.append(n.split('/')[-1])

        z.close()
        rewrite_zip(src, args.out, edits)
        verify_only_changed(src, args.out,
                            [n.split('/')[-1] for n in edits])
        for old, new in pairs:
            print(f'IO 变量：{old} -> {new}')
        for fn, cnt in sorted(stats.items()):
            print(f'  引用同步：{fn} {cnt} 处')
        for fn in dropped:
            print(f'  删除构建缓存：{fn}')
        print(f'共改 {len(pairs)} 个 IO 映射变量，同步 {len(stats)} 个文件，删 {len(dropped)} 个缓存')
        print(f'输出：{args.out}（原文件未动），用 Sysmac 打开后全量重建再保存')
        return

    if args.what == 'param':
        hits = [n for n in names if args.file in n and n.endswith('.xml')]
        if len(hits) != 1:
            raise SystemExit(f'文件匹配 {len(hits)} 条，需唯一：{args.file}')
        entry = hits[0]
        raw = z.read(entry).decode('utf-8', 'replace')
        pat = re.compile(r'(<' + re.escape(args.field) + r'>\s*<CurrentValue>)([^<]*)(</CurrentValue>)')
        new, cnt = pat.subn(lambda m: m.group(1) + args.value + m.group(3), raw)
        if cnt == 0:
            raise SystemExit(f'{entry} 中未找到字段 {args.field}')
        z.close()
        rewrite_zip(src, args.out, {entry: new.encode('utf-8')})
        verify_only_changed(src, args.out, [entry.split('/')[-1]])
        print(f'已改参数 {args.field} = {args.value}（{cnt} 处）')
        print(f'输出：{args.out}（原文件未动）')

    if args.what == 'setting':
        edits = {}
        log = []

        def get_text(entry):
            return z.read(entry).decode('utf-8', 'replace')

        def put_field(entry, field, value, label=''):
            """改 <Field><CurrentValue> 结构，返回命中处数"""
            s = edits.get(entry) or get_text(entry)
            pat = re.compile(r'(<' + re.escape(field) + r'>\s*<CurrentValue>)([^<]*)(</CurrentValue>)')
            new, cnt = pat.subn(lambda m: m.group(1) + value + m.group(3), s)
            if cnt == 0:
                raise SystemExit(f'{entry.split("/")[-1]} 中未找到字段 {field}')
            edits[entry] = new
            log.append(f'  {label or field} = {value}（{cnt} 处）')
            return cnt

        # 定位控制器设置实体。多控制器工程（P1/P2 两台 PLC 同一个工程）里
        # 每台控制器各有一套设置，必须按 Device 子树区分，否则只会改到第一台
        def ent_files(etype):
            """返回 [(控制器名, xml 路径)]；不在任何 Device 下的也算一个 None"""
            out = []
            seen = set()

            def walk_dev(node):
                for el in node.iter('Entity'):
                    if el.get('type') == etype and el.get('id') not in seen:
                        seen.add(el.get('id'))
                        out.append((node.get('name') if node is not root else None,
                                    f"{base}/{el.get('id')}.xml"))

            for dev in root.iter('Entity'):
                if dev.get('type') == 'Device':
                    walk_dev(dev)
            if not out:
                for el in root.iter('Entity'):
                    if el.get('type') == etype:
                        out.append((None, f"{base}/{el.get('id')}.xml"))
                        break
            return out

        def ent_file(etype, label=''):
            cands = ent_files(etype)
            if not cands:
                return None
            want = getattr(args, 'controller', None)
            if want:
                hit = [c for c in cands if c[0] == want]
                if not hit:
                    names_ = ', '.join(str(c[0]) for c in cands)
                    raise SystemExit(f'没有名为 {want} 的控制器，可选：{names_}')
                return hit[0][1]
            if len(cands) > 1:
                names_ = ', '.join(str(c[0]) for c in cands)
                raise SystemExit(
                    f'这个工程有 {len(cands)} 套{label or etype}（控制器：{names_}），'
                    f'必须用 --controller 指定改哪一个，否则可能改错设备')
            return cands[0][1]

        eip_file = ent_file('NexControllerSetupEipSetting', ' EtherNet/IP 端口设置')
        opc_file = ent_file('OpcUaServerSetting', ' OPC UA 设置')
        if eip_file is None:
            raise SystemExit('未找到内置EtherNet/IP端口设置实体')

        # 字段列表模式
        if getattr(args, 'list_fields', False):
            target = eip_file if not args.list_fields or args.list_fields == 'eip' else opc_file
            if target is None:
                raise SystemExit('未找到 OPC UA 设置实体')
            s = get_text(target)
            names = sorted(set(re.findall(r'<([A-Za-z0-9_.]+)>\s*<CurrentValue>', s)))
            print(f'{target.split("/")[-1]} 共 {len(names)} 个字段：')
            for n in names:
                if args.filter and args.filter.lower() not in n.lower():
                    continue
                m = re.search(r'<' + re.escape(n) + r'>\s*<CurrentValue>\s*([^<]*)\s*</CurrentValue>', s)
                print(f'  {n} = {m.group(1).strip() if m else ""!r}')
            z.close()
            return

        # 改 IP：四处同步（CurrentValue / EIP Address / ArchiveData / CommunicationSetting）
        if getattr(args, 'ip', None):
            new_ip = args.ip.strip()
            try:
                octets = [int(x) for x in new_ip.split('.')]
                assert len(octets) == 4 and all(0 <= x <= 255 for x in octets)
            except Exception:
                raise SystemExit(f'IP 格式不对：{new_ip}')

            # 1) 控制器端口设置的 CurrentValue
            old_ip = ''
            s = get_text(eip_file)
            m = re.search(r'<NexCpuEipTcpIpIPAddressSettingIPAddress>\s*<CurrentValue>\s*([^<]*?)\s*</CurrentValue>', s)
            if m:
                old_ip = m.group(1).strip()
            if not old_ip:
                raise SystemExit('未找到当前 IP 字段，无法定位旧值')
            if old_ip == new_ip:
                raise SystemExit(f'IP 已经是 {new_ip}，无需修改')
            if len(old_ip) != len(new_ip):
                raise SystemExit(f'新旧 IP 长度不同（{len(old_ip)} vs {len(new_ip)}），ArchiveData 是定长字段不能等长替换；请保持相同位数')
            put_field(eip_file, 'NexCpuEipTcpIpIPAddressSettingIPAddress', new_ip, '端口IP CurrentValue')

            # 2) EIP 连接设置的 Address 属性 + 3) ArchiveData 内的 ASCII 与小端二进制
            # 注意：不能拿 CurrentValue 的旧值去推断这两处。如果工程之前只改过界面那处
            # （CurrentValue=.99 而 Address/ArchiveData 还是 .10），用 .99 去搜会命中 0 处，
            # 悄悄留下不一致配置。所以各处自己取自己的旧值。
            # 连接设置同样按控制器定位：多控制器工程里 P1/P2 各有一条，
            # 取第一条会把 IP 改到另一台 PLC 的连接配置上（对端地址被写成本机，连接直接断）
            conn_file = ent_file('EipConnectionSetting', ' EIP 连接设置')
            if not conn_file:
                raise SystemExit('未找到 EipConnectionSetting 实体')
            s = edits.get(conn_file) or get_text(conn_file)

            ip_re = r'\d{1,3}(?:\.\d{1,3}){3}'
            old_addr = None
            peer_ip = None
            ma0 = re.search(r'Address="(' + ip_re + r')"', s)
            if ma0:
                old_addr = ma0.group(1)
                s = s.replace(f'Address="{old_addr}"', f'Address="{new_ip}"', 1)
                edits[conn_file] = s
                log.append(f'  EIP连接本机 Address：{old_addr} -> {new_ip}')
                # 本机地址之外的第一个 IP 视为对端（双控制器工程用来判断 ArchiveData 是否有效）
                for a in re.findall(r'Address="(' + ip_re + r')"', s):
                    if a not in (old_addr, new_ip):
                        peer_ip = a
                        break
            else:
                log.append('  EIP连接本机 Address：本工程无此属性')

            # ArchiveData：base64 → bytes → ASCII/小端双格式替换 → base64
            # 旧值优先取 Address 的旧值（同一台设备的端口配置），没有再退回 CurrentValue
            arch_old = old_addr or old_ip
            ma = re.search(r'ArchiveData="([^"]+)"', s)
            if ma:
                raw = base64.b64decode(ma.group(1))
                ob = bytes(int(x) for x in arch_old.split('.'))[::-1]  # 小端 32 位
                nb = bytes(int(x) for x in new_ip.split('.'))[::-1]
                out = raw.replace(arch_old.encode('ascii'), new_ip.encode('ascii')).replace(ob, nb)
                if len(out) != len(raw):
                    raise SystemExit('ArchiveData 替换后长度变化，已回滚')
                n_ascii = raw.count(arch_old.encode('ascii'))
                n_bin = raw.count(ob)
                if n_ascii == 0 and n_bin == 0:
                    # 双控制器工程里，非主控那台（如 P2）的连接快照可能只缓存对端地址、
                    # 不含本机 IP。此时若快照里能找到对端，说明快照本身有效，跳过即可；
                    # 本机和对端都找不到，才是旧值判断错了
                    peer_in = 0
                    if peer_ip:
                        pb = bytes(int(x) for x in peer_ip.split('.'))[::-1]
                        peer_in = raw.count(peer_ip.encode('ascii')) + raw.count(pb)
                    if peer_in:
                        log.append(f'  ArchiveData：不含本机 {arch_old}（该连接只缓存对端 {peer_ip}），已跳过')
                    else:
                        raise SystemExit(
                            f'ArchiveData 里找不到旧 IP {arch_old}，无法保证配置一致，已回滚。\n'
                            f'请先用 Sysmac 打开工程确认端口 IP，再重试')
                else:
                    b64 = base64.b64encode(out).decode('ascii')
                    s2 = s[:ma.start(1)] + b64 + s[ma.end(1):]
                    edits[conn_file] = s2
                    log.append(f'  ArchiveData：{arch_old} -> {new_ip}（ASCII {n_ascii} 处 + 小端 {n_bin} 处）')
            else:
                log.append('  ArchiveData：本工程无此属性')

            # 3.5) 对端引用同步：别的控制器的连接配置里如果把旧 IP 当对端，
            # 改了本机 IP 后也要跟着改，否则那台的连接直接失效
            ref_old = old_addr or old_ip
            for dev_name, of in ent_files('EipConnectionSetting'):
                if of == conn_file:
                    continue
                os_ = edits.get(of) or get_text(of)
                n_new, cnt = re.subn(r'Address="' + re.escape(ref_old) + r'"',
                                     f'Address="{new_ip}"', os_)
                if not cnt:
                    continue
                ma2 = re.search(r'ArchiveData="([^"]+)"', n_new)
                if ma2:
                    try:
                        raw2 = base64.b64decode(ma2.group(1))
                        oo = bytes(int(x) for x in ref_old.split('.'))[::-1]
                        nn = bytes(int(x) for x in new_ip.split('.'))[::-1]
                        out2 = raw2.replace(ref_old.encode('ascii'), new_ip.encode('ascii')).replace(oo, nn)
                        if len(out2) == len(raw2):
                            b642 = base64.b64encode(out2).decode('ascii')
                            n_new = n_new[:ma2.start(1)] + b642 + n_new[ma2.end(1):]
                    except Exception:
                        pass
                edits[of] = n_new
                log.append(f'  对端引用同步（{dev_name or "未命名"}）：{ref_old} -> {new_ip}（{cnt} 处）')

            # 4) CommunicationSetting 的 CommsRemortIPAddress
            comm_files = [n for n in z.namelist() if n.endswith('.CommunicationSetting')]
            if comm_files:
                # 一个工程里可能有多个 CommunicationSetting（空模板一份、实际配置一份），
                # 拿第一份容易改到空值上。逐个看：只有值正好等于本机旧 IP 的才改，
                # 空值和不相关网段的地址一律不动
                hit_comm = 0
                for cf in comm_files:
                    s = edits.get(cf) or get_text(cf)
                    cur = re.search(r'<CommsRemortIPAddress>\s*([^<]*?)\s*</CommsRemortIPAddress>', s)
                    cur_ip = (cur.group(1).strip() if cur else '')
                    if not cur_ip or cur_ip != ref_old:
                        continue
                    new_s, cnt = re.subn(r'(<CommsRemortIPAddress>\s*)([^<]*?)\s*(</CommsRemortIPAddress>)',
                                         lambda m: m.group(1) + new_ip + m.group(3), s)
                    if cnt:
                        edits[cf] = new_s
                        hit_comm += cnt
                if hit_comm:
                    log.append(f'  CommsRemortIPAddress = {new_ip}（{hit_comm} 处，与旧 IP 相同才改）')
                else:
                    log.append(f'  CommsRemortIPAddress：没有指向 {ref_old} 的条目，未改')
            else:
                log.append('  CommunicationSetting：未找到')

        # 通用字段模式：--file + --field + --value
        elif getattr(args, 'field', None):
            if not args.value:
                raise SystemExit('--field 需要同时给 --value')
            target = None
            if args.file:
                hits = [n for n in names if args.file in n and n.endswith('.xml')]
                if len(hits) != 1:
                    raise SystemExit(f'--file 匹配 {len(hits)} 条，需唯一')
                target = hits[0]
            else:
                target = eip_file
            put_field(target, args.field, args.value)
        else:
            raise SystemExit('需给 --ip 或 --field（或 --list-fields）')

        z.close()
        rewrite_zip(src, args.out, edits)
        verify_only_changed(src, args.out, [n.split('/')[-1] for n in edits])
        print(f'控制器设置已改（原工程未动）：')
        for line in log:
            print(line)
        print(f'输出：{args.out}')
        return

    if args.what == 'newpou':
        import uuid
        pname = args.name.strip()
        kind = args.kind  # program / functionblock / function
        KINDS = {
            'program':       dict(etype='Program',       var_sub='StructuredText',
                                  pbs='Program_', container='IecPrograms'),
            'functionblock': dict(etype='FunctionBlock', var_sub='StructuredTextFunctionBlock',
                                  pbs='FB_', container='IecFunctionBlocks'),
            'function':      dict(etype='Function',      var_sub='StructuredTextFunction',
                                  pbs='Fn_', container='IecFunctions'),
        }
        if kind not in KINDS:
            raise SystemExit(f'未知 kind：{kind}')
        k = KINDS[kind]
        etype = k['etype']
        subtype = 'StructuredText'
        if kind == 'function' and getattr(args, 'task', None):
            raise SystemExit('Function 不能挂任务，请去掉 --task')

        # 找同类型 ST 模板实体（Program 用主程序，FB 找第一个 ST FB）
        oem_entry = [n for n in names if n.endswith('.oem')][0]
        oem_raw = z.read(oem_entry).decode('utf-8', 'replace')
        tmpl = None
        for m in re.finditer(r'<Entity type="' + etype + r'" subtype="StructuredText" id="([^"]+)"', oem_raw):
            tmpl = m.group(1); break
        if not tmpl:
            raise SystemExit(
                f'本工程里没有任何 {etype}（StructuredText）可作模板，无法新建。\n'
                f'新建是从同类 POU 复制实体结构再改，所以底版里至少要有一个同类 POU。\n'
                f'解决办法：先在 Sysmac 里手工建一个空的 {etype}，或在有该类 POU 的工程上做底版。')
        # 只要有任何实体（POU / 变量组 / 任务）同名就拒绝，避免产生重名符号
        if re.search(r'\bname="' + re.escape(pname) + r'"', oem_raw):
            raise SystemExit(f'工程中已存在同名实体：{pname}')

        # 提取模板子树（按 Entity 深度配对）
        start = oem_raw.find('<Entity type="' + etype + '" subtype="StructuredText" id="' + tmpl + '"')
        pos = start; depth = 0; end = None
        while pos < len(oem_raw):
            mm = re.search(r'<Entity\b|</Entity>', oem_raw[pos:])
            if not mm: break
            tok = mm.group(); pos += mm.end()
            if tok == '<Entity': depth += 1
            else:
                depth -= 1
                if depth == 0: end = pos; break
        if end is None:
            raise SystemExit('模板实体子树解析失败')
        seg = oem_raw[start:end]

        # 收集模板子树里的所有 GUID，逐个换新
        old_ids = re.findall(r'id="([0-9a-f-]{36})"', seg)
        new_ids = {i: str(uuid.uuid4()) for i in old_ids}
        # trackingId 也换；模板根 trackingId 用于 XML 文件名关联
        old_tids = re.findall(r'trackingId="([0-9a-f-]{36})"', seg)
        new_tids = {i: str(uuid.uuid4()) for i in old_tids}
        tpl_root_tid = re.search(r'trackingId="([0-9a-f-]{36})"', seg).group(1)

        newseg = seg
        for oid, nid in new_ids.items():
            newseg = newseg.replace('id="' + oid + '"', 'id="' + nid + '"')
        for oid, nid in new_tids.items():
            newseg = newseg.replace('trackingId="' + oid + '"', 'trackingId="' + nid + '"')
        # 变量表 subtype 按 POU 类型（模板可能取自不同类型）
        newseg = re.sub(r'(<Entity type="Variables") subtype="[^"]*"',
                        lambda m: m.group(1) + ' subtype="' + k['var_sub'] + '"', newseg)
        # 根实体改名
        newseg = re.sub(r'(<Entity type="' + etype + r'" subtype="StructuredText" id="[^"]+"[^>]*?)name="[^"]+"',
                        lambda m: m.group(1) + 'name="' + pname + '"', newseg, count=1)
        newseg = re.sub(r'(<Entity type="' + etype + r'"[^>]*?trackingId="[^"]+"[^>]*?)DN="[^"]+"',
                        lambda m: m.group(1) + 'DN="' + pname + '"', newseg, count=1)
        # 日期刷新
        import datetime
        now = datetime.datetime.now().strftime('%m/%d/%Y %H:%M:%S')
        newseg = re.sub(r'(dateCreated="|dateLastModified=")[^"]+', lambda m: m.group(1) + now, newseg)

        # 找插入点：同类型容器的 ChildEntities 内，第一个同类实体前
        container = k['container']
        ci = oem_raw.find('type="' + container + '"')
        if ci < 0:
            raise SystemExit(f'未找到容器 {container}')
        first = oem_raw.find('<Entity type="' + etype + '"', ci)
        if first < 0:
            raise SystemExit('容器内没有同类实体，无法定位插入点')
        indent = re.search(r'\n(\s*)<Entity type="' + etype + r'"', oem_raw[ci:first + 200])
        pad = indent.group(1) if indent else '                '
        insert_at = first
        # 模板子树自带缩进，先按最小缩进整体归零，再统一加一层 pad，
        # 否则插进去会变成双重缩进（不影响解析但很难看）
        seg_lines = newseg.split('\n')
        indents = [len(l) - len(l.lstrip()) for l in seg_lines[1:] if l.strip()]
        base_ind = min(indents) if indents else 0
        block_lines = [seg_lines[0].lstrip()]
        for l in seg_lines[1:]:
            if not l.strip():
                block_lines.append('')
            else:
                block_lines.append(pad + l[base_ind:])
        block = '\n'.join(block_lines)
        new_oem = oem_raw[:insert_at] + block + '\r\n' + oem_raw[insert_at:]

        # 生成 XML 文件：Variables / PouBody / PouBodySourceHolder
        # 从模板子树里按类型取新 GUID
        def id_of(typ):
            m = re.search(r'<Entity type="' + typ + r'"[^>]*id="([^"]+)"', newseg)
            return m.group(1) if m else None
        def tid_of(typ):
            m = re.search(r'<Entity type="' + typ + r'"[^>]*trackingId="([^"]+)"', newseg)
            return m.group(1) if m else None

        var_id = id_of('Variables')
        body_id = id_of('PouBody')
        pbs_id = id_of('PouBodySourceHolder')
        root_tid = re.search(r'<Entity type="' + etype + r'"[^>]*trackingId="([^"]+)"', newseg).group(1)

        edits = {oem_entry: new_oem.encode('utf-8')}
        # 空变量表：Function 必须带 RETURN 组和返回值（返回值名=函数名）
        if kind == 'function':
            ret_type = getattr(args, 'ret_type', None) or 'BOOL'
            var_txt = (
                '[SLWD version=1.0]\r\n_EN=Variables\r\n'
                '+GN=VAR\tGVT=DefaultGroup\r\n'
                '+GN=VAR_INPUT\tGA=InputOutput\tGVT=EdgeInputOutputGroup\r\n'
                f'++D=BOOL\tN=EN\tOrd=0\tRO=1\tG=VAR_INPUT\r\n'
                '+GN=VAR_EXTERNAL\tGA=External\tGVT=ExternalGroup\r\n'
                '+GN=RETURN\tGA=Return\tGVT=ReturnGroup\r\n'
                f'++D={ret_type}\tN={pname}\tG=RETURN\r\n')
        elif kind == 'functionblock':
            # FB 的输入输出都挂在 VAR_INPUT 组头下（行内 G=VAR_INPUT/VAR_OUTPUT）
            var_txt = (
                '[SLWD version=1.0]\r\n_EN=Variables\r\n'
                '+GN=VAR\tGVT=DefaultGroup\r\n'
                '+GN=VAR_INPUT\tGA=InputOutput\tGVT=EdgeInputOutputGroup\r\n'
                '+GN=VAR_EXTERNAL\tGA=External\tGVT=ExternalGroup\r\n')
        else:
            var_txt = (
                '[SLWD version=1.0]\r\n_EN=Variables\r\n'
                '+GN=VAR\tGVT=DefaultGroup\r\n'
                '+GN=VAR_EXTERNAL\tGA=External\tGVT=ExternalGroup\r\n')
        edits[f'{base}/{var_id}.xml'] = var_txt.encode('utf-8')
        # 空代码体
        edits[f'{base}/{body_id}.xml'] = st_to_body('').decode('utf-8').replace('\r\n', '\n').encode('utf-8')
        # PouBodySourceHolder：FileName 用新 root trackingId（去横线，大写）
        tpl_pbs = None
        for m in re.finditer(r'<Entity type="PouBodySourceHolder"[^>]*id="([^"]+)"', seg):
            tpl_pbs = m.group(1); break
        if tpl_pbs and f'{base}/{tpl_pbs}.xml' in z.namelist():
            ps = z.read(f'{base}/{tpl_pbs}.xml').decode('utf-8', 'replace')
            # 文件名里的 trackingId 是小写无横线，与实体属性写法不同
            old_flat = tpl_root_tid.replace('-', '').lower()
            new_flat = root_tid.replace('-', '').lower()
            ps = re.sub(re.escape(old_flat), new_flat, ps, flags=re.I)
            # FileName 前缀按 POU 类型（Program_ / FB_ / Fn_）
            ps = re.sub(r'FileNameWithoutExtension="[A-Za-z]*_',
                        'FileNameWithoutExtension="' + k['pbs'], ps, count=1)
            edits[f'{base}/{pbs_id}.xml'] = ps.encode('utf-8')

        # DebugProgramSetting：模板子树里带了这个子实体并换了新 id，必须一并建 xml，
        # 否则 oem 指向一个不存在的文件（内容只有一行 Flag，Sysmac 用它存调试配置）
        dps_id = id_of('DebugProgramSetting')
        if dps_id:
            dps = ('\ufeff<?xml version="1.0" encoding="utf-8"?>\r\n'
                   '<data>\r\n  <DebugProgramSetting Flag="False" />\r\n</data>')
            edits[f'{base}/{dps_id}.xml'] = dps.encode('utf-8')

        # 挂任务：任务 XML + oem 的 NexAssociatedProgram
        if args.task:
            # 任务 XML 加 AssociatedProgramData
            tentry = None
            for el in root.iter('Entity'):
                if el.get('type') == 'NexTask' and el.get('name') == args.task:
                    tentry = f"{base}/{el.get('id')}.xml"; break
            if tentry is None:
                raise SystemExit(f'未找到任务实体：{args.task}')
            ts = (edits.get(tentry) or z.read(tentry).decode('utf-8', 'replace'))
            if re.search(r'ProgramName="' + re.escape(pname) + r'"', ts):
                raise SystemExit(f'{pname} 已在任务 {args.task} 中')
            seq = max([int(x) for x in re.findall(r'SequenceNumber="(\d+)"', ts)] or [0]) + 1
            # IniFileTrackingId 必须是 32 位小写无横线形式，带横线 Sysmac 认不到，
            # 任务树里不会出现该程序（编译却可能通过，容易漏）
            row = (f'<AssociatedProgramData ProgramName="{pname}" InstanceName="{pname}" '
                   f'IniFileTrackingId="{root_tid.replace("-", "").lower()}" StartupSetting="FALSE" '
                   f'SequenceNumber="{seq}" IsDebugProgram="false" />')
            ts = ts.replace('</Programs>', '    ' + row + '\r\n  </Programs>')
            edits[tentry] = ts.encode('utf-8')
            # oem 里任务的 ChildEntities 加 NexAssociatedProgram
            aid = str(uuid.uuid4()); atid = str(uuid.uuid4())
            oe = edits[oem_entry].decode('utf-8', 'replace')
            tm = re.search(r'<Entity type="NexTask"[^>]*name="' + re.escape(args.task) + r'"[^>]*>', oe)
            if tm:
                # 按 Entity 深度配对，找任务实体自己的 </Entity>，
                # 再取它前面最后一个 </ChildEntities>，避免插到子实体内部
                pos = tm.start(); depth = 0; end_t = None
                while pos < len(oe):
                    mm2 = re.search(r'<Entity\b|</Entity>', oe[pos:])
                    if not mm2:
                        break
                    tok = mm2.group(); pos += mm2.end()
                    if tok == '<Entity':
                        depth += 1
                    else:
                        depth -= 1
                        if depth == 0:
                            end_t = pos; break
                if end_t:
                    tail = oe.rfind('</ChildEntities>', tm.end(), end_t)
                    if tail > 0:
                        # 直接沿用任务下已有 NexAssociatedProgram 的缩进，保证格式一致
                        ex = re.search(r'\n(\s*)<Entity type="NexAssociatedProgram"', oe[tm.end():tail])
                        sub = ex.group(1) if ex else ' ' * 18
                        ap = (f'\n{sub}<Entity type="NexAssociatedProgram" subtype="StructuredText" id="{aid}" '
                              f'name="{pname}" version="0" dateCreated="{now}" dateLastModified="{now}" '
                              f'trackingId="{atid}" DN="{pname}">\n'
                              f'{sub}  <AccessInfos />\n'
                              f'{sub}  <ChildEntities />\n'
                              f'{sub}</Entity>')
                        oe = oe[:tail] + ap + oe[tail:]
                        edits[oem_entry] = oe.encode('utf-8')

        # 新建 POU 时旧符号表不含它，必须删缓存让 Sysmac 全量重建
        for n in names:
            if n.endswith(('.NexBuildResults', '.NexBuildVerifierGroup')):
                edits[n] = None

        z.close()
        rewrite_zip(src, args.out, edits)
        allowed = []
        for n in edits:
            bn = n.split('/')[-1]
            if bn.endswith('.oem'):
                allowed.append('{PROJECT}.oem')
            else:
                allowed.append(bn)
        verify_only_changed(src, args.out, allowed)
        print(f'已新建 {kind}：{pname}')
        if args.task:
            print(f'  已挂到 {args.task}')
        print(f'变更条目 {len(edits)} 个')
        print(f'输出：{args.out}（原文件未动）')
        print('已删两个构建缓存，用 Sysmac 打开后全量重建再保存')
        return


def names_search(z, etype):
    """按实体类型找 zip 条目名"""
    oems = [n for n in z.namelist() if n.endswith('.oem')]
    root = ET.fromstring(z.read(oems[0]))
    base = oems[0].split('/')[0]
    out = []
    for el in root.iter('Entity'):
        if el.get('type') == etype:
            out.append(f"{base}/{el.get('id')}.xml")
    return out


def main():
    p = argparse.ArgumentParser(description='smc2 工具集：parse / xref / snapshot / patch')
    sub = p.add_subparsers(dest='cmd', required=True)

    q = sub.add_parser('parse', help='解析工程为 JSON + 源码')
    q.add_argument('smc2'); q.add_argument('out'); q.set_defaults(func=cmd_parse)

    q = sub.add_parser('xref', help='交叉引用查询')
    q.add_argument('pattern'); q.add_argument('--out', default='_parsed')
    q.add_argument('--regex', action='store_true'); q.add_argument('--limit', type=int, default=20)
    q.add_argument('--write-only', action='store_true', help='只显示写入该变量的语句')
    q.set_defaults(func=cmd_xref)

    q = sub.add_parser('snapshot', help='快照或两版比对')
    q.add_argument('a'); q.add_argument('b', nargs='?')
    q.add_argument('--out'); q.add_argument('--limit', type=int, default=30)
    q.set_defaults(func=cmd_snapshot)

    q = sub.add_parser('patch', help='定点写入：code / vars / dtype / param / io / setting / newpou')
    qs = q.add_subparsers(dest='what', required=True)

    d = qs.add_parser('dtype', help='在数据类型表加 STRUCT / ENUM / UNION')
    d.add_argument('smc2'); d.add_argument('--out', required=True)
    d.add_argument('--name', required=True)
    d.add_argument('--dtype', required=True, choices=['STRUCT', 'ENUM', 'UNION'])
    d.add_argument('--member', action='append', default=[],
                   help='成员 名:类型[:枚举值]，可重复')
    d.set_defaults(func=cmd_patch)

    c = qs.add_parser('code', help='写入已有 POU 的 ST 代码体')
    c.add_argument('smc2'); c.add_argument('--out', required=True)
    c.add_argument('--pou', required=True); c.add_argument('--st', required=True)
    c.set_defaults(func=cmd_patch)

    v = qs.add_parser('vars', help='往变量表加声明')
    v.add_argument('smc2'); v.add_argument('--out', required=True)
    v.add_argument('--pou', required=True); v.add_argument('--name', required=True)
    v.add_argument('--type', required=True)
    v.add_argument('--group', default='VAR', help='兼容旧参数：组头名')
    v.add_argument('--scope', help='行内 G 值：VAR/VAR_INPUT/VAR_OUTPUT/VAR_IN_OUT/VAR_EXTERNAL/VAR_GLOBAL')
    v.add_argument('--ntp', action='store_true',
                   help='带 NTP=PublicationOnly（仅上位机接口变量需要，普通变量不要加）')
    v.add_argument('--controller', help='--pou GLOBAL 且工程有多台控制器时，指定加到哪一个（如 P1/P2）')
    v.set_defaults(func=cmd_patch)

    i = qs.add_parser('io', help='改 IO 映射变量名（全局变量表中的 AT=ECAT:// 行）')
    i.add_argument('smc2'); i.add_argument('--out', required=True)
    i.add_argument('--name', help='单个改：旧变量名')
    i.add_argument('--new-name', help='单个改：新变量名')
    i.add_argument('--match', default='.*', help='批量改：变量名正则，默认全部 IO 变量')
    i.add_argument('--prefix', default='', help='批量改：加前缀')
    i.add_argument('--suffix', default='', help='批量改：加后缀')
    i.set_defaults(func=cmd_patch)

    m = qs.add_parser('param', help='改已有参数字段的数值')
    m.add_argument('smc2'); m.add_argument('--out', required=True)
    m.add_argument('--file', required=True, help='条目关键片段，如 0945bb9c')
    m.add_argument('--field', required=True, help='如 NexAxisNegativeSoftwareLimit')
    m.add_argument('--value', required=True)
    m.set_defaults(func=cmd_patch)

    stp = qs.add_parser('setting', help='改控制器设置：IP 四处同步 / OPC UA / FINS 等字段')
    stp.add_argument('smc2'); stp.add_argument('--out', required=True)
    stp.add_argument('--ip', help='改控制器 IP，自动同步 CurrentValue / EIP Address / ArchiveData / CommsRemortIPAddress')
    stp.add_argument('--file', help='字段模式：zip 条目关键片段，省略则默认 EIP 设置实体')
    stp.add_argument('--field', help='字段模式：XML 字段名')
    stp.add_argument('--value', help='字段模式：新值')
    stp.add_argument('--list-fields', nargs='?', const='eip', help='列出可改字段，可跟 eip / opc')
    stp.add_argument('--controller', help='多控制器工程（如 P1/P2）指定改哪一个；只有一个控制器时可省略')
    stp.add_argument('--filter', help='配合 --list-fields 过滤字段名')
    stp.set_defaults(func=cmd_patch)

    np = qs.add_parser('newpou', help='新建 POU 空壳（Program / FunctionBlock / Function）')
    np.add_argument('smc2'); np.add_argument('--out', required=True)
    np.add_argument('--name', required=True, help='新 POU 名称')
    np.add_argument('--kind', required=True, choices=['program', 'functionblock', 'function'])
    np.add_argument('--task', help='挂到指定任务/程序名（如 PrimaryTask1），Function 不支持')
    np.add_argument('--ret-type', dest='ret_type', help='Function 返回值类型，默认 BOOL')
    np.set_defaults(func=cmd_patch)

    args = p.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
