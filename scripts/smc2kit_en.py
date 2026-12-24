# -*- coding: utf-8 -*-
"""smc2 project toolkit
parse / xref / snapshot are read-only; patch does targeted writes (code / vars / dtype / param / io / setting)
See usage notes in 使用说明.md in the same directory
"""
import sys, os, re, json, zipfile, hashlib, argparse, base64
import xml.etree.ElementTree as ET

POU_TYPES = {'Program', 'FunctionBlock', 'Function'}
# Lines exported from ladder diagrams get this prefix, for reading only; xref skips them so they don't affect ST read/write detection
LD_TAG = '//[LD] '
SKIP_TYPES = {'SolutionCustomColors', 'EntityDefinedColor', 'EntityDefinedCheckBox',
              'ProjectShortcut', 'AccessInfos', 'DebugProgramSetting'}


def decode_st(text):
    return (text.replace('&#xD;', '\r').replace('&#xA;', '\n')
                .replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&'))


def extract_source(name):
    """Extract readable source from a zip entry's content, returns (text, kind)"""
    s = name  # str passed in by the caller
    if '<StructuredTextModel' in s:
        m = re.search(r'<Text>(.*?)</Text>', s, re.S)
        if m:
            return decode_st(m.group(1)).replace('\r\n', '\n'), 'st'
    body = s.lstrip('\ufeff')
    if body.startswith('{'):
        # A PouBody may contain several ladder sections, each one an independent JSON line; parse line by line.
        # Ladder is shown read-only: each line gets the LD_TAG prefix and xref skips it, to avoid interfering with ST read/write detection.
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
            # No section has TXT (pure ladder logic): use an instruction list instead, so at least the variables and instructions used are visible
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
        raise RuntimeError('.oem entity manifest not found')
    oem = oems[0]
    base = oem.split('/')[0]
    root = ET.fromstring(z.read(oem))
    return z, base, root


def walk_pous(root):
    """Returns [{type,name,id,subtype,body_ids,var_ids,task}]"""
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
    # Clear .st files from the previous run, otherwise parsing into the same folder leaves old POU code and xref would find deleted content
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
        src = '\n\n// ===== Section =====\n\n'.join(chunks)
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

    # Global variable table SLWD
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
    print(f"Parse complete: POU {len(idx['pous'])}, global variables {len(idx['globals'])}, zip entries {idx['entries']}")
    print(f"Output: {os.path.abspath(args.out)}")
    from collections import Counter
    print('Type distribution:', dict(Counter(p['type'] for p in idx['pous'])))
    print('Task distribution:', dict(Counter(p['task'] or '(unassigned)' for p in idx['pous'])))


def cmd_xref(args):
    outdir = args.out
    idxpath = os.path.join(outdir, 'index.json')
    if not os.path.exists(idxpath):
        raise SystemExit('Run parse first')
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
            # Lines exported from ladder are read-only display; skip them to avoid misjudging read/write direction
            if line.lstrip().startswith(LD_TAG.strip()):
                continue
            for mm in hitpat.finditer(line):
                name = mm.group()
                # Read/write criterion: name immediately followed by := on the assignment-target side -> write;
                # on the right of := -> read; IF conditions and call arguments also count as read.
                after = line[mm.end():]
                m_w = re.match(r'\s*(?::=|\bOUT\b)', after)
                before = line[:mm.start()]
                is_write = False
                if m_w:
                    is_write = True
                else:
                    # The whole segment left of := is the assignment target: name before := with only spaces/indices/dots in between
                    left = re.split(r':=', before, maxsplit=1)
                    if len(left) == 1 and re.match(r'^[\w\s.\[\]]+$', before):
                        # := not reached yet; check whether := follows right after (already covered by m_w above),
                        # this handles "a.b[1] := " where the name is on the left but more characters follow it
                        tail = after
                        if re.match(r'^[\w.\[\]]*\s*:=', tail):
                            is_write = True
                hits.append((p['type'], p['name'], p['task'], n, line.rstrip('\n'), name, is_write))
                break  # record each line only once

    if getattr(args, 'write_only', False):
        hits = [h for h in hits if h[6]]

    g = [x for x in idx['globals'] if pat.search(x['name']) or pat.search(x['type'])]
    wcnt = sum(1 for h in hits if h[6])
    print(f'Declarations {len(decl_hits)} (instances {len(instances)}), source hits {len(hits)} (write {wcnt} / read {len(hits)-wcnt}), globals {len(g)}')
    if decl_hits:
        print('\n[Variable declarations]')
        for x in decl_hits[:40]:
            print(f"  {x['owner']}: {x['name']} : {x['type']}")
    if g:
        print('\n[Global variables]')
        for x in g[:40]:
            print(f"  {x['name']} : {x['type']}")
    for typ, name, task, n, line, mname, is_write in hits[:args.limit]:
        tag = 'W' if is_write else 'R'
        print(f'\n[{typ}] {name}  task={task or "-"}  line {n}  [{tag}] {mname}')
        print('  ' + line[:300])
    if len(hits) > args.limit:
        print(f'\n... {len(hits)} hits in total, increase with --limit')


def md5_snapshot(smc2):
    """Keys have the project GUID prefix stripped, so versions can be compared directly"""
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
        print(f'Snapshot {len(a)} entries -> {out}')
        return
    b = md5_snapshot(args.b)
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    print(f'A={len(a)} entries, B={len(b)} entries')
    print(f'Only in A: {len(only_a)}; only in B: {len(only_b)}; content changed: {len(changed)}')
    for tag, rows in (('Only in A', only_a), ('Only in B', only_b), ('Changed', changed)):
        for k in rows[:args.limit]:
            print(f'  [{tag}] {k}')
    if args.out:
        json.dump({'a': os.path.abspath(args.a), 'b': os.path.abspath(args.b),
                   'only_a': only_a, 'only_b': only_b, 'changed': changed},
                  open(args.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
        print(f'Report -> {args.out}')


def esc_xml(s):
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def st_to_body(st):
    """User ST text -> StructuredTextModel <Text> content"""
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
    """changes: {entry_name: bytes}; value=None means delete that entry, everything else is copied as-is.
    Entries in changes that don't exist in the original project are written as new files."""
    zin = zipfile.ZipFile(src)
    with zipfile.ZipFile(dst, 'w') as zout:
        for info in zin.infolist():
            if info.filename in changes and changes[info.filename] is None:
                continue
            zout.writestr(info, changes.get(info.filename, zin.read(info.filename)))
        # New entries (not present in the original project)
        for name, data in changes.items():
            if name not in zin.namelist() and data is not None:
                zout.writestr(name, data)


def verify_only_changed(src, dst, allowed):
    a, b = md5_snapshot(src), md5_snapshot(dst)
    diff = {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
    extra = diff - set(allowed)
    if extra:
        raise RuntimeError('Unexpected changed entries (rolled back): ' + ', '.join(sorted(extra)[:10]))
    if not diff:
        raise RuntimeError('No actual changes')
    return diff


def dtype_xml(name, dtype, members):
    """Build a DataType node. members: [(member name, type, enum value or '')]"""
    base = {'STRUCT': '', 'ENUM': 'DINT', 'UNION': ''}.get(dtype)
    if base is None:
        raise SystemExit(f'Unknown data type kind: {dtype}')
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
    # Hard guard: output path must not equal the source, otherwise ZipFile(dst,'w') would truncate the source file first
    try:
        same = os.path.exists(args.out) and os.path.samefile(src, args.out)
    except OSError:
        same = False
    if os.path.abspath(src) == os.path.abspath(args.out) or same:
        raise SystemExit(f'--out cannot be the same as the source project: {args.out}\nUse a different output file name; the original project must stay untouched')
    z, base, root = load_project(src)
    names = z.namelist()
    change_entry = None

    if args.what == 'dtype':
        ent = None
        for el in root.iter('Entity'):
            if el.get('type') == 'DataType':
                ent = el; break
        if ent is None:
            raise SystemExit('Data type table not found')
        entry = f"{base}/{ent.get('id')}.xml"
        raw = z.read(entry).decode('utf-8', 'replace')
        if f'Name="{args.name}"' in raw:
            raise SystemExit(f'Data type {args.name} already exists')
        members = []
        for spec in args.member:
            parts = spec.split(':')
            _mt = (parts[1] if len(parts) > 1 else '').strip()
            _mu = _mt.upper().replace(' ', '')
            if _mu == 'STRING' or _mu.endswith(' OF STRING'):
                raise SystemExit(
                    f'Member {parts[0]} has type {_mt}; STRING must include a length (e.g. STRING[24]), '
                    f'otherwise Sysmac fails to compile with "string type must specify a size"')
            members.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ''))

        # Enum members are unique across the whole project in Sysmac: same name as an existing type member or variable gives a compile error
        # (something like "this name is already used for member Stop of an enumerated data type"). Check before creating an ENUM.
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
                detail = '\n'.join(f'  {m} already used by {f}' for m, f in clash)
                raise SystemExit(
                    f'Enum member names clash with existing project symbols (enum members are project-wide unique):\n{detail}\n'
                    f'Rename them to avoid the clash, e.g. add a type prefix: {clash[0][0]}_x')

        node = dtype_xml(args.name, args.dtype, members)
        # Must be inserted before the </DataType> of the root <DataType Name="数据类型">,
        # not before the outermost </data> (Sysmac doesn't recognize it there)
        tag = re.search(r'^  <DataType Name="[^"]*"', raw, re.M)
        if not tag:
            raise SystemExit('Data type root node not found')
        close = raw.find('\n  </DataType>', tag.end())
        if close < 0:
            raise SystemExit('Data type root node closing tag not found')
        new = raw[:close + 1] + node + '\n' + raw[close + 1:]
        z.close()
        rewrite_zip(src, args.out, {entry: new.encode('utf-8')})
        verify_only_changed(src, args.out, [entry.split('/')[-1]])
        print(f'Created {args.dtype} data type {args.name} ({len(members)} members)')
        print(f'Output: {args.out} (original file untouched)')
        return

    if args.what == 'code':
        p = find_pou(z, base, root, args.pou)
        if not p:
            raise SystemExit(f'POU not found: {args.pou}')
        if not p['body_ids']:
            raise SystemExit(f'POU {args.pou} has no PouBody')
        entry = f"{base}/{p['body_ids'][0]}.xml"
        raw = z.read(entry).decode('utf-8', 'replace')
        if '<StructuredTextModel' not in raw:
            raise SystemExit(f'The body of {args.pou} is ladder; it cannot be overwritten directly with --st')
        new = st_to_body(open(args.st, encoding='utf-8').read())
        change_entry = entry
        z.close()
        rewrite_zip(src, args.out, {entry: new})
        verify_only_changed(src, args.out, [entry.split('/')[-1]])
        print(f"Wrote code body of {args.pou}: {entry.split('/')[-1]}")
        print(f'Output: {args.out} (original file untouched)')
        return

    if args.what == 'vars':
        if args.pou == 'GLOBAL':
            # In multi-controller projects (P1/P2) each PLC has its own global variable table, distinguished by Device subtree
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
                    names_ = ', '.join(str(c[0]) for c in cands) or '(no global variable table found)'
                    raise SystemExit(f'No controller named {want}; available: {names_}')
                vid = hit[0][1]
            elif len(cands) > 1:
                names_ = ', '.join(str(c[0]) for c in cands)
                raise SystemExit(
                    f'This project has {len(cands)} controllers, each with its own global variable table ({names_}); '
                    f'you must use --controller to choose which one to add to, otherwise it may go to the wrong PLC')
            elif len(cands) == 1:
                vid = cands[0][1]
            else:
                for el in root.iter('Entity'):
                    if el.get('type') == 'Variables' and el.get('subtype') == 'Global':
                        ent = el; break
                if ent is None:
                    raise SystemExit('Global variable table not found')
                vid = ent.get('id')
            owner = 'GLOBAL' if not want else f'GLOBAL({want})'
        else:
            p = find_pou(z, base, root, args.pou)
            if not p or not p['var_ids']:
                raise SystemExit(f'Variable table of {args.pou} not found')
            vid = p['var_ids'][0]
            owner = args.pou
        entry = f'{base}/{vid}.xml'
        raw = z.read(entry).decode('utf-8', 'replace')
        lines = raw.replace('\r\n', '\n').replace('\r', '\n').split('\n')
        if any(re.search(r'\bN=' + re.escape(args.name) + r'\b', l) for l in lines):
            raise SystemExit(f'{owner} already has variable {args.name}')
        scope = getattr(args, 'scope', None) or args.group
        header = {'VAR': 'VAR', 'VAR_INPUT': 'VAR_INPUT',
                  'VAR_OUTPUT': 'VAR_INPUT', 'VAR_IN_OUT': 'VAR_INPUT',
                  'VAR_EXTERNAL': 'VAR_EXTERNAL', 'VAR_GLOBAL': 'VAR_GLOBAL'}.get(scope)
        if not header:
            raise SystemExit(f'Unknown scope: {scope}')
        start = None
        for i, l in enumerate(lines):
            m = re.match(r'^\+GN=([^\t]+)', l.strip())
            if m and m.group(1).strip() == header:
                start = i; break
        if start is None:
            raise SystemExit(f'{owner} has no variable group header {header}')
        end = len(lines)
        for i in range(start + 1, len(lines)):
            if re.match(r'^\+GN=', lines[i].strip()):
                end = i; break
        # A bare STRING passes this tool, but Sysmac compile will always fail with "string type must specify a size";
        # better to block it here than have it discovered at compile time
        _t = (args.type or '').strip()
        _tu = _t.upper().replace(' ', '')
        if _tu == 'STRING' or _tu.endswith(' OF STRING'):
            raise SystemExit(
                f'STRING must include a length: write it like STRING[24], not just {_t}. '
                f'Otherwise Sysmac fails to compile with "string type must specify a size"')

        # Insert after the last variable in the group: skip trailing empty strings, otherwise an extra blank line appears
        # and the original \r\n at the end of the file gets swallowed
        insert_at = end
        while insert_at > start + 1 and lines[insert_at - 1].strip() == '':
            insert_at -= 1
        # NTP is the "publish to host/HMI" flag; only interface variables carry it, normal variables shouldn't,
        # so it's not added by default; specify it explicitly with --ntp
        ntp_part = '\tNTP=PublicationOnly' if getattr(args, 'ntp', False) else ''
        # VAR_INPUT / VAR_OUTPUT / VAR_IN_OUT must have Ord, otherwise Function/FB argument order gets mixed up
        ord_part = ''
        if scope in ('VAR_INPUT', 'VAR_OUTPUT', 'VAR_IN_OUT'):
            used = [int(x) for x in re.findall(r'\bOrd=(\d+)', '\n'.join(lines[start:end]))]
            ord_part = '\tOrd=%d' % (max(used) + 1 if used else 0)
        # Field order follows the project's actual convention: D -> N -> Ord/NTP -> G
        newline = f'++D={args.type}\tN={args.name}{ord_part}{ntp_part}\tG={scope}'
        lines.insert(insert_at, newline)
        new = '\r\n'.join(lines).encode('utf-8')
        change_entry = entry
        z.close()
        rewrite_zip(src, args.out, {entry: new})
        verify_only_changed(src, args.out, [vid + '.xml'])
        print(f'Added variable to {owner}: {newline}')
        print(f'Output: {args.out} (original file untouched)')
        return

    if args.what == 'io':
        if getattr(args, 'name', None) and not getattr(args, 'new_name', None):
            raise SystemExit('--name also requires --new-name')
        ent = None
        for el in root.iter('Entity'):
            if el.get('type') == 'Variables' and el.get('subtype') == 'Global':
                ent = el; break
        if ent is None:
            raise SystemExit('Global variable table not found')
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
            raise SystemExit('No matching IO-mapped variables')
        for old, new in pairs:
            if old not in existing:
                raise SystemExit(f'Variable {old} does not exist')
            if new in existing:
                raise SystemExit(f'New variable name {new} already exists, duplicate name refused')

        mapping = dict(pairs)
        # Sort by name length descending, combined with \b to avoid Chop_Status wrongly changing Chop_Status2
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
            raise SystemExit('Target variable not found in the global variable table, rolled back')

        # The build cache holds hashes/symbol tables computed from variable names; after renaming it can't be reused and must be deleted so Sysmac rebuilds it.
        # Renaming inside the cache doesn't help (hashes won't match); Sysmac would still parse the old table on open and report link errors.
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
            print(f'IO variable: {old} -> {new}')
        for fn, cnt in sorted(stats.items()):
            print(f'  References synced: {fn} {cnt} occurrences')
        for fn in dropped:
            print(f'  Build cache deleted: {fn}')
        print(f'Changed {len(pairs)} IO-mapped variables, synced {len(stats)} files, deleted {len(dropped)} caches')
        print(f'Output: {args.out} (original file untouched); open it in Sysmac, do a full rebuild and save')
        return

    if args.what == 'param':
        hits = [n for n in names if args.file in n and n.endswith('.xml')]
        if len(hits) != 1:
            raise SystemExit(f'File matched {len(hits)} entries, must be unique: {args.file}')
        entry = hits[0]
        raw = z.read(entry).decode('utf-8', 'replace')
        pat = re.compile(r'(<' + re.escape(args.field) + r'>\s*<CurrentValue>)([^<]*)(</CurrentValue>)')
        new, cnt = pat.subn(lambda m: m.group(1) + args.value + m.group(3), raw)
        if cnt == 0:
            raise SystemExit(f'Field {args.field} not found in {entry}')
        z.close()
        rewrite_zip(src, args.out, {entry: new.encode('utf-8')})
        verify_only_changed(src, args.out, [entry.split('/')[-1]])
        print(f'Parameter changed {args.field} = {args.value} ({cnt} occurrences)')
        print(f'Output: {args.out} (original file untouched)')

    if args.what == 'setting':
        edits = {}
        log = []

        def get_text(entry):
            return z.read(entry).decode('utf-8', 'replace')

        def put_field(entry, field, value, label=''):
            """Modify a <Field><CurrentValue> structure, returns the number of hits"""
            s = edits.get(entry) or get_text(entry)
            pat = re.compile(r'(<' + re.escape(field) + r'>\s*<CurrentValue>)([^<]*)(</CurrentValue>)')
            new, cnt = pat.subn(lambda m: m.group(1) + value + m.group(3), s)
            if cnt == 0:
                raise SystemExit(f'Field {field} not found in {entry.split("/")[-1]}')
            edits[entry] = new
            log.append(f'  {label or field} = {value} ({cnt} occurrences)')
            return cnt

        # Locate controller setting entities. In multi-controller projects (two PLCs P1/P2 in the same project)
        # each controller has its own set of settings; they must be distinguished by Device subtree, otherwise only the first one gets changed
        def ent_files(etype):
            """Returns [(controller name, xml path)]; anything not under a Device counts as one with None"""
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
                    raise SystemExit(f'No controller named {want}; available: {names_}')
                return hit[0][1]
            if len(cands) > 1:
                names_ = ', '.join(str(c[0]) for c in cands)
                raise SystemExit(
                    f'This project has {len(cands)} sets of{label or etype} (controllers: {names_}); '
                    f'you must use --controller to choose which one to change, otherwise the wrong device may be modified')
            return cands[0][1]

        eip_file = ent_file('NexControllerSetupEipSetting', ' EtherNet/IP port settings')
        opc_file = ent_file('OpcUaServerSetting', ' OPC UA settings')
        if eip_file is None:
            raise SystemExit('Built-in EtherNet/IP port settings entity not found')

        # Field list mode
        if getattr(args, 'list_fields', False):
            target = eip_file if not args.list_fields or args.list_fields == 'eip' else opc_file
            if target is None:
                raise SystemExit('OPC UA settings entity not found')
            s = get_text(target)
            names = sorted(set(re.findall(r'<([A-Za-z0-9_.]+)>\s*<CurrentValue>', s)))
            print(f'{target.split("/")[-1]} has {len(names)} fields:')
            for n in names:
                if args.filter and args.filter.lower() not in n.lower():
                    continue
                m = re.search(r'<' + re.escape(n) + r'>\s*<CurrentValue>\s*([^<]*)\s*</CurrentValue>', s)
                print(f'  {n} = {m.group(1).strip() if m else ""!r}')
            z.close()
            return

        # Change IP: sync in four places (CurrentValue / EIP Address / ArchiveData / CommunicationSetting)
        if getattr(args, 'ip', None):
            new_ip = args.ip.strip()
            try:
                octets = [int(x) for x in new_ip.split('.')]
                assert len(octets) == 4 and all(0 <= x <= 255 for x in octets)
            except Exception:
                raise SystemExit(f'Invalid IP format: {new_ip}')

            # 1) CurrentValue of the controller port settings
            old_ip = ''
            s = get_text(eip_file)
            m = re.search(r'<NexCpuEipTcpIpIPAddressSettingIPAddress>\s*<CurrentValue>\s*([^<]*?)\s*</CurrentValue>', s)
            if m:
                old_ip = m.group(1).strip()
            if not old_ip:
                raise SystemExit('Current IP field not found, cannot locate the old value')
            if old_ip == new_ip:
                raise SystemExit(f'IP is already {new_ip}, nothing to change')
            if len(old_ip) != len(new_ip):
                raise SystemExit(f'Old and new IP have different lengths ({len(old_ip)} vs {len(new_ip)}); ArchiveData is a fixed-length field and needs same-length replacement; keep the same number of digits')
            put_field(eip_file, 'NexCpuEipTcpIpIPAddressSettingIPAddress', new_ip, 'Port IP CurrentValue')

            # 2) Address attribute of the EIP connection settings + 3) ASCII and little-endian binary inside ArchiveData
            # Note: the old CurrentValue can't be used to infer these two. If the project previously only changed the UI one
            # (CurrentValue=.99 while Address/ArchiveData are still .10), searching for .99 hits 0 places
            # and silently leaves an inconsistent configuration. So each place takes its own old value.
            # Connection settings are also located per controller: in multi-controller projects P1/P2 each have one,
            # taking the first one would write the IP into the other PLC's connection config (peer address set to this one, connection breaks)
            conn_file = ent_file('EipConnectionSetting', ' EIP connection settings')
            if not conn_file:
                raise SystemExit('EipConnectionSetting entity not found')
            s = edits.get(conn_file) or get_text(conn_file)

            ip_re = r'\d{1,3}(?:\.\d{1,3}){3}'
            old_addr = None
            peer_ip = None
            ma0 = re.search(r'Address="(' + ip_re + r')"', s)
            if ma0:
                old_addr = ma0.group(1)
                s = s.replace(f'Address="{old_addr}"', f'Address="{new_ip}"', 1)
                edits[conn_file] = s
                log.append(f'  EIP connection local Address: {old_addr} -> {new_ip}')
                # The first IP other than the local address is treated as the peer (used in dual-controller projects to check whether ArchiveData is valid)
                for a in re.findall(r'Address="(' + ip_re + r')"', s):
                    if a not in (old_addr, new_ip):
                        peer_ip = a
                        break
            else:
                log.append('  EIP connection local Address: attribute not present in this project')

            # ArchiveData: base64 -> bytes -> ASCII/little-endian dual-format replace -> base64
            # Old value: prefer the old Address (port config of the same device), otherwise fall back to CurrentValue
            arch_old = old_addr or old_ip
            ma = re.search(r'ArchiveData="([^"]+)"', s)
            if ma:
                raw = base64.b64decode(ma.group(1))
                ob = bytes(int(x) for x in arch_old.split('.'))[::-1]  # little-endian 32-bit
                nb = bytes(int(x) for x in new_ip.split('.'))[::-1]
                out = raw.replace(arch_old.encode('ascii'), new_ip.encode('ascii')).replace(ob, nb)
                if len(out) != len(raw):
                    raise SystemExit('ArchiveData length changed after replacement, rolled back')
                n_ascii = raw.count(arch_old.encode('ascii'))
                n_bin = raw.count(ob)
                if n_ascii == 0 and n_bin == 0:
                    # In dual-controller projects, the connection snapshot of the non-master one (e.g. P2) may only cache the peer address
                    # and not contain the local IP. If the peer can be found in the snapshot, the snapshot itself is valid and can be skipped;
                    # only if neither local nor peer is found is the old value wrong
                    peer_in = 0
                    if peer_ip:
                        pb = bytes(int(x) for x in peer_ip.split('.'))[::-1]
                        peer_in = raw.count(peer_ip.encode('ascii')) + raw.count(pb)
                    if peer_in:
                        log.append(f'  ArchiveData: does not contain local {arch_old} (this connection only caches peer {peer_ip}), skipped')
                    else:
                        raise SystemExit(
                            f'Old IP {arch_old} not found in ArchiveData, configuration consistency cannot be guaranteed, rolled back.\n'
                            f'Open the project in Sysmac first to confirm the port IP, then retry')
                else:
                    b64 = base64.b64encode(out).decode('ascii')
                    s2 = s[:ma.start(1)] + b64 + s[ma.end(1):]
                    edits[conn_file] = s2
                    log.append(f'  ArchiveData: {arch_old} -> {new_ip} (ASCII {n_ascii} + little-endian {n_bin} occurrences)')
            else:
                log.append('  ArchiveData: attribute not present in this project')

            # 3.5) Peer reference sync: if another controller's connection config uses the old IP as its peer,
            # it must be updated too after changing the local IP, otherwise that connection fails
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
                log.append(f'  Peer reference synced ({dev_name or "unnamed"}): {ref_old} -> {new_ip} ({cnt} occurrences)')

            # 4) CommsRemortIPAddress in CommunicationSetting
            comm_files = [n for n in z.namelist() if n.endswith('.CommunicationSetting')]
            if comm_files:
                # A project may have several CommunicationSetting entries (one empty template, one actual config),
                # taking the first one can easily hit the empty one. Check each: only change those whose value equals the old local IP,
                # leave empty values and addresses of unrelated subnets untouched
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
                    log.append(f'  CommsRemortIPAddress = {new_ip} ({hit_comm} occurrences, only changed where equal to old IP)')
                else:
                    log.append(f'  CommsRemortIPAddress: no entries pointing to {ref_old}, not changed')
            else:
                log.append('  CommunicationSetting: not found')

        # Generic field mode: --file + --field + --value
        elif getattr(args, 'field', None):
            if not args.value:
                raise SystemExit('--field also requires --value')
            target = None
            if args.file:
                hits = [n for n in names if args.file in n and n.endswith('.xml')]
                if len(hits) != 1:
                    raise SystemExit(f'--file matched {len(hits)} entries, must be unique')
                target = hits[0]
            else:
                target = eip_file
            put_field(target, args.field, args.value)
        else:
            raise SystemExit('Specify --ip or --field (or --list-fields)')

        z.close()
        rewrite_zip(src, args.out, edits)
        verify_only_changed(src, args.out, [n.split('/')[-1] for n in edits])
        print(f'Controller settings changed (original project untouched):')
        for line in log:
            print(line)
        print(f'Output: {args.out}')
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
            raise SystemExit(f'Unknown kind: {kind}')
        k = KINDS[kind]
        etype = k['etype']
        subtype = 'StructuredText'
        if kind == 'function' and getattr(args, 'task', None):
            raise SystemExit('A Function cannot be assigned to a task, remove --task')

        # Find an ST template entity of the same type (Program uses the main program, FB takes the first ST FB)
        oem_entry = [n for n in names if n.endswith('.oem')][0]
        oem_raw = z.read(oem_entry).decode('utf-8', 'replace')
        tmpl = None
        for m in re.finditer(r'<Entity type="' + etype + r'" subtype="StructuredText" id="([^"]+)"', oem_raw):
            tmpl = m.group(1); break
        if not tmpl:
            raise SystemExit(
                f'This project has no {etype} (StructuredText) to use as a template, cannot create a new one.\n'
                f'Creation copies the entity structure of a POU of the same type and modifies it, so the base project needs at least one POU of that type.\n'
                f'Solution: first create an empty {etype} manually in Sysmac, or use a base project that already has that kind of POU.')
        # Refuse if any entity (POU / variable group / task) has the same name, to avoid duplicate symbols
        if re.search(r'\bname="' + re.escape(pname) + r'"', oem_raw):
            raise SystemExit(f'An entity with the same name already exists in the project: {pname}')

        # Extract the template subtree (pairing by Entity depth)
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
            raise SystemExit('Failed to parse the template entity subtree')
        seg = oem_raw[start:end]

        # Collect all GUIDs in the template subtree and replace each with a new one
        old_ids = re.findall(r'id="([0-9a-f-]{36})"', seg)
        new_ids = {i: str(uuid.uuid4()) for i in old_ids}
        # trackingId is replaced as well; the template root trackingId is used to link XML file names
        old_tids = re.findall(r'trackingId="([0-9a-f-]{36})"', seg)
        new_tids = {i: str(uuid.uuid4()) for i in old_tids}
        tpl_root_tid = re.search(r'trackingId="([0-9a-f-]{36})"', seg).group(1)

        newseg = seg
        for oid, nid in new_ids.items():
            newseg = newseg.replace('id="' + oid + '"', 'id="' + nid + '"')
        for oid, nid in new_tids.items():
            newseg = newseg.replace('trackingId="' + oid + '"', 'trackingId="' + nid + '"')
        # Variable table subtype according to POU type (the template may come from a different type)
        newseg = re.sub(r'(<Entity type="Variables") subtype="[^"]*"',
                        lambda m: m.group(1) + ' subtype="' + k['var_sub'] + '"', newseg)
        # Rename the root entity
        newseg = re.sub(r'(<Entity type="' + etype + r'" subtype="StructuredText" id="[^"]+"[^>]*?)name="[^"]+"',
                        lambda m: m.group(1) + 'name="' + pname + '"', newseg, count=1)
        newseg = re.sub(r'(<Entity type="' + etype + r'"[^>]*?trackingId="[^"]+"[^>]*?)DN="[^"]+"',
                        lambda m: m.group(1) + 'DN="' + pname + '"', newseg, count=1)
        # Refresh dates
        import datetime
        now = datetime.datetime.now().strftime('%m/%d/%Y %H:%M:%S')
        newseg = re.sub(r'(dateCreated="|dateLastModified=")[^"]+', lambda m: m.group(1) + now, newseg)

        # Find the insertion point: inside the ChildEntities of the same-type container, before the first entity of that type
        container = k['container']
        ci = oem_raw.find('type="' + container + '"')
        if ci < 0:
            raise SystemExit(f'Container {container} not found')
        first = oem_raw.find('<Entity type="' + etype + '"', ci)
        if first < 0:
            raise SystemExit('No entity of the same type in the container, cannot locate insertion point')
        indent = re.search(r'\n(\s*)<Entity type="' + etype + r'"', oem_raw[ci:first + 200])
        pad = indent.group(1) if indent else '                '
        insert_at = first
        # The template subtree carries its own indentation: first normalize to the minimum indent, then add one pad level uniformly,
        # otherwise it ends up double-indented once inserted (doesn't affect parsing but looks ugly)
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

        # Generate XML files: Variables / PouBody / PouBodySourceHolder
        # Take the new GUIDs by type from the template subtree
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
        # Empty variable table: a Function must have a RETURN group and return value (return value name = function name)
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
            # FB inputs and outputs all hang under the VAR_INPUT group header (inline G=VAR_INPUT/VAR_OUTPUT)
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
        # Empty code body
        edits[f'{base}/{body_id}.xml'] = st_to_body('').decode('utf-8').replace('\r\n', '\n').encode('utf-8')
        # PouBodySourceHolder: FileName uses the new root trackingId (dashes removed, uppercase)
        tpl_pbs = None
        for m in re.finditer(r'<Entity type="PouBodySourceHolder"[^>]*id="([^"]+)"', seg):
            tpl_pbs = m.group(1); break
        if tpl_pbs and f'{base}/{tpl_pbs}.xml' in z.namelist():
            ps = z.read(f'{base}/{tpl_pbs}.xml').decode('utf-8', 'replace')
            # The trackingId in file names is lowercase without dashes, different from how the entity attribute is written
            old_flat = tpl_root_tid.replace('-', '').lower()
            new_flat = root_tid.replace('-', '').lower()
            ps = re.sub(re.escape(old_flat), new_flat, ps, flags=re.I)
            # FileName prefix by POU type (Program_ / FB_ / Fn_)
            ps = re.sub(r'FileNameWithoutExtension="[A-Za-z]*_',
                        'FileNameWithoutExtension="' + k['pbs'], ps, count=1)
            edits[f'{base}/{pbs_id}.xml'] = ps.encode('utf-8')

        # DebugProgramSetting: the template subtree includes this child entity with a new id, so its xml must be created too,
        # otherwise the oem points to a non-existent file (it only has one Flag line; Sysmac uses it to store debug config)
        dps_id = id_of('DebugProgramSetting')
        if dps_id:
            dps = ('\ufeff<?xml version="1.0" encoding="utf-8"?>\r\n'
                   '<data>\r\n  <DebugProgramSetting Flag="False" />\r\n</data>')
            edits[f'{base}/{dps_id}.xml'] = dps.encode('utf-8')

        # Assign to task: task XML + NexAssociatedProgram in the oem
        if args.task:
            # Add AssociatedProgramData to the task XML
            tentry = None
            for el in root.iter('Entity'):
                if el.get('type') == 'NexTask' and el.get('name') == args.task:
                    tentry = f"{base}/{el.get('id')}.xml"; break
            if tentry is None:
                raise SystemExit(f'Task entity not found: {args.task}')
            ts = (edits.get(tentry) or z.read(tentry).decode('utf-8', 'replace'))
            if re.search(r'ProgramName="' + re.escape(pname) + r'"', ts):
                raise SystemExit(f'{pname} is already in task {args.task}')
            seq = max([int(x) for x in re.findall(r'SequenceNumber="(\d+)"', ts)] or [0]) + 1
            # IniFileTrackingId must be 32 chars, lowercase, no dashes; with dashes Sysmac doesn't recognize it
            # and the program won't appear in the task tree (yet compile may pass, so it's easy to miss)
            row = (f'<AssociatedProgramData ProgramName="{pname}" InstanceName="{pname}" '
                   f'IniFileTrackingId="{root_tid.replace("-", "").lower()}" StartupSetting="FALSE" '
                   f'SequenceNumber="{seq}" IsDebugProgram="false" />')
            ts = ts.replace('</Programs>', '    ' + row + '\r\n  </Programs>')
            edits[tentry] = ts.encode('utf-8')
            # Add NexAssociatedProgram to the task's ChildEntities in the oem
            aid = str(uuid.uuid4()); atid = str(uuid.uuid4())
            oe = edits[oem_entry].decode('utf-8', 'replace')
            tm = re.search(r'<Entity type="NexTask"[^>]*name="' + re.escape(args.task) + r'"[^>]*>', oe)
            if tm:
                # Pair by Entity depth to find the task entity's own </Entity>,
                # then take the last </ChildEntities> before it, to avoid inserting inside a child entity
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
                        # Reuse the indentation of an existing NexAssociatedProgram under the task, to keep formatting consistent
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

        # When creating a new POU the old symbol table doesn't contain it; the cache must be deleted so Sysmac does a full rebuild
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
        print(f'Created new {kind}: {pname}')
        if args.task:
            print(f'  Assigned to {args.task}')
        print(f'Changed entries: {len(edits)}')
        print(f'Output: {args.out} (original file untouched)')
        print('Both build caches deleted; open it in Sysmac, do a full rebuild and save')
        return


def names_search(z, etype):
    """Find zip entry names by entity type"""
    oems = [n for n in z.namelist() if n.endswith('.oem')]
    root = ET.fromstring(z.read(oems[0]))
    base = oems[0].split('/')[0]
    out = []
    for el in root.iter('Entity'):
        if el.get('type') == etype:
            out.append(f"{base}/{el.get('id')}.xml")
    return out


def main():
    p = argparse.ArgumentParser(description='smc2 toolkit: parse / xref / snapshot / patch')
    sub = p.add_subparsers(dest='cmd', required=True)

    q = sub.add_parser('parse', help='Parse project into JSON + source code')
    q.add_argument('smc2'); q.add_argument('out'); q.set_defaults(func=cmd_parse)

    q = sub.add_parser('xref', help='Cross-reference lookup')
    q.add_argument('pattern'); q.add_argument('--out', default='_parsed')
    q.add_argument('--regex', action='store_true'); q.add_argument('--limit', type=int, default=20)
    q.add_argument('--write-only', action='store_true', help='Only show statements that write to the variable')
    q.set_defaults(func=cmd_xref)

    q = sub.add_parser('snapshot', help='Snapshot or compare two versions')
    q.add_argument('a'); q.add_argument('b', nargs='?')
    q.add_argument('--out'); q.add_argument('--limit', type=int, default=30)
    q.set_defaults(func=cmd_snapshot)

    q = sub.add_parser('patch', help='Targeted write: code / vars / dtype / param / io / setting / newpou')
    qs = q.add_subparsers(dest='what', required=True)

    d = qs.add_parser('dtype', help='Add STRUCT / ENUM / UNION to the data type table')
    d.add_argument('smc2'); d.add_argument('--out', required=True)
    d.add_argument('--name', required=True)
    d.add_argument('--dtype', required=True, choices=['STRUCT', 'ENUM', 'UNION'])
    d.add_argument('--member', action='append', default=[],
                   help='Member name:type[:enum value], repeatable')
    d.set_defaults(func=cmd_patch)

    c = qs.add_parser('code', help='Write the ST code body of an existing POU')
    c.add_argument('smc2'); c.add_argument('--out', required=True)
    c.add_argument('--pou', required=True); c.add_argument('--st', required=True)
    c.set_defaults(func=cmd_patch)

    v = qs.add_parser('vars', help='Add a declaration to a variable table')
    v.add_argument('smc2'); v.add_argument('--out', required=True)
    v.add_argument('--pou', required=True); v.add_argument('--name', required=True)
    v.add_argument('--type', required=True)
    v.add_argument('--group', default='VAR', help='Legacy parameter: group header name')
    v.add_argument('--scope', help='Inline G value: VAR/VAR_INPUT/VAR_OUTPUT/VAR_IN_OUT/VAR_EXTERNAL/VAR_GLOBAL')
    v.add_argument('--ntp', action='store_true',
                   help='Add NTP=PublicationOnly (only needed for host/HMI interface variables, not for normal variables)')
    v.add_argument('--controller', help='With --pou GLOBAL in multi-controller projects, choose which one to add to (e.g. P1/P2)')
    v.set_defaults(func=cmd_patch)

    i = qs.add_parser('io', help='Rename IO-mapped variables (AT=ECAT:// lines in the global variable table)')
    i.add_argument('smc2'); i.add_argument('--out', required=True)
    i.add_argument('--name', help='Single rename: old variable name')
    i.add_argument('--new-name', help='Single rename: new variable name')
    i.add_argument('--match', default='.*', help='Batch rename: variable name regex, default all IO variables')
    i.add_argument('--prefix', default='', help='Batch rename: add prefix')
    i.add_argument('--suffix', default='', help='Batch rename: add suffix')
    i.set_defaults(func=cmd_patch)

    m = qs.add_parser('param', help='Change the value of an existing parameter field')
    m.add_argument('smc2'); m.add_argument('--out', required=True)
    m.add_argument('--file', required=True, help='Key fragment of the entry, e.g. 0945bb9c')
    m.add_argument('--field', required=True, help='e.g. NexAxisNegativeSoftwareLimit')
    m.add_argument('--value', required=True)
    m.set_defaults(func=cmd_patch)

    stp = qs.add_parser('setting', help='Change controller settings: IP synced in four places / OPC UA / FINS and other fields')
    stp.add_argument('smc2'); stp.add_argument('--out', required=True)
    stp.add_argument('--ip', help='Change controller IP, auto-syncs CurrentValue / EIP Address / ArchiveData / CommsRemortIPAddress')
    stp.add_argument('--file', help='Field mode: key fragment of the zip entry; if omitted, defaults to the EIP settings entity')
    stp.add_argument('--field', help='Field mode: XML field name')
    stp.add_argument('--value', help='Field mode: new value')
    stp.add_argument('--list-fields', nargs='?', const='eip', help='List editable fields, optionally followed by eip / opc')
    stp.add_argument('--controller', help='In multi-controller projects (e.g. P1/P2) choose which one to change; can be omitted with a single controller')
    stp.add_argument('--filter', help='Use with --list-fields to filter field names')
    stp.set_defaults(func=cmd_patch)

    np = qs.add_parser('newpou', help='Create an empty POU shell (Program / FunctionBlock / Function)')
    np.add_argument('smc2'); np.add_argument('--out', required=True)
    np.add_argument('--name', required=True, help='New POU name')
    np.add_argument('--kind', required=True, choices=['program', 'functionblock', 'function'])
    np.add_argument('--task', help='Assign to the given task/program name (e.g. PrimaryTask1), not supported for Function')
    np.add_argument('--ret-type', dest='ret_type', help='Function return type, default BOOL')
    np.set_defaults(func=cmd_patch)

    args = p.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()