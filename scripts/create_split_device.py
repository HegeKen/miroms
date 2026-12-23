"""
为分代续售（同一 device 代号被多代机型复用）补充新代的 devices 机型行

原理：exporters.py 的分代窗口按 devices.launch_date 选中对应那一代的行
（分代键取 launch_date >= since 的行）。新机型发布时，需要把源机型
首发的机型行（首日 launch_date 的那些分支，通常是中国大陆正式版 + demo）
克隆一份，替换 launch_date 与机型名称，否则导出会报「设备 'xxx' 在数据库中不存在」。

用法（先在 miroms/data.py 的 DEVICE_SPLITS 里加好分代配置）：
  python3 scripts/create_split_device.py mist_18 \\
      --name-zh "REDMI Note 18 5G" --name-en "REDMI Note 18 5G"
  # 确认输出无误后加 --apply 写库
  python3 scripts/create_split_device.py mist_18 \\
      --name-zh "REDMI Note 18 5G" --name-en "REDMI Note 18 5G" --apply

可选 --brands "REDMI"（不传则沿用首代首发的品牌配置）。后续新区域分支（如国际版）
仍按原流程在管理后台「新增分支」并填新机型名称和 launch_date。
"""
import argparse
import json
import sys

from miroms.data import DEVICE_SPLITS
from miroms.database import DatabaseManager

BRAND_COLUMNS = ('xiaomi', 'redmi', 'poco')


def parse_brands(raw: str) -> list:
    """解析 brands / full_brands 列：兼容 '"REDMI"'、["REDMI","POCO"]、['REDMI']"""
    text = (raw or '').strip()
    if not text:
        return []
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    else:
        text = text.strip('[]')
    return [part.strip().strip('"\'') for part in text.replace("'", '').split(',') if part.strip().strip('"\'')]


def dump_name(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


def clone_row(template: dict, launch_date: str, name: dict, brands: list) -> dict:
    """按首发行克隆出新代行：分支字段沿用，名称/品牌/发布日期替换"""
    active = {b.lower() for b in brands}
    row = {k: v for k, v in template.items() if k != 'id'}
    row['launch_date'] = launch_date
    row['full_brands'] = json.dumps(brands, ensure_ascii=False)
    row['brands'] = json.dumps(brands[0], ensure_ascii=False) if len(brands) == 1 else \
        json.dumps(', '.join(brands), ensure_ascii=False)
    row['full_names'] = dump_name(name)
    row['names'] = dump_name(name)
    for col in BRAND_COLUMNS:
        row[col] = dump_name(name) if col in active else None
    row['image'] = None
    row['internal'] = None
    row['model'] = None
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description='为 DEVICE_SPLITS 分代键补充新代 devices 机型行')
    parser.add_argument('key', help='DEVICE_SPLITS 中的分代导出代号，如 mist_18')
    parser.add_argument('--name-zh', default='', help='新机型中文名称')
    parser.add_argument('--name-en', default='', help='新机型英文名称（不填则同中文名）')
    parser.add_argument('--brands', default='', help='品牌列表，逗号分隔，如 "REDMI"；不传沿用首发行配置')
    parser.add_argument('--apply', action='store_true', help='真正写入数据库（默认仅预览）')
    args = parser.parse_args()

    conf = DEVICE_SPLITS.get(args.key)
    if not conf:
        print(f"✗ DEVICE_SPLITS 中没有分代键 '{args.key}'，请先在 miroms/data.py 里配置", file=sys.stderr)
        return 1
    source_device = str(conf.get('device') or args.key)
    since = str(conf.get('since') or '')[:10]
    if not since:
        print(f"✗ 分代键 '{args.key}' 缺少 since 发布日期", file=sys.stderr)
        return 1

    zh = args.name_zh.strip()
    en = args.name_en.strip() or zh
    if not zh and not en:
        print("✗ 请提供 --name-zh / --name-en", file=sys.stderr)
        return 1
    name = {'zh': zh or en, 'en': en or zh}

    cols = [c[0] for c in (DatabaseManager.execute('SHOW COLUMNS FROM devices', fetch_one=False) or [])]
    rows = DatabaseManager.execute(
        "SELECT * FROM devices WHERE device = %s ORDER BY launch_date, id",
        params=(source_device,), fetch_one=False)
    if not rows:
        print(f"✗ 数据库中不存在源机型 '{source_device}'", file=sys.stderr)
        return 1

    templates = [dict(zip(cols, r)) for r in rows]
    first_date = templates[0]['launch_date']
    templates = [t for t in templates if t['launch_date'] == first_date]
    print(f"分代键: {args.key} -> 源机型 {source_device}，发布日期 {since}")
    print(f"源机型首发日 {first_date} 的行（作为克隆模板）:")
    for t in templates:
        print(f"  id={t['id']} code={t['code']} tag={t['tag']} devcode={t['devcode']} "
              f"brands={t['brands']} names={t['names']}")

    inserts = []
    for t in templates:
        existing = DatabaseManager.execute(
            "SELECT id FROM devices WHERE device = %s AND code = %s AND tag = %s AND launch_date = %s",
            params=(source_device, t['code'], t['tag'], since), fetch_one=True)
        if existing:
            print(f"  ↩ 已存在: code={t['code']} tag={t['tag']} launch_date={since} (id={existing[0]})，跳过")
            continue
        brands = parse_brands(args.brands) if args.brands.strip() else parse_brands(t['full_brands'])
        if not brands:
            brands = parse_brands(t['brands'])
        inserts.append(clone_row(t, since, name, brands))

    if not inserts:
        print("没有需要新增的机型行（已存在或模板为空）")
        return 0

    print(f"\n待插入 {len(inserts)} 行:")
    for row in inserts:
        print(f"  + device={row['device']} code={row['code']} tag={row['tag']} "
              f"devcode={row['devcode']} launch_date={row['launch_date']} "
              f"brands={row['brands']} names={row['names']}")

    if not args.apply:
        print("\n（预览模式，未写库；确认无误后加 --apply）")
        return 0

    fields = [c for c in cols if c != 'id']
    placeholders = ', '.join(['%s'] * len(fields))
    sql = f"INSERT INTO devices ({', '.join(fields)}) VALUES ({placeholders})"
    with DatabaseManager.transaction():
        for row in inserts:
            new_id = DatabaseManager.insert(sql, params=tuple(row[f] for f in fields), raise_on_error=True)
            print(f"  ✓ 已插入 id={new_id} code={row['code']} tag={row['tag']}")

    print(f"\n✓ 已为 '{args.key}' 补充 {len(inserts)} 行机型数据，可重新执行 exporter.py / push.py")
    print(f"  提醒：导出图请确认 data/images/{args.key}.png 已就位")
    return 0


if __name__ == '__main__':
    sys.exit(main())
