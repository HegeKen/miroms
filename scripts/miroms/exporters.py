import json
import logging
import re
from functools import cmp_to_key
from pathlib import Path
from typing import Set, List, Tuple, Dict, Any, Optional

from miroms.database import DatabaseManager
from miroms.constants import branches
from miroms.data import unreleased, DEVICE_NAME_ALIASES, DEVICE_SPLITS
from miroms.logs_store import LogStore
from miroms.utils import FileUtils, beijing_now

# 导出目录基准路径（使用绝对路径，避免 cwd 依赖）
_EXPORT_BASE = Path(FileUtils.get_base_path()) / "data" / "api"


# ==================== 分代续售（同一代号对应多代机型） ====================
# 配置见 miroms/data.py: DEVICE_SPLITS。roms 表按代号存储、没有机型标记，
# 所以只能按 ROM 发布日期切分：旧机型取 since 之前，新机型取 since 及以后。

def _date_only(value: Any) -> Optional[str]:
		"""日期值 -> YYYY-MM-DD（空值返回 None）"""
		text = str(value or '').strip()[:10]
		return text or None


def _resolve_export_device(device: str) -> Tuple[str, Optional[str], Optional[str]]:
		"""导出代号 -> (数据库真实代号, since, until)

		since / until 为 ROM 发布日期窗口（左闭右开）。分代键取 [since, ∞)；
		源代号默认不设上限——旧机型不会因新机型发布而停更，需要时可在配置里显式写 until。
		"""
		conf = DEVICE_SPLITS.get(device)
		if conf:
				return str(conf.get('device') or device), _date_only(conf.get('since')), _date_only(conf.get('until'))
		return device, None, None


def _rom_window_clause(since: Optional[str], until: Optional[str]) -> Tuple[str, Tuple]:
		"""ROM 发布日期窗口的 SQL 片段

		以 release_date 为准（真实发布日）；beta_date 是内测日，可能早于机型上市，
		仅作回退。没有日期的 ROM 视为最旧，只落入旧机型一侧。
		"""
		date_expr = "COALESCE(`release_date`, `beta_date`)"
		if since:
				return f" AND {date_expr} >= %s", (since,)
		if until:
				return f" AND ({date_expr} < %s OR {date_expr} IS NULL)", (until,)
		return "", ()


def _device_row_clause(since: Optional[str], until: Optional[str]) -> Tuple[str, Tuple]:
		"""devices 表取数条件：分代设备按 launch_date 选中对应那一代的行"""
		if since:
				return " AND `launch_date` >= %s ORDER BY `launch_date`, `id` LIMIT 1", (since,)
		if until:
				return " AND `launch_date` < %s ORDER BY `launch_date` DESC, `id` LIMIT 1", (until,)
		return "", ()


def _split_export_key(device: str, date_text: str) -> str:
		"""源代号 + ROM 发布日期 -> 分代导出代号；未命中分代配置时原样返回"""
		if not date_text:
				return device
		best: Optional[Tuple[str, str]] = None
		for key, conf in DEVICE_SPLITS.items():
				if str(conf.get('device')) != device:
						continue
				since = _date_only(conf.get('since'))
				if not since or date_text < since:
						continue
				if best is None or since < best[0]:
						best = (since, key)
		return best[1] if best else device


def parse_rom_logs(rom: Tuple, index: int = 14) -> Dict[str, Any]:
		"""把一行 roms 的 logs 列（语言中性 ID 引用结构）解析为 {语言列: 日志对象}

		roms.logs 存 [[模块ID,[条目ID,...],语言掩码],...]，经 LogStore 内存映射
		还原为 {"logs_zh": {"模块": ["条目", ...]}, "logs_en": {...}, ...}，
		语言掩码保证只输出该 ROM 真正拥有的语言。导出格式与历史一致。
		"""
		if len(rom) <= index or not rom[index]:
				return {}
		value = rom[index]
		try:
				parsed = json.loads(value) if isinstance(value, str) else value
				return LogStore.build_localized(parsed)
		except (json.JSONDecodeError, TypeError):
				return {}


def build_log_entry(logs_map: Dict[str, Any]) -> Dict[str, Any]:
		"""构造单个 ROM 的日志对象：logs_zh / logs_en 固定存在（保持既有接口结构），其余语种按有值才写"""
		entry: Dict[str, Any] = {
				"logs_zh": logs_map.get("logs_zh"),
				"logs_en": logs_map.get("logs_en")
		}
		for column, value in logs_map.items():
				if column not in entry and value:
						entry[column] = value
		return entry


def normalize_bigver(bigver: Any) -> str:
		"""将数据库 bigver 原始值标准化为大版本格式（与 V2 一致）。

		例如: "HyperOS 3" -> "OS3", "MIUI 14" -> "V14", "STAN 15" -> "STAN"。
		"""
		if not bigver:
				return ""
		if str(bigver).startswith("STAN"):
				return "STAN"
		return (
				str(bigver)
				.replace("MIUI ", "V")
				.replace("HyperOS ", "OS")
				.replace("VV", "V")
		)


# ==================== ROM 版本号排序 ====================
# 排序规则：版本族为主（HyperOS/OS 系优先于 MIUI/V 系），同族内版本号数字段降序，
# release_date 为辅（降序、空值置后）。
# MIUI(V) 与 HyperOS(OS) 的数字段不可直接比较（V14 的数字段 14 会大于 OS3 的 3），
# 故先按字母前缀划分族再比数字，避免 MIUI 14 排在 HyperOS 3 之前；
# 同族内数字段逐位比较，避免 OS4.0.11 被排在 OS4.0.6 之前（直接比字符串会出错）。
# 版本号形如 V10.1.1.0.MXDCNFI / OS2.0.1.0.VOBCNXM，取字母前缀后的数字段逐位比较。
_ROM_VERSION_RE = re.compile(r'^[A-Za-z]*(\d+(?:\.\d+)*)')
_ROM_PREFIX_RE = re.compile(r'^([A-Za-z]+)')


def _rom_version_parts(version: Any) -> List[int]:
		"""提取版本号中的数字段，如 'V10.1.1.0.MXDCNFI' -> [10, 1, 1, 0]。"""
		m = _ROM_VERSION_RE.match(str(version or ''))
		if not m:
				return []
		return [int(x) if x.isdigit() else 0 for x in m.group(1).split('.')]


def _rom_family_rank(version: Any) -> int:
		"""ROM 版本族排名，用于跨大版本排序：HyperOS(OS) 系 0 < MIUI(V) 系 1 < 其他 2。"""
		m = _ROM_PREFIX_RE.match(str(version or ''))
		prefix = (m.group(1) or '').upper() if m else ''
		if prefix.startswith('OS'):
				return 0
		if prefix.startswith('V'):
				return 1
		return 2


# 大版本号正则：匹配字母前缀(OS/V)后的数字段，如 "OS4" / "V12.5" / "V816"
_BIGVER_RE = re.compile(r'^(OS|V)?(\d+(?:\.\d+)*)$')


def _bigver_parts(bigver: str) -> Tuple[str, List[int]]:
		"""拆解大版本为 (前缀, 数字段列表)，如 "V12.5" -> ('V', [12, 5])。无数字前缀类别返回 ('', [])。"""
		m = _BIGVER_RE.match(bigver)
		if not m:
				return '', []
		return (m.group(1) or '', [int(x) for x in m.group(2).split('.')])


def _compare_bigver(a: str, b: str) -> int:
		"""大版本排序比较，与前端 osSort 保持一致：
		- 无数字前缀类别（STAN/Stock）排最末并按字母序；
		- OS 系（HyperOS）优先于 V 系（MIUI）；
		- 同前缀按数字段逐位降序（V12.5 排在 V12 与 V13 之间）。
		"""
		pa, va = _bigver_parts(a)
		pb, vb = _bigver_parts(b)
		if not va or not vb:
				if not va and not vb:
						return (a > b) - (a < b)
				return 1 if not va else -1
		if pa != pb:
				return -1 if pa == 'OS' else 1
		for x, y in zip(va, vb):
				if x != y:
						return y - x
		if len(va) != len(vb):
				return len(vb) - len(va)
		return (a > b) - (a < b)


def _compare_roms(a: Dict[str, Any], b: Dict[str, Any]) -> int:
		"""ROM 排序比较：版本族（OS 优先于 V）→ 版本号数字段降序 → release_date 降序（空值置后）。"""
		fa = _rom_family_rank(a.get("miui", ""))
		fb = _rom_family_rank(b.get("miui", ""))
		if fa != fb:
				return fa - fb
		pa = _rom_version_parts(a.get("miui", ""))
		pb = _rom_version_parts(b.get("miui", ""))
		n = max(len(pa), len(pb))
		for i in range(n):
				x = pa[i] if i < len(pa) else 0
				y = pb[i] if i < len(pb) else 0
				if x != y:
						return y - x
		ra = a.get("release") or ""
		rb = b.get("release") or ""
		if ra != rb:
				if not ra:
						return 1
				if not rb:
						return -1
				return 1 if ra < rb else -1
		return 0


# ==================== 共享 btag 分支消岐 ====================
# 同一 btag 可能被多条 constants 记录共用（如印度地区 btag=INSO 下同时定义了
# INXM 标准版与 INFK FK 变体）。此时设备实际归属哪个子分支，由设备 code 约定决定：
# code 含 _fk_ 的为 FK 变体（tag=INFK），否则为标准版（tag=INXM）。
# 这里预先统计出所有被共享的 btag，仅在共享时做过滤，避免误伤单一 btag 的分支。
_shared_btags: Set[str] | None = None


def _get_shared_btags() -> Set[str]:
		"""返回在 constants 中被多条记录共用的 btag 集合（如 INSO）。"""
		global _shared_btags
		if _shared_btags is None:
				seen: Set[str] = set()
				_shared_btags = set()
				for branch in branches:
						btag = branch.get("btag")
						if not btag:
								continue
						if btag in seen:
								_shared_btags.add(btag)
						seen.add(btag)
		return _shared_btags


def _should_keep_sub_branch(branch: Dict[str, Any], branch_code: str) -> bool:
		"""判断共享 btag 下的某条子分支（如 INXM / INFK）是否应保留。

		仅在 btag 被共享时调用。约定：设备 code 含 _fk_ 表示 FK 变体（tag=INFK），
		否则为标准版（tag=INXM），据此只保留匹配的子分支，避免同一 btag 重复输出。
		"""
		device_is_fk = "_fk_" in (branch_code or "")
		branch_tag = (branch.get("tag") or "").upper()
		branch_is_fk = "FK" in branch_tag
		if device_is_fk:
				return branch_is_fk
		return not branch_is_fk


# ==================== 设备系列（series）排序 ====================
# 品牌排序权重：Xiaomi > REDMI > POCO
_BRAND_ORDER: Dict[str, int] = {"xiaomi": 0, "redmi": 1, "poco": 2}

# series 数据缓存（惰性加载，避免每台设备导出时重复查询）
_series_cache: Dict[str, Any] | None = None


def _brand_key(full_name: str) -> str:
		"""品牌全称/简称 → 品牌 key（xiaomi/redmi/poco），无法识别返回空串"""
		v = (full_name or "").lower()
		if "xiaomi" in v:
				return "xiaomi"
		if "redmi" in v:
				return "redmi"
		if "poco" in v:
				return "poco"
		return ""


def _series_row_key(row: Tuple) -> Tuple[int, int, int]:
		"""series 行排序 key：(品牌顺序, sort_order, id)"""
		brand = row[1] or ""
		return (
				_BRAND_ORDER.get(brand, 99),
				int(row[5] or 0),
				int(row[0] or 0),
		)


def load_series_data() -> Dict[str, Any]:
		"""读取 series 表并结合设备基准行 id，解析出全局设备排序顺序。

		返回:
		- order: 全局有序的设备代号列表（入系列设备按品牌→系列→系列内序号去重排序，
		  未入系列的设备按品牌顺序+代号拼接到末尾）
		- devices: {代号: {brand, zh, en}}，每台设备归属的「主系列」（品牌+名称）
		- device_series: {代号: [{brand, zh, en}, ...]}，每台设备归属的全部系列
		- series: series 表原始行（含解析后的 codenames 列表）
		"""
		global _series_cache
		if _series_cache is not None:
				return _series_cache

		# 1. 设备代号 -> 基准行 id（优先 tag='CnOO'，否则最小 id）
		device_sql = """SELECT d.device,
				COALESCE(MAX(CASE WHEN d.tag = 'CnOO' THEN d.id END), MIN(d.id)) AS ref_id
				FROM devices d GROUP BY d.device"""
		device_rows = DatabaseManager.execute(device_sql, params=(), fetch_one=False) or []
		device_to_ref: Dict[str, int] = {}
		ref_to_device: Dict[int, str] = {}
		for row in device_rows:
				if not row or len(row) < 2 or not row[0]:
						continue
				device, ref_id = row[0], row[1]
				device_to_ref[device] = ref_id
				if ref_id is not None and ref_id not in ref_to_device:
						ref_to_device[ref_id] = device

		# 2. 读取 series 表并按（品牌 -> sort_order -> id）排序
		# 若 series 表尚未建表/读取失败，DatabaseManager.execute 会返回 None，
		# 这里需兜底为空列表，避免 .sort() 抛错中断整个导出流程。
		series_rows = DatabaseManager.execute(
				"""SELECT id, brand, name_zh, name_en, device_ids, sort_order
					 FROM series ORDER BY sort_order, id""",
				params=(), fetch_one=False,
		) or []
		series_rows = [r for r in series_rows if r]
		series_rows.sort(key=_series_row_key)

		all_series_devices: List[str] = []          # 全局有序（保序 + 去重）
		seen: Set[str] = set()
		device_series: Dict[str, List[Dict[str, str]]] = {}
		parsed_series: List[Dict[str, Any]] = []

		def _add_device(dev: str, meta: Dict[str, str]) -> None:
				if not dev:
						return
				if dev not in seen:
						seen.add(dev)
						all_series_devices.append(dev)
				device_series.setdefault(dev, []).append(meta)

		for row in series_rows:
				if not row or len(row) < 5:
						continue
				sid, brand, name_zh, name_en = row[0], row[1], row[2], row[3]
				dev_ids_raw = row[4]
				brand_key = (brand or "").lower() or ""
				codenames: List[str] = []
				parsed_ids: List[int] = []
				if dev_ids_raw:
						try:
								parsed = json.loads(dev_ids_raw) if isinstance(dev_ids_raw, str) else dev_ids_raw
								if isinstance(parsed, list):
										for rid in parsed:
												try:
														i = int(rid)
												except (TypeError, ValueError):
														continue
												if i not in parsed_ids:
														parsed_ids.append(i)
												dev = ref_to_device.get(i)
												if dev and dev not in codenames:
														codenames.append(dev)
						except (json.JSONDecodeError, TypeError):
								pass
				for dev in codenames:
						_add_device(dev, {
								"brand": brand_key,
								"zh": str(name_zh or ""),
								"en": str(name_en or ""),
						})
				parsed_series.append({
						"id": int(sid or 0),
						"brand": brand_key,
						"name_zh": str(name_zh or ""),
						"name_en": str(name_en or ""),
						"sort_order": int(row[5] or 0),
						"device_ids": parsed_ids,
						"codenames": codenames,
				})

		# 3. 未入系列的设备按「品牌顺序 + 代号」拼接到末尾
		tail_devices = sorted(
				[d for d in device_to_ref if d not in seen],
				key=lambda d: (_BRAND_ORDER.get(_brand_key(d), 99), d),
		)
		order = all_series_devices + tail_devices

		# 4. 每台设备的主系列（取品牌排序最靠前的那个）
		devices: Dict[str, Dict[str, str]] = {}
		for dev in all_series_devices:
				entries = device_series.get(dev, [])
				if entries:
						entries_sorted = sorted(entries, key=lambda e: _BRAND_ORDER.get(e["brand"], 99))
						devices[dev] = entries_sorted[0]

		_series_cache = {
				"order": order,
				"devices": devices,
				"device_series": device_series,
				"series": parsed_series,
		}
		return _series_cache


def export_series_index() -> Dict[str, Any]:
		"""将 series 排序结果写入 data/api/v3/series.json，供前端与 generate-index 消费。"""
		logger = logging.getLogger(__name__)
		data = load_series_data()
		index_struct: Dict[str, Any] = {
				"order": data["order"],
				"devices": data["devices"],
				"series": data["series"],
		}
		out_dir = _EXPORT_BASE / 'v3'
		out_dir.mkdir(parents=True, exist_ok=True)
		file_path = out_dir / 'series.json'
		temp_path = file_path.with_suffix('.tmp')
		try:
				with open(temp_path, 'w', encoding='utf-8') as f:
						json.dump(index_struct, f, ensure_ascii=False, indent=2)
				temp_path.replace(file_path)
		except (IOError, OSError) as e:
				logger.error(f"series 索引写入失败 {file_path}: {e}")
				if temp_path.exists():
						temp_path.unlink(missing_ok=True)
				raise IOError(f"无法写入 series 索引 {file_path}: {e}")
		return index_struct


def export_statistics() -> Dict[str, Any]:
		"""将数据库真实统计写入 data/api/v3/statistics.json，供官网首页展示。
		
		口径与后台一致：
		- deviceCount: devices 表 device 列去重后的数量
		- branchCount: devices 表的实际行数
		- romCount: roms 表的实际行数
		- todayNewRoms: roms 表今日新增（insdate >= CURDATE()）
		"""
		logger = logging.getLogger(__name__)
		
		def _count(sql: str) -> int:
				row = DatabaseManager.query_one(sql)
				return int(row[0]) if row else 0
		
		stats: Dict[str, Any] = {
				"deviceCount": _count("SELECT COUNT(DISTINCT device) FROM devices"),
				"branchCount": _count("SELECT COUNT(*) FROM devices"),
				"romCount": _count("SELECT COUNT(*) FROM roms"),
				"todayNewRoms": _count("SELECT COUNT(*) FROM roms WHERE insdate >= CURDATE()"),
		}
		out_dir = _EXPORT_BASE / 'v3'
		out_dir.mkdir(parents=True, exist_ok=True)
		file_path = out_dir / 'statistics.json'
		temp_path = file_path.with_suffix('.tmp')
		try:
				with open(temp_path, 'w', encoding='utf-8') as f:
						json.dump(stats, f, ensure_ascii=False, indent=2)
				temp_path.replace(file_path)
		except (IOError, OSError) as e:
				logger.error(f"statistics 写入失败 {file_path}: {e}")
				if temp_path.exists():
						temp_path.unlink(missing_ok=True)
				raise IOError(f"无法写入 statistics {file_path}: {e}")
		return stats


def export_dev() -> Dict[str, Any]:
		"""导出开发版（周更）公告与更新日志到 data/api/v3/dev/

		产物：
		  v3/dev/index.json            周次索引（按周数降序，含大陆版 / 国际版两条）
		  v3/dev/<region>/<week>.json  单周详情：公告 + 机型清单 + 多语言更新日志

		机型 / ROM 清单不落在 dev 表里，而是按 `roms.dev_week = week AND zone = 区域`
		现算（版本号 / Android / 发布日期 / 卡刷线刷包读 roms，机型名读 devices），
		因此输出结构与历史一致，但库里不再重复存一份 JSON。
		"""
		logger = logging.getLogger(__name__)

		# 机型名：每台设备取代表行（优先 tag='CnOO'，否则最小 id）
		name_map: Dict[str, Dict[str, str]] = {}
		name_rows = DatabaseManager.query_all(
				"SELECT d.`device`, d.`full_names`, d.`names` FROM `devices` d "
				"JOIN (SELECT `device`, COALESCE(MAX(CASE WHEN `tag` = 'CnOO' THEN `id` END), MIN(`id`)) AS ref_id "
				"      FROM `devices` GROUP BY `device`) ref "
				"  ON ref.`device` = d.`device` AND ref.ref_id = d.`id`"
		)
		for device, full_names, names in name_rows or []:
				label = {'zh': '', 'en': ''}
				for raw in (full_names, names):
						if not raw:
								continue
						try:
								parsed = json.loads(raw)
						except (json.JSONDecodeError, TypeError):
								continue
						if isinstance(parsed, dict):
								label['zh'] = label['zh'] or str(parsed.get('zh') or '')
								label['en'] = label['en'] or str(parsed.get('en') or '')
				name_map[str(device)] = label

		# 已绑定到某一周的开发版 ROM，按 (week, zone) 归组
		rom_rows = DatabaseManager.query_all(
				"SELECT `dev_week`, `zone`, `device`, `version`, `android`, `release_date`, "
				"`recovery`, `fastboot` FROM `roms` WHERE `dev_week` IS NOT NULL "
				"ORDER BY `release_date` IS NULL, `release_date`, `id`"
		)
		by_week: Dict[tuple, List[tuple]] = {}
		for row in rom_rows or []:
				by_week.setdefault((int(row[0]), int(row[1] or 1)), []).append(row)

		rows = DatabaseManager.query_all(
				"SELECT `week`, `region`, `zone`, `bigver`, `versions`, `title_zh`, `title_en`, `post_id`, "
				"`update_time`, `release_date`, `description`, `attention`, `suspended`, "
				"`logs`, `source` FROM `dev` WHERE `show` = 1 ORDER BY `week` DESC, `region` ASC"
		)

		base = _EXPORT_BASE / 'v3' / 'dev'
		base.mkdir(parents=True, exist_ok=True)

		def _json(value: Any, default: Any) -> Any:
				if value in (None, ''):
						return default
				if isinstance(value, (list, dict)):
						return value
				try:
						return json.loads(value)
				except (json.JSONDecodeError, TypeError):
						return default

		def _text(value: Any) -> str:
				return '' if value is None else str(value)

		weeks: List[Dict[str, Any]] = []
		saved = 0
		for row in rows or []:
				week, region = int(row[0]), (_text(row[1]) or 'cn')
				zone = int(row[2]) if row[2] is not None else (1 if region == 'cn' else 2)

				logs_value = row[13]
				localized: Dict[str, Any] = {}
				if logs_value:
						try:
								localized = LogStore.build_localized(json.loads(logs_value))
						except (json.JSONDecodeError, TypeError):
								localized = {}

				devices: List[Dict[str, Any]] = []
				rom_list: List[Dict[str, Any]] = []
				seen_devices = set()
				for rom in by_week.get((week, zone), []):
						device = _text(rom[2])
						name = name_map.get(device) or {'zh': '', 'en': ''}
						rom_list.append({
								"device": device,
								"name": name,
								"version": _text(rom[3]),
								"android": _text(rom[4]),
								"release": _text(rom[5])[:10],
								"recovery": _text(rom[6]),
								"fastboot": _text(rom[7]),
						})
						if device and device not in seen_devices:
								seen_devices.add(device)
								devices.append({"device": device, "name": name})

				detail = {
						"week": week,
						"region": region,
						"zone": zone,
						"bigver": _text(row[3]),
						"versions": _text(row[4]),
						"title": {"zh": _text(row[5]), "en": _text(row[6])},
						"postId": _text(row[7]),
						"update": _text(row[8]),
						"release": _text(row[9])[:10],
						"description": _json(row[10], []),
						"attention": _json(row[11], []),
						"suspended": _json(row[12], []),
						"devices": devices,
						"roms": rom_list,
						"logs": localized,
						"source": _text(row[14]),
				}

				region_dir = base / region
				region_dir.mkdir(parents=True, exist_ok=True)
				file_path = region_dir / f'{week}.json'
				temp_path = file_path.with_suffix('.tmp')
				try:
						with open(temp_path, 'w', encoding='utf-8') as f:
								json.dump(detail, f, ensure_ascii=False, indent=2)
						temp_path.replace(file_path)
						saved += 1
				except (IOError, OSError) as e:
						logger.error(f"开发版周报写入失败 {file_path}: {e}")
						temp_path.unlink(missing_ok=True)
						continue

				weeks.append({
						"week": week,
						"region": region,
						"zone": zone,
						"bigver": detail["bigver"],
						"versions": detail["versions"],
						"title": detail["title"],
						"release": detail["release"],
						"deviceCount": len(devices),
						"hasLogs": bool(localized),
						"languages": list(localized.keys()),
				})

		index = {
				"generatedAt": beijing_now().strftime('%Y-%m-%d %H:%M:%S'),
				"total": len(weeks),
				"latest": weeks[0]["week"] if weeks else 0,
				"oldest": weeks[-1]["week"] if weeks else 0,
				"regions": sorted({item["region"] for item in weeks}),
				"weeks": weeks,
		}
		index_path = base / 'index.json'
		temp_path = index_path.with_suffix('.tmp')
		try:
				with open(temp_path, 'w', encoding='utf-8') as f:
						json.dump(index, f, ensure_ascii=False, indent=2)
				temp_path.replace(index_path)
		except (IOError, OSError) as e:
				logger.error(f"开发版索引写入失败 {index_path}: {e}")
				temp_path.unlink(missing_ok=True)
				raise IOError(f"无法写入开发版索引 {index_path}: {e}")

		logger.info(f"开发版导出完成: {saved} 个周次")
		return index


def exportV1(device: str) -> Optional[Dict[str, Any]]:
		if device in unreleased:
				return None
		else:
				# 分代续售：导出代号可能对应数据库里的另一个代号，并带 ROM 发布日期窗口
				source_device, since, until = _resolve_export_device(device)
				window_clause, window_params = _rom_window_clause(since, until)

				type_sql = "SELECT type FROM roms WHERE device = %s" + window_clause
				types = DatabaseManager.execute(type_sql, params=(source_device, *window_params), fetch_one=False)
				if "MIUI" not in str(types):
						return None
				else:
						logger = logging.getLogger(__name__)

						# 输入验证
						if not device or not isinstance(device, str):
										raise ValueError("设备代号必须是有效的非空字符串")

						# 清理输入，防止路径遍历
						device = device.strip().replace("/", "").replace("\\", "")
						device = DEVICE_NAME_ALIASES.get(device, device)
						source_device, since, until = _resolve_export_device(device)
						window_clause, window_params = _rom_window_clause(since, until)

						try:
										# ==================== 阶段1: 批量获取设备基础信息 ====================
										logger.info(f"开始导出设备数据: {device}")

										# 使用参数化查询（%s占位符）防止SQL注入
										# 分代设备按 launch_date 选中这一代的行
										row_clause, row_params = _device_row_clause(since, until)
										device_sql = "SELECT code, full_names, devtag FROM devices WHERE device = %s" + row_clause
										device_data = DatabaseManager.execute(
														device_sql, params=(source_device, *row_params), fetch_one=True)

										if not device_data:
														raise ValueError(f"设备 '{device}' 在数据库中不存在")

										# 安全解析设备名称JSON
										device_code = device_data[0] if len(device_data) > 1 else device
										name_json_str = device_data[1] if len(device_data) > 2 else '{}'
										dev_code = device_data[2] if len(device_data) > 2 else '""'

										try:
														device_names = json.loads(name_json_str) if isinstance(name_json_str, str) else {}
														if not isinstance(device_names, dict):
																		device_names = {}
										except json.JSONDecodeError as e:
														logger.warning(f"设备 {device} 的名称JSON解析失败: {e}, 使用默认值")
														device_names = {}

										# ==================== 阶段2: 批量获取版本信息（单次查询） ====================
										ver_sql = (
														"SELECT DISTINCT android, bigver FROM roms "
														"WHERE device = %s AND type = 'MIUI'" + window_clause +
														" ORDER BY CAST(SUBSTRING_INDEX(android, '.', 1) AS UNSIGNED) DESC, "
														"CAST(SUBSTRING_INDEX(SUBSTRING_INDEX(android, '.', 2), '.', -1) AS UNSIGNED) DESC"
										)
										ver_data = DatabaseManager.execute(
														ver_sql, params=(source_device, *window_params), fetch_one=False)

										android_versions: List[str] = []
										miui_versions: List[str] = []

										for row in ver_data or []:
														android_ver = row[0] if row else None
														bigver = row[1] if len(row) > 1 else None

														if android_ver and android_ver not in android_versions:
																		android_versions.append(android_ver)

														if bigver:
																		miui_ver = bigver.replace("MIUI ", "V").replace("VV", "V")
																		if "." not in miui_ver:
																						miui_ver = f"{miui_ver}.0"
																		if miui_ver not in miui_versions:
																						miui_versions.append(miui_ver)

										android_versions.reverse()
										miui_versions.reverse()

										# ==================== 阶段3: 批量获取分支代码映射（单次查询） ====================
										branch_codes_sql = """
														SELECT tag, code, region
														FROM devices
														WHERE device = %s AND tag IS NOT NULL AND tag != ''
										"""
										branch_codes_data = DatabaseManager.execute(branch_codes_sql, params=(source_device,), fetch_one=False)

										branch_code_map: Dict[str, Dict[str, str]] = {}
										for row in branch_codes_data or []:
														if row and len(row) >= 3:
																		tag, code, region = row[0], row[1], row[2]
																		if tag:
																						branch_code_map[tag] = {"code": code or "", "region": region or ""}

										# ==================== 阶段4: 批量获取所有ROM数据（带运营商字段） ====================
										roms_sql = ("SELECT id, version, android, beta_date, recovery, fastboot, tag, code, "
																"ctelecom, cmobile, cunicom, aspatch FROM roms "
																"WHERE device = %s AND type = 'MIUI'" + window_clause +
																" ORDER BY id DESC")
										all_roms = DatabaseManager.execute(
														roms_sql, params=(source_device, *window_params), fetch_one=False)

										roms_by_tag: Dict[str, List[Tuple]] = {}
										for rom in all_roms or []:
														if len(rom) > 6:
																		tag = rom[6]
																		if tag:
																						roms_by_tag.setdefault(tag, []).append(rom)

										# ==================== 阶段5: 构建输出结构 ====================
										# V1 兼容字段 ismiui：0 表示该机型同时有 HyperOS，空值表示没有 HyperOS
										type_sql = "SELECT DISTINCT type FROM roms WHERE device = %s" + window_clause
										target_types = [
												row[0] for row in (
														DatabaseManager.execute(type_sql, params=(source_device, *window_params), fetch_one=False) or []
												) if row
										]

										device_struct: Dict[str, Any] = {
														"codename": device,
														"zh-cn": device_names.get("zh") or device_names.get("zh-cn") or device,
														"en-us": device_names.get("en") or device_names.get("en-us") or device,
														"ismiui": 0 if 'HyperOS' in target_types else "",
														"code": dev_code,
														"android": android_versions,
														"miui": miui_versions,
														"branches": []
										}

										# ==================== 阶段6: 处理每个分支 ====================
										processed_branches = 0
										total_roms = 0

										for branch in branches:
														btag = branch.get("btag")
														if not btag:
																		continue

														branch_info = branch_code_map.get(btag)
														if not branch_info or not branch_info.get("code"):
																		continue

														branch_code = branch_info["code"]

														# 共享 btag（如 INSO）下存在多条子分支（INXM / INFK），
														# 按设备 code 约定只保留匹配的那一条，避免重复输出。
														if btag in _get_shared_btags() and not _should_keep_sub_branch(branch, branch_code):
																		continue

														branch_roms = roms_by_tag.get(btag, [])
														if not branch_roms:
																		continue

														new_branch: Dict[str, Any] = {
																		"code": branch_code,
																		"btag": branch.get("branch", "F"),
																		"region": branch_info.get("region") or branch.get("region", ""),
																		"carrier": branch.get("carrier", []),
																		"branch": btag,
																		"tag": branch.get("tag", ""),
																		"zone": branch.get("zone", 1),
																		"show": branch.get("visibility", 1),
																		"ep": branch.get("ep", 0),
																		"zh-cn": branch.get("name_zh", ""),
																		"en-us": branch.get("name_en", ""),
																		"links": []
														}

														# 检查是否需要添加运营商字段到 links
														has_ctelecom = any(len(rom) > 8 and rom[8] for rom in branch_roms)
														has_cmobile = any(len(rom) > 9 and rom[9] for rom in branch_roms)
														has_cunicom = any(len(rom) > 10 and rom[10] for rom in branch_roms)

														# 修复原逻辑错误：使用Set追踪已添加的版本
														added_versions: Set[str] = set()

														for rom in branch_roms:
																		if len(rom) < 6:
																						continue

																		(rom_id, version, android, beta_date, recovery, fastboot,
														 tag, code, ctelecom, cmobile, cunicom, aspatch) = rom[:12] if len(rom) >= 12 else (*rom[:8], None, None, None, None)

																		version_str = str(version) if version is not None else ""
																		if not version_str or version_str in added_versions:
																						continue

																		# EP（企业版）ROM 不应出现在非 EP 分支
																		is_ep_rom = ".EP." in version_str or "_ep_" in (str(recovery) + str(fastboot))
																		is_ep_branch = branch.get("ep", 0) == 1
																		if is_ep_rom and not is_ep_branch:
																						continue

																		added_versions.add(version_str)

																		rom_meta: Dict[str, Any] = {
																						"miui": version_str,
																						"android": str(android) if android is not None else "",
																						"release": str(beta_date) if beta_date is not None else "",
																						"aspatch": str(aspatch) if aspatch is not None else "",
																						"recovery": str(recovery) if recovery is not None else "",
																						"fastboot": str(fastboot) if fastboot is not None else ""
																		}

																		# 添加运营商定制包（如果有）
																		if has_ctelecom and ctelecom:
																						rom_meta["ctelecom"] = str(ctelecom)
																		if has_cmobile and cmobile:
																						rom_meta["cmobile"] = str(cmobile)
																		if has_cunicom and cunicom:
																						rom_meta["cunicom"] = str(cunicom)

																		new_branch["links"].append(rom_meta)
																		total_roms += 1

														if new_branch["links"]:
																		device_struct["branches"].append(new_branch)
																		processed_branches += 1

										# ==================== 阶段7: 安全写入文件 ====================
										if processed_branches == 0:
												logger.info(f"设备 {device} 无 MIUI 分支数据，跳过生成 JSON")
												return None

										device_dir = _EXPORT_BASE / 'v1' / 'devices'
										device_dir.mkdir(parents=True, exist_ok=True)

										file_path = device_dir / f'{device}.json'
										temp_path = file_path.with_suffix('.tmp')

										try:
														with open(temp_path, 'w', encoding='utf-8') as f:
																		json.dump(device_struct, f, ensure_ascii=False, indent=2)

														temp_path.replace(file_path)		# 原子重命名

										except (IOError, OSError) as e:
														logger.error(f"文件写入失败 {file_path}: {e}")
														if temp_path.exists():
																		temp_path.unlink(missing_ok=True)
														raise IOError(f"无法写入设备文件 {file_path}: {e}")

										logger.info(f"成功导出设备 {device}: {processed_branches} 分支, {total_roms} ROMs")
										return device_struct

						except ValueError:
										raise
						except Exception as e:
										logger.error(f"导出设备 {device} 失败: {e}", exc_info=True)
										raise RuntimeError(f"导出设备 {device} 失败: {str(e)}") from e


def exportV2(device: str) -> Optional[Dict[str, Any]]:
		if device in unreleased:
				return None
		# 分代续售：导出代号可能对应数据库里的另一个代号，并带 ROM 发布日期窗口
		source_device, since, until = _resolve_export_device(device)
		window_clause, window_params = _rom_window_clause(since, until)

		# 检查是否为 HyperOS/STAN 设备（STAN = 现代原生安卓/AOSP）
		type_sql = "SELECT DISTINCT type FROM roms WHERE device = %s" + window_clause
		type_rows = DatabaseManager.execute(type_sql, params=(source_device, *window_params), fetch_one=False)
		device_types = [row[0] for row in (type_rows or []) if row]
		if not any(t in ('HyperOS', 'STAN') for t in device_types):
			return None
		else:
			logger = logging.getLogger(__name__)

			# 输入验证
			if not device or not isinstance(device, str):
					raise ValueError("设备代号必须是有效的非空字符串")

			# 清理输入，防止路径遍历
			device = device.strip().replace("/", "").replace("\\", "")
			device = DEVICE_NAME_ALIASES.get(device, device)
			source_device, since, until = _resolve_export_device(device)
			window_clause, window_params = _rom_window_clause(since, until)

			try:
					# ==================== 阶段1: 获取设备基础信息 ====================
					logger.info(f"开始导出设备数据(V2): {device}")

					# 分代设备按 launch_date 选中这一代的行
					row_clause, row_params = _device_row_clause(since, until)
					device_sql = "SELECT code, full_names, devtag, brands, full_brands FROM devices WHERE device = %s" + row_clause
					device_data = DatabaseManager.execute(device_sql, params=(source_device, *row_params), fetch_one=True)
					if not device_data:
							raise ValueError(f"设备 '{device}' 在数据库中不存在")

					device_row: Tuple[Any, ...] = tuple(device_data)
					device_code = device_row[0] if len(device_row) > 0 else ""
					name_json_str = device_row[1] if len(device_row) > 1 else '{}'
					dev_tag = device_row[2] if len(device_row) > 2 else '""'
					# brands: "\"REDMI, POCO\"" -> ["REDMI", "POCO"]
					raw_brand = device_row[3] if len(device_row) > 3 else ""
					device_brand = [b.strip().strip('"') for b in raw_brand.strip().strip('"').split(',')] if raw_brand else []
					# full_brands: "[\"REDMI\", \"POCO\"]" -> ["REDMI", "POCO"]
					raw_full_brand = device_row[4] if len(device_row) > 4 else ""
					try:
						device_full_brand = json.loads(raw_full_brand) if raw_full_brand else []
					except (json.JSONDecodeError, TypeError):
						device_full_brand = [b.strip().strip('"') for b in raw_full_brand.strip().strip('"').split(',')] if raw_full_brand else []

					# 解析设备名称
					try:
							device_names = json.loads(name_json_str) if isinstance(name_json_str, str) else {}
							if not isinstance(device_names, dict):
									device_names = {}
					except json.JSONDecodeError:
							device_names = {}

					# ==================== 阶段2: 获取支持的版本信息 ====================
					# 获取 Android 版本列表
					android_sql = (
							"SELECT DISTINCT android FROM roms WHERE device = %s" + window_clause +
							" ORDER BY CAST(SUBSTRING_INDEX(android, '.', 1) AS UNSIGNED) DESC, "
							"CAST(SUBSTRING_INDEX(SUBSTRING_INDEX(android, '.', 2), '.', -1) AS UNSIGNED) DESC"
					)
					android_rows = DatabaseManager.execute(
							android_sql, params=(source_device, *window_params), fetch_one=False)
					android_versions = [row[0] for row in android_rows if row] if android_rows else []

					# 获取 HyperOS/MIUI 大版本支持列表（如 OS1.0, OS2.0, V14.0）
					supports_sql = (
							"SELECT DISTINCT bigver FROM roms "
							"WHERE device = %s AND bigver IS NOT NULL" + window_clause +
							" ORDER BY bigver DESC"
					)
					supports_rows = DatabaseManager.execute(
							supports_sql, params=(source_device, *window_params), fetch_one=False)
					supports_versions = []
					for row in supports_rows or []:
							if row and row[0]:
									# 标准化为大版本格式
									bigver = normalize_bigver(row[0])
									if bigver and bigver not in supports_versions:
											supports_versions.append(bigver)

					# ==================== 阶段3: 获取分支代码映射 ====================
					branch_codes_sql = """
							SELECT tag, code, region, devtag
							FROM devices
							WHERE device = %s AND tag IS NOT NULL AND tag != ''
					"""
					branch_codes_data = DatabaseManager.execute(branch_codes_sql, params=(source_device,), fetch_one=False)

					branch_code_map: Dict[str, Dict[str, str]] = {}
					for row in branch_codes_data or []:
							if row and len(row) >= 3:
									tag, code, region = row[0], row[1], row[2]
									devtag = row[3] if len(row) > 3 else ""
									if tag:
											branch_code_map[tag] = {
													"code": code or "",
													"region": region or "",
													"devtag": devtag
											}

					# ==================== 阶段4: 批量获取所有ROM数据 ====================
					roms_sql = (
							"SELECT id, version, android, beta_date, recovery, fastboot, "
							"tag, code, ctelecom, cmobile, cunicom, aspatch FROM roms "
							"WHERE device = %s" + window_clause +
							" ORDER BY id DESC"
					)
					all_roms = DatabaseManager.execute(
							roms_sql, params=(source_device, *window_params), fetch_one=False)

					# 按 tag 分组 ROM
					roms_by_tag: Dict[str, List[Tuple]] = {}
					for rom in all_roms or []:
							if len(rom) > 6:
									tag = rom[6]
									if tag:
											roms_by_tag.setdefault(tag, []).append(rom)

					# ==================== 阶段5: 构建 V2 输出结构 ====================
					device_struct: Dict[str, Any] = {
							"device": device,
							"name": {
									"zh": device_names.get("zh") or device_names.get("zh-cn") or device,
									"en": device_names.get("en") or device_names.get("en-us") or device
							},
							"code": dev_tag,
							"brand": device_full_brand or "",
							"miui": "yes" if 'MIUI' in device_types else "no",	# V2: yes = 支持 MIUI，no = 只有 HyperOS
							"merged": "no",	# V2 新增字段，默认no
							"android": android_versions,
							"supports": supports_versions,	# V2 使用 supports 而非 miui
							"branches": []
					}

					# ==================== 阶段6: 处理每个分支 ====================
					for branch in branches:
							btag = branch.get("btag")
							if not btag:
									continue

							branch_info = branch_code_map.get(btag)
							if not branch_info or not branch_info.get("code"):
									continue

							branch_code = branch_info["code"]

							# 共享 btag（如 INSO）下存在多条子分支（INXM / INFK），
							# 按设备 code 约定只保留匹配的那一条，避免重复输出。
							if btag in _get_shared_btags() and not _should_keep_sub_branch(branch, branch_code):
									continue

							branch_roms = roms_by_tag.get(btag, [])
							if not branch_roms:
									continue

							# 构建 V2 风格的分支结构
							new_branch: Dict[str, Any] = {
									"branchCode": branch_code,	# V2: branchCode 而非 code
									"brand": device_brand or "",
									"device": {
											"zh": device_names.get("zh") or device_names.get("zh-cn") or device,
											"en": device_names.get("en") or device_names.get("en-us") or device
									},
									"idtag": btag,	# V2: idtag 对应 btag
									"tag": branch.get("tag", ""),
									"branchtag": branch.get("branch", "F"),	# V2: branchtag 对应 branch
									"name": {
											"zh": branch.get("name_zh", ""),
											"en": branch.get("name_en", "")
									},
									"table": ["os", "android", "release", "aspatch", "recovery", "fastboot"],	# V2 基础表头
									"show": str(branch.get("visibility", 1)),
									"carrier": branch.get("carrier", []),
									"region": branch_info.get("region") or branch.get("region", ""),
									"zone": str(branch.get("zone", 1)),
									"ep": str(branch.get("ep", 0)),
									"roms": {}	# V2: roms 字典而非 links 数组
							}

							# 检查是否需要添加运营商字段到 table（电信 / 移动 / 联通）
							has_ctelecom = any(len(rom) > 8 and rom[8] for rom in branch_roms)
							has_cmobile = any(len(rom) > 9 and rom[9] for rom in branch_roms)
							has_cunicom = any(len(rom) > 10 and rom[10] for rom in branch_roms)
							if has_ctelecom:
									new_branch["table"].append("ctelecom")
							if has_cmobile:
									new_branch["table"].append("cmobile")
							if has_cunicom:
									new_branch["table"].append("cunicom")

							# 处理每个 ROM，构建 V2 格式的 roms 字典
							for rom in branch_roms:
									if len(rom) < 7:
											continue

									(rom_id, version, android, beta_date, recovery,
								fastboot, tag, code, ctelecom, cmobile, cunicom, aspatch) = rom[:12]

									version_str = str(version) if version is not None else ""
									if not version_str:
											continue

									# EP（企业版）ROM 不应出现在非 EP 分支
									is_ep_rom = ".EP." in version_str or "_ep_" in (str(recovery) + str(fastboot))
									is_ep_branch = branch.get("ep", 0) == 1
									if is_ep_rom and not is_ep_branch:
											continue

									# V2: 版本号作为 key，值为详细信息对象
									rom_entry: Dict[str, Any] = {
											"os": version_str,	# V2: os 而非 miui
											"android": str(android) if android is not None else "",
											"release": str(beta_date) if beta_date is not None else "",
											"aspatch": str(aspatch) if aspatch is not None else "",
											"recovery": str(recovery) if recovery is not None else "",
											"fastboot": str(fastboot) if fastboot is not None else ""
									}

									# 严格按 table 生成：若分支表头含运营商字段，则每个 ROM 都携带该字段（无数据则为空）
									if has_ctelecom:
											rom_entry["ctelecom"] = str(ctelecom) if ctelecom else ""
									if has_cmobile:
											rom_entry["cmobile"] = str(cmobile) if cmobile else ""
									if has_cunicom:
											rom_entry["cunicom"] = str(cunicom) if cunicom else ""

									# 使用版本号作为 key 存入 roms 字典
									new_branch["roms"][version_str] = rom_entry

							if new_branch["roms"]:
									device_struct["branches"].append(new_branch)

					# ==================== 阶段7: 安全写入文件 ====================
					device_dir = _EXPORT_BASE / 'v2' / 'devices'
					device_dir.mkdir(parents=True, exist_ok=True)

					file_path = device_dir / f'{device}.json'
					temp_path = file_path.with_suffix('.tmp')

					try:
							with open(temp_path, 'w', encoding='utf-8') as f:
									json.dump(device_struct, f, ensure_ascii=False, indent=2)

							temp_path.replace(file_path)	# 原子重命名

					except (IOError, OSError) as e:
							logger.error(f"文件写入失败 {file_path}: {e}")
							if temp_path.exists():
									temp_path.unlink(missing_ok=True)
							raise IOError(f"无法写入设备文件 {file_path}: {e}")

					logger.info(f"成功导出设备 {device} (V2): {len(device_struct['branches'])} 分支")
					return device_struct

			except ValueError:
					raise
			except Exception as e:
					logger.error(f"导出设备 {device} 失败(V2): {e}", exc_info=True)
					raise RuntimeError(f"导出设备 {device} 失败(V2): {str(e)}") from e


def exportV3(device: str) -> Optional[Dict[str, Any]]:
		if device in unreleased:
				return None

		logger = logging.getLogger(__name__)

		# 输入验证
		if not device or not isinstance(device, str):
				raise ValueError("设备代号必须是有效的非空字符串")

		# 清理输入，防止路径遍历
		device = device.strip().replace("/", "").replace("\\", "")
		device = DEVICE_NAME_ALIASES.get(device, device)

		# 分代续售：导出代号可能对应数据库里的另一个代号，并带 ROM 发布日期窗口
		source_device, since, until = _resolve_export_device(device)
		window_clause, window_params = _rom_window_clause(since, until)

		try:
				# ==================== 阶段1: 批量获取设备基础信息 ====================
				logger.info(f"开始导出设备数据(V3): {device}")

				# 分代设备按 launch_date 选中这一代的行
				row_clause, row_params = _device_row_clause(since, until)
				device_sql = "SELECT code, full_names, devtag, brands, full_brands FROM devices WHERE device = %s" + row_clause
				device_data = DatabaseManager.execute(device_sql, params=(source_device, *row_params), fetch_one=True)

				if not device_data:
						raise ValueError(f"设备 '{device}' 在数据库中不存在")

				device_row: Tuple[Any, ...] = tuple(device_data)
				device_code = device_row[0] if len(device_row) > 0 else ""
				name_json_str = device_row[1] if len(device_row) > 1 else '{}'
				dev_tag = device_row[2] if len(device_row) > 2 else '""'
				# brands: "\"REDMI, POCO\"" -> ["REDMI", "POCO"]
				raw_brand = device_row[3] if len(device_row) > 3 else ""
				device_brand = [b.strip().strip('"') for b in raw_brand.strip().strip('"').split(',')] if raw_brand else []
				# full_brands: "[\"REDMI\", \"POCO\"]" -> ["REDMI", "POCO"]
				raw_full_brand = device_row[4] if len(device_row) > 4 else ""
				try:
					device_full_brand = json.loads(raw_full_brand) if raw_full_brand else []
				except (json.JSONDecodeError, TypeError):
					device_full_brand = [b.strip().strip('"') for b in raw_full_brand.strip().strip('"').split(',')] if raw_full_brand else []

				# 安全解析设备名称JSON（只解析一次，后续复用）
				try:
						device_names = json.loads(name_json_str) if isinstance(name_json_str, str) else {}
						if not isinstance(device_names, dict):
								device_names = {}
				except json.JSONDecodeError:
						device_names = {}

				# 预计算设备名称（避免重复计算）
				device_name_zh = device_names.get("zh") or device_names.get("zh-cn") or device
				device_name_en = device_names.get("en") or device_names.get("en-us") or device

				# ==================== 阶段2: 检查是否为 MIUI/HyperOS 设备 ====================
				type_sql = "SELECT DISTINCT type FROM roms WHERE device = %s" + window_clause
				types_result = DatabaseManager.execute(
						type_sql, params=(source_device, *window_params), fetch_one=False)
				device_types = [row[0] for row in types_result if row] if types_result else []

				has_miui = any(t in ('MIUI', 'HyperOS', 'STAN') for t in device_types)
				if not has_miui:
						return None

				# 当前机型可用的数据接口版本：v1 仅 MIUI 机型，v2 仅 HyperOS/STAN 机型，v3 全量
				supported_apis = []
				if 'MIUI' in device_types:
						supported_apis.append('v1')
				if any(t in ('HyperOS', 'STAN') for t in device_types):
						supported_apis.append('v2')
				supported_apis.append('v3')

				# ==================== 阶段3: 批量获取所有分支代码映射 ====================
				branch_codes_sql = """
						SELECT tag, code, region, devtag
						FROM devices
						WHERE device = %s AND tag IS NOT NULL AND tag != ''
				"""
				branch_codes_data = DatabaseManager.execute(branch_codes_sql, params=(source_device,), fetch_one=False)

				branch_code_map: Dict[str, Dict[str, str]] = {}
				for row in branch_codes_data or []:
						if row and len(row) >= 3:
								tag, code, region = row[0], row[1], row[2]
								devtag_val = row[3] if len(row) > 3 else ""
								if tag:
										branch_code_map[tag] = {
												"code": code or "",
												"region": region or "",
												"devtag": devtag_val
										}

				# ==================== 阶段4: 批量获取所有 ROM 数据（带运营商字段）====================
				# 更新日志：roms 只保留一列语言中性的 logs（[[模块ID,[条目ID,...],语言掩码],...]），
				# 各语言原文在 logs 表按列存放，导出时由 LogStore.build_localized 还原
				roms_sql = (
						"SELECT id, version, android, beta_date, recovery, fastboot, "
						"tag, code, type, bigver, ctelecom, cmobile, cunicom, aspatch, "
						"logs, region FROM roms "
						"WHERE device = %s" + window_clause +
						" ORDER BY id DESC"
				)
				all_roms = DatabaseManager.execute(
						roms_sql, params=(source_device, *window_params), fetch_one=False)

				# 按 tag 分组 ROM（使用字典setdefault，效率更高）
				roms_by_tag: Dict[str, List[Tuple]] = {}
				for rom in all_roms or []:
						if len(rom) > 6:
								tag = rom[6]
								if tag:
										if tag not in roms_by_tag:
												roms_by_tag[tag] = []
										roms_by_tag[tag].append(rom)

				# ==================== 阶段4.5: 从 ROM 数据中收集版本统计 ====================
				# 收集 android 版本列表（归一化到 major.minor）
				android_set: Set[str] = set()
				for rom in all_roms or []:
						if len(rom) > 2 and rom[2]:
								parts = str(rom[2]).split('.')
								android_set.add('.'.join(parts[:2]))
				android_versions = sorted(
						android_set,
						key=lambda x: tuple(
								int(p) if p.isdigit() else 0
								for p in x.split('.')[:2]
						),
						reverse=True
				)

				# 收集 UI/OS 大版本支持列表（从 index 9=bigver 字段）
				bigver_set: Set[str] = set()
				for rom in all_roms or []:
						if len(rom) > 9 and rom[9]:
								bigver_set.add(str(rom[9]))
				# 收集并标准化大版本（去重），统一按「OS 优先 + 数字段降序」排序，
				# 避免字符串排序把 V9 误排在 V12.5 / V12 之前。
				supports_set: Set[str] = set()
				for bigver in bigver_set:
						normalized = normalize_bigver(bigver)
						if normalized:
								supports_set.add(normalized)
				supports_versions = sorted(supports_set, key=cmp_to_key(_compare_bigver))

				# ==================== 阶段5: 构建 V3 输出结构 ====================
				device_struct: Dict[str, Any] = {
						"device": device,
						"codename": source_device,	# 展示用真实代号（分代续售时 device 是区分用的导出键）
						"name": {
								"zh": device_name_zh,
								"en": device_name_en
						},
						"code": dev_tag,
						"brand": device_full_brand or "",
						"series": [dict(s) for s in (
								load_series_data().get("device_series", {}).get(device)
								or load_series_data().get("device_series", {}).get(source_device, []))],
						"android": android_versions,
						"supports": supports_versions,
						"apis": supported_apis,
						"branches": []
				}

				# ==================== 阶段6: 处理每个分支（添加 device 字段）====================
				rom_logs: Dict[str, Dict[str, Any]] = {}  # key: "{region}/{version}" -> {logs_zh, logs_en, logs_ja, ...}
				for branch in branches:
						btag = branch.get("btag")
						if not btag:
								continue

						branch_info = branch_code_map.get(btag)
						if not branch_info or not branch_info.get("code"):
								continue

						branch_code = branch_info["code"]

						# 共享 btag（如 INSO）下存在多条子分支（INXM / INFK），
						# 按设备 code 约定只保留匹配的那一条，避免重复输出。
						if btag in _get_shared_btags() and not _should_keep_sub_branch(branch, branch_code):
								continue

						branch_roms = roms_by_tag.get(btag, [])
						if not branch_roms:
								continue

						# 使用 devices 表中的 code 字段作为分支 ID
						branch_id = branch_code

						# V3 风格的分支结构（添加 device 字段）
						new_branch: Dict[str, Any] = {
								"id": branch_id,
								"brand": device_brand,
								"device": {
										"zh": device_name_zh,
										"en": device_name_en
								},
								"name": {
										"zh": branch.get("name_zh", ""),
										"en": branch.get("name_en", "")
								},
								"region": branch_info.get("region") or branch.get("region", ""),
								"carrier": branch.get("carrier", []),
								"tags": {
										"branch": btag,
										"tag": branch.get("tag", ""),
										"branchtag": branch.get("branch", "F"),
										"btag": branch.get("branch", "F")
								},
								"zone": str(branch.get("zone", 1)),
								"show": str(branch.get("visibility", 1)),
								"ep": str(branch.get("ep", 0)),
								"roms": []
						}

						# 检查该分支是否有运营商定制包（使用any提前计算，避免重复检查）
						has_ctelecom = has_cmobile = has_cunicom = False
						for rom in branch_roms:
								if len(rom) > 10 and rom[10]:
										has_ctelecom = True
								if len(rom) > 11 and rom[11]:
										has_cmobile = True
								if len(rom) > 12 and rom[12]:
										has_cunicom = True
								if has_ctelecom and has_cmobile and has_cunicom:
										break

						# 处理每个 ROM，构建 roms 数组（使用 Set 去重）
						added_versions: Set[str] = set()

						for rom in branch_roms:
								if len(rom) < 7:
										continue

								# 安全解包（处理不同长度的rom数据）
								rom_id = rom[0]
								version = rom[1]
								android = rom[2]
								beta_date = rom[3]
								recovery = rom[4]
								fastboot = rom[5]
								tag = rom[6] if len(rom) > 6 else None
								code = rom[7] if len(rom) > 7 else None
								rom_type = rom[8] if len(rom) > 8 else None
								bigver = rom[9] if len(rom) > 9 else None
								ctelecom = rom[10] if len(rom) > 10 else None
								cmobile = rom[11] if len(rom) > 11 else None
								cunicom = rom[12] if len(rom) > 12 else None
								aspatch = rom[13] if len(rom) > 13 else None
								logs_map = parse_rom_logs(rom, 14)

								version_str = str(version) if version is not None else ""
								if not version_str or version_str in added_versions:
										continue

								# EP（企业版）ROM 不应出现在非 EP 分支
								is_ep_rom = ".EP." in version_str or "_ep_" in (str(recovery) + str(fastboot))
								is_ep_branch = branch.get("ep", 0) == 1
								if is_ep_rom and not is_ep_branch:
										continue

								added_versions.add(version_str)

								# 构建 roms 条目（与 V1 links 结构一致）
								roms_entry: Dict[str, Any] = {
										"miui": version_str,
										"os": normalize_bigver(bigver),
										"bigver": str(bigver) if bigver is not None else "",
										"android": str(android) if android is not None else "",
										"release": str(beta_date) if beta_date is not None else "",
										"aspatch": str(aspatch) if aspatch is not None else "",
										"recovery": str(recovery) if recovery is not None else "",
										"fastboot": str(fastboot) if fastboot is not None else ""
								}

								# 严格按分支列集生成：若分支含某运营商定制包，则每个 ROM 都携带该字段（无数据则为空）
								if has_ctelecom:
										roms_entry["ctelecom"] = str(ctelecom) if ctelecom else ""
								if has_cmobile:
										roms_entry["cmobile"] = str(cmobile) if cmobile else ""
								if has_cunicom:
										roms_entry["cunicom"] = str(cunicom) if cunicom else ""

								new_branch["roms"].append(roms_entry)

								# 收集日志数据（按 分支 region/version 去重）
								# Android One/Go 等机型（如 blue）roms.region 常缺失或存为 "None"，
								# 而前端始终按分支 region 读取日志，故以分支 region 为准并容忍缺失值。
								branch_region = new_branch["region"] or ""
								if logs_map and version_str:
										log_key = f"{branch_region}/{version_str}" if branch_region else version_str
										if log_key not in rom_logs:
												rom_logs[log_key] = build_log_entry(logs_map)

						# 按版本号（降序）为主、发布日期为辅助排序
						new_branch["roms"].sort(key=cmp_to_key(_compare_roms))

						if new_branch["roms"]:
								device_struct["branches"].append(new_branch)

				# ==================== 阶段7: 安全写入文件 ====================
				device_dir = _EXPORT_BASE / 'v3' / 'devices'
				device_dir.mkdir(parents=True, exist_ok=True)

				file_path = device_dir / f'{device}.json'
				temp_path = file_path.with_suffix('.tmp')

				try:
						with open(temp_path, 'w', encoding='utf-8') as f:
								json.dump(device_struct, f, ensure_ascii=False, indent=2)

						temp_path.replace(file_path)

				except (IOError, OSError) as e:
						logger.error(f"文件写入失败 {file_path}: {e}")
						if temp_path.exists():
								temp_path.unlink(missing_ok=True)
						raise IOError(f"无法写入设备文件 {file_path}: {e}")

				# ==================== 阶段8: 导出日志到独立文件 ====================
				if rom_logs:
						logs_base = _EXPORT_BASE / 'v3' / 'logs' / device
						logs_saved = 0
						for log_key, log_data in rom_logs.items():
								if '/' in log_key:
										# 有 region: logs/device/region/version.json
										log_region, log_version = log_key.split('/', 1)
										log_dir = logs_base / log_region
								else:
										# 无 region: logs/device/version.json
										log_version = log_key
										log_dir = logs_base
								log_dir.mkdir(parents=True, exist_ok=True)
								log_file = log_dir / f'{log_version}.json'
								try:
										with open(log_file, 'w', encoding='utf-8') as f:
												json.dump(log_data, f, ensure_ascii=False, indent=2)
										logs_saved += 1
								except (IOError, OSError) as e:
										logger.warning(f"日志文件写入失败 {log_file}: {e}")
						logger.info(f"  日志导出: {logs_saved}/{len(rom_logs)} 条")

				logger.info(f"成功导出设备 {device} (V3): {len(device_struct['branches'])} 分支")
				return device_struct

		except ValueError:
				raise
		except Exception as e:
				logger.error(f"导出设备 {device} 失败(V3): {e}", exc_info=True)
				raise RuntimeError(f"导出设备 {device} 失败(V3): {str(e)}") from e

# ==================== XMS（SOTA 系统应用更新）导出 ====================

def _xms_device_names() -> Dict[str, Dict[str, str]]:
		"""设备代号 -> {zh, en} 名称（每台设备取代表行：优先 tag='CnOO'，否则最小 id）"""
		names: Dict[str, Dict[str, str]] = {}
		# 代表行优先「CnOO 且有名称」的行：部分设备有多条同名分支行，其中一条可能没填名称
		rows = DatabaseManager.query_all(
				"SELECT d.`device`, d.`full_names`, d.`names` FROM `devices` d "
				"JOIN (SELECT `device`, COALESCE("
				"        MAX(CASE WHEN `tag` = 'CnOO' AND `full_names` IS NOT NULL AND `full_names` <> '' THEN `id` END),"
				"        MAX(CASE WHEN `full_names` IS NOT NULL AND `full_names` <> '' THEN `id` END),"
				"        MAX(CASE WHEN `tag` = 'CnOO' THEN `id` END), MIN(`id`)) AS ref_id "
				"      FROM `devices` GROUP BY `device`) ref "
				"  ON ref.`device` = d.`device` AND ref.ref_id = d.`id`"
		)
		for device, full_names, names_raw in rows or []:
				label = {'zh': '', 'en': ''}
				for raw in (full_names, names_raw):
						if not raw:
								continue
						try:
								parsed = json.loads(raw)
						except (json.JSONDecodeError, TypeError):
								continue
						if isinstance(parsed, dict):
								label['zh'] = label['zh'] or str(parsed.get('zh') or '')
								label['en'] = label['en'] or str(parsed.get('en') or '')
				names[str(device)] = label
		return names


_XMS_TYPE_RANK = {'phone': 0, 'pad': 1, 'fold': 2, 'universal': 3, '': 4}


def _xms_pkg_type(file_name: Any) -> str:
		"""从 APK 文件名里的 phone / pad / tablet / fold / universal 判断安装包类型

		返回 'phone' / 'pad' / 'fold' / 'universal'，判断不出时返回 ''。
		"""
		name = str(file_name or '').lower()
		if not name:
				return ''
		for key in ('fold', 'pad', 'tablet', 'phone'):
				if re.search(r'(?<![a-z])' + key + r'(?![a-z])', name):
						return 'pad' if key == 'tablet' else key
		if 'universal' in name:
				return 'universal'
		return ''


def _xms_meta_from_row(full_names: Any, full_brands: Any, brands: Any) -> Dict[str, Any]:
		"""devices 行 -> {label: {zh, en}, brands: [...], tablet: bool}"""
		label = {'zh': '', 'en': ''}
		text = ''
		if full_names:
				try:
						parsed = json.loads(full_names)
				except (json.JSONDecodeError, TypeError):
						parsed = None
				if isinstance(parsed, dict):
						label = {'zh': str(parsed.get('zh') or ''), 'en': str(parsed.get('en') or '')}
						text = f"{label['zh']} {label['en']}"
		values: List[Any] = []
		if full_brands:
				try:
						values = json.loads(full_brands)
				except (json.JSONDecodeError, TypeError):
						values = [full_brands]
		if not values and brands:
				values = [part.strip().strip('"') for part in str(brands).split(',')]
		return {
				'label': label,
				'brands': sorted({str(value).strip().lower() for value in values if str(value).strip()}),
				'tablet': ('平板' in text) or ('pad' in text.lower()),
		}


def _xms_device_meta() -> Dict[str, Dict[str, Any]]:
		"""设备代号 -> {brands: [xiaomi/redmi/poco…], tablet: bool}

		品牌取 devices.full_brands（其次 brands），平板按代表行名称里的 Pad / 平板 判断。
		"""
		meta: Dict[str, Dict[str, Any]] = {}
		rows = DatabaseManager.query_all(
				"SELECT d.`device`, d.`full_brands`, d.`brands`, d.`full_names` FROM `devices` d "
				"JOIN (SELECT `device`, COALESCE("
				"        MAX(CASE WHEN `tag` = 'CnOO' AND `full_brands` IS NOT NULL AND `full_brands` <> '' THEN `id` END),"
				"        MAX(CASE WHEN `full_brands` IS NOT NULL AND `full_brands` <> '' THEN `id` END),"
				"        MAX(CASE WHEN `tag` = 'CnOO' THEN `id` END), MIN(`id`)) AS ref_id "
				"      FROM `devices` GROUP BY `device`) ref "
				"  ON ref.`device` = d.`device` AND ref.ref_id = d.`id`"
		)
		for device, full_brands, brands, full_names in rows or []:
				parsed = _xms_meta_from_row(full_names, full_brands, brands)
				meta[str(device)] = {'brands': parsed['brands'], 'tablet': parsed['tablet']}
		return meta


def _xms_device_export_meta(export_device: str) -> Optional[Dict[str, Any]]:
		"""分代续售设备：按导出代号（launch_date 窗口）取 devices 行，返回名称 / 品牌 / 平板标记"""
		if export_device not in DEVICE_SPLITS and not any(
						str(conf.get('device')) == export_device for conf in DEVICE_SPLITS.values()):
				return None
		source_device, since, until = _resolve_export_device(export_device)
		row_clause, row_params = _device_row_clause(since, until)
		row = DatabaseManager.execute(
				"SELECT `full_names`, `full_brands`, `brands` FROM `devices` WHERE `device` = %s" + row_clause,
				params=(source_device, *row_params), fetch_one=True)
		if not row:
				return None
		values = list(row) + [None, None, None]
		return _xms_meta_from_row(values[0], values[1], values[2])


def _xms_label(pair: Any) -> Dict[str, str]:
		"""{zh, en} 名称：两边互为兜底，空值统一成空串"""
		if isinstance(pair, dict):
				zh = str(pair.get('zh') or '')
				en = str(pair.get('en') or '')
				if zh or en:
						return {'zh': zh or en, 'en': en or zh}
		return {'zh': '', 'en': ''}


def _xms_os(version: Any) -> str:
		"""XMS 版本号首字母 → 对应系统大版本：C11 → OS3、D1 → OS4（接口约定）"""
		text = str(version or '').strip()
		if not text or not text[0].isalpha():
				return ''
		major = ord(text[0].upper()) - ord('A') + 1
		return f'OS{major}' if major >= 1 else ''


def _xms_name_key(pair: Any) -> str:
		"""设备 / 应用名排序键：取中文或英文名，忽略大小写"""
		if isinstance(pair, dict):
				return str(pair.get('zh') or pair.get('en') or '').casefold()
		return ''


def _xms_i18n(value: Any) -> Dict[str, str]:
		"""多语言字典（names 列 / 名称对象）-> 去掉空值后的 {语言: 文本}"""
		if isinstance(value, str):
				try:
						value = json.loads(value)
				except (json.JSONDecodeError, TypeError):
						return {}
		if not isinstance(value, dict):
				return {}
		return {str(key): str(text).strip() for key, text in value.items()
						if str(text or '').strip()}


def _xms_name(value: Any, zh: Any = '', en: Any = '') -> Dict[str, str]:
		"""应用名：优先 names 列的多语言字典，缺 zh / en 时用列值兜底"""
		names = _xms_i18n(value)
		zh = names.get('zh') or str(zh or '').strip()
		en = names.get('en') or str(en or '').strip()
		zh = zh or en
		en = en or zh
		if zh:
				names.setdefault('zh', zh)
		if en:
				names.setdefault('en', en)
		return names


def _xms_logs(value: Any) -> List[Dict[str, str]]:
		"""xms_app.logs（JSON 数组字符串）-> [{zh, en, ja, ...}, ...]（保留全部语种）"""
		if not value:
				return []
		if isinstance(value, str):
				try:
						value = json.loads(value)
				except (json.JSONDecodeError, TypeError):
						return []
		if not isinstance(value, list):
				return []
		items: List[Dict[str, str]] = []
		for entry in value:
				if not isinstance(entry, dict):
						continue
				item = _xms_i18n(entry)
				if item:
						items.append(item)
		return items


def _xms_extras(value: Any) -> List[Dict[str, Any]]:
		"""xms.changelog（没有包名的日志模块）-> [{name, logs}, ...]"""
		if isinstance(value, str):
				try:
						value = json.loads(value)
				except (json.JSONDecodeError, TypeError):
						return []
		if not isinstance(value, list):
				return []
		extras: List[Dict[str, Any]] = []
		for item in value:
				if not isinstance(item, dict):
						continue
				name = _xms_i18n(item.get('name'))
				if not name:
						continue
				extras.append({'name': name, 'logs': _xms_logs(item.get('logs'))})
		return extras


def _xms_date(value: Any) -> str:
		"""日期列 -> YYYY-MM-DD 文本"""
		return '' if value is None else str(value)[:10]


def _xms_date_key(value: str) -> int:
		"""排序用：日期越新值越小（空日期排最后）"""
		if not value:
				return 0
		try:
				return -int(value.replace('-', ''))
		except ValueError:
				return 0


def _xms_version_key(value: Any) -> int:
		"""应用版本号（纯数字 versionCode）转整数排序；非数字按 0"""
		try:
				return -int(str(value))
		except (TypeError, ValueError):
				return 0


def _xms_rom_key(value: Any) -> List[int]:
		"""系统版本号排序键：取数字段取负，列表比较即可实现降序（OS3.0.305 > OS3.0.304）"""
		parts = re.findall(r'\d+', str(value or ''))[:4]
		nums = [int(part) for part in parts] + [0] * (4 - len(parts))
		return [-num for num in nums]


def export_xms() -> Dict[str, Any]:
		"""导出 XMS（SOTA 系统应用更新）到 data/api/v3/xms/

		产物：
		  v3/xms/index.json                 索引：统计、XMS 版本、机型（最近一次推送）、应用（包名索引）
		  v3/xms/apps/<包名>.json            单个应用的推送记录：按「XMS 版本 + 应用版本」去重，
		                                    groups[] 每个版本只存一份 APK / 日志，devices[] 只带系统版本
		  v3/xms/devices/<机型>.json         单台机型的 XMS 推送：按 XMS 版本合并，
		                                    romVersions 列出对应系统版本，应用清单只存一份

		APK 的签名下载地址带时效性，不写进静态 JSON：页面下载时由站点服务端
		（app/web/server/api/xms/download.post.ts）实时向小米接口换取，与 ROM 高速下载同一策略。
		"""
		logger = logging.getLogger(__name__)
		base = _EXPORT_BASE / 'v3' / 'xms'
		apps_dir = base / 'apps'
		devices_dir = base / 'devices'
		apps_dir.mkdir(parents=True, exist_ok=True)
		devices_dir.mkdir(parents=True, exist_ok=True)

		def _write(path: Path, payload: Any) -> None:
				temp_path = path.with_suffix('.tmp')
				try:
						with open(temp_path, 'w', encoding='utf-8') as f:
								json.dump(payload, f, ensure_ascii=False, indent=2)
						temp_path.replace(path)
				except (IOError, OSError) as e:
						logger.error(f"XMS 文件写入失败 {path}: {e}")
						temp_path.unlink(missing_ok=True)
						raise IOError(f"无法写入 XMS 文件 {path}: {e}") from e

		name_map = _xms_device_names()
		device_meta = _xms_device_meta()

		# 分代续售：同一代号被多代机型复用，名称 / 品牌按 launch_date 分代取，
		# 推送按对应 ROM 的发布日期归类到各自的导出代号
		for export_device in [*DEVICE_SPLITS.keys(),
											*{str(conf.get('device')) for conf in DEVICE_SPLITS.values()}]:
				extra = _xms_device_export_meta(export_device)
				if not extra:
						continue
				name_map[export_device] = extra['label']
				device_meta[export_device] = {'brands': extra['brands'], 'tablet': extra['tablet']}

		push_rows = DatabaseManager.query_all(
				"SELECT x.`id`, x.`device`, x.`code`, x.`region`, x.`zone`, x.`android`, x.`version`, "
				"       x.`rom_version`, x.`pkg_cnt`, x.`prio`, x.`notice`, x.`changelog`, x.`is_latest`, "
				"       x.`push_date`, r.`release_date` "
				"FROM `xms` x LEFT JOIN `roms` r ON r.`id` = x.`rom_id` "
				"ORDER BY x.`push_date` DESC, x.`id` DESC"
		)
		app_rows = DatabaseManager.query_all(
				"SELECT a.`xms_id`, a.`pkg`, r.`name`, r.`name_en`, r.`names`, r.`pkg_ver`, r.`apk_name`, r.`file_name`, "
				"       r.`size`, r.`md5`, r.`sha256`, r.`logs`, r.`release_date` "
				"FROM `xms_app` a JOIN `xms_app_release` r ON r.`id` = a.`release_id` "
				"ORDER BY a.`xms_id`, a.`id`"
		)

		apps_by_xms: Dict[int, List[tuple]] = {}
		for row in app_rows or []:
				apps_by_xms.setdefault(int(row[0]), []).append(row)

		pushes: List[Dict[str, Any]] = []
		app_names: Dict[str, Dict[str, str]] = {}
		for row in push_rows or []:
				(xms_id, device, code, region, zone, android, version, rom_version,
				 pkg_cnt, prio, notice, changelog, is_latest, push_date, release_date) = row
				device = '' if device is None else str(device)
				# 分代续售：同一代号先后属于多代机型时，按对应 ROM 的发布日期归到各自导出代号
				export_device = _split_export_key(device, _xms_date(release_date) or _xms_date(push_date))

				apps: List[Dict[str, Any]] = []
				for app in apps_by_xms.get(int(xms_id), []):
						(_, pkg, name, name_en, names, pkg_ver, apk_name, file_name,
						 size, md5, sha256, logs, release_date) = app
						pkg = '' if pkg is None else str(pkg)
						apk_name = '' if apk_name is None else str(apk_name)
						app_name = _xms_name(names, name, name_en)
						if not app_name:
								app_name = _xms_name(None, apk_name, apk_name)
						apps.append({
								'pkg': pkg,
								'name': app_name,
								'apkName': apk_name,
								'version': '' if pkg_ver is None else str(pkg_ver),
								'file': '' if file_name is None else str(file_name),
								'releaseDate': _xms_date(release_date),
								'type': _xms_pkg_type(file_name),
								'size': int(size) if size else 0,
								'md5': '' if md5 is None else str(md5),
								'sha256': '' if sha256 is None else str(sha256),
								'logs': _xms_logs(logs),
						})
						if pkg and app_name:
								known = app_names.setdefault(pkg, {})
								for key, text in app_name.items():
										known.setdefault(key, text)

				pushes.append({
						'device': export_device,
						'name': _xms_label(name_map.get(export_device)),
						'code': '' if code is None else str(code),
						'region': '' if region is None else str(region),
						'zone': int(zone) if zone is not None else None,
						'android': '' if android is None else str(android),
						'version': '' if version is None else str(version),
						'os': _xms_os(version),
						'romVersion': '' if rom_version is None else str(rom_version),
						'romRelease': _xms_date(release_date),
						'pushDate': _xms_date(push_date),
						'isLatest': bool(is_latest),
						'pkgCnt': int(pkg_cnt) if pkg_cnt else 0,
						'prio': int(prio) if prio else 0,
						'notice': '' if notice is None else str(notice),
						'extra': _xms_extras(changelog),
						'apps': apps,
				})

		# ---- 按机型归组 ----
		# 同一机型对多个系统版本都抓到同一份 XMS（如 C11 推在 302/303/304 上）时，
		# 按 XMS 版本合并成一条：romVersions 列出对应系统版本，apps / 日志只保留一份。
		by_device: Dict[str, List[Dict[str, Any]]] = {}
		for push in pushes:
				by_device.setdefault(push['device'], []).append(push)

		# 分代续售：旧机型不会因新机型发布而停更，分代键下的推送同时挂到源代号下
		# （源代号没有推送时不要写入空列表，否则后面取 device_pushes[0] 会越界）
		for split_key, conf in DEVICE_SPLITS.items():
				base_device = str(conf.get('device') or '')
				if not base_device:
						continue
				extra_pushes = [push for push in pushes if push['device'] == split_key]
				if extra_pushes:
						by_device.setdefault(base_device, []).extend(extra_pushes)

		def _push_key(push: Dict[str, Any]):
				return (0 if push['isLatest'] else 1, _xms_date_key(push['pushDate']),
						_xms_rom_key(push.get('romVersion') or ''))

		device_docs: Dict[str, Dict[str, Any]] = {}
		for device, device_pushes in by_device.items():
				device_pushes.sort(key=_push_key)
				merged: Dict[str, Dict[str, Any]] = {}
				for push in device_pushes:
						group = merged.get(push['version'])
						if group is None:
								merged[push['version']] = {
										'version': push['version'],
										'os': push['os'],
										'android': push['android'],
										'pushDate': push['pushDate'],
										'isLatest': push['isLatest'],
										'pkgCnt': push['pkgCnt'],
										'prio': push['prio'],
										'notice': push['notice'],
										'extra': push['extra'],
										'apps': push['apps'],
										'romVersions': [push['romVersion']] if push['romVersion'] else [],
								}
								continue
						if push['romVersion'] and push['romVersion'] not in group['romVersions']:
								group['romVersions'].append(push['romVersion'])
						group['isLatest'] = group['isLatest'] or push['isLatest']
						if push['pushDate'] and push['pushDate'] < group['pushDate']:
								group['pushDate'] = push['pushDate']
						# 同一 XMS 版本的应用清单一致；缺失时用更完整的一份补齐
						if len(push['apps']) > len(group['apps']):
								group['apps'] = push['apps']
								group['pkgCnt'] = push['pkgCnt']
						if not group['notice'] and push['notice']:
								group['notice'] = push['notice']
						if not group['extra'] and push['extra']:
								group['extra'] = push['extra']
				versions = list(merged.values())
				for group in versions:
						group['romVersions'].sort(key=_xms_rom_key)
				versions.sort(key=lambda item: (0 if item['isLatest'] else 1,
																	_xms_date_key(item['pushDate'])))
				device_docs[device] = {
						'device': device,
						'codename': _resolve_export_device(device)[0],
						'name': _xms_label(name_map.get(device)),
						'code': device_pushes[0]['code'],
						'region': device_pushes[0]['region'],
						'pushes': versions,
				}

		# ---- 按包名归组 ----
		# 同一（XMS 版本 + 应用版本）只存一份安装包 / 日志，
		# 设备列表里只记录各自对应的系统版本，避免每个机型重复写一遍相同内容。
		by_app: Dict[str, Dict[str, Dict[str, Any]]] = {}
		for push in pushes:
				for app in push['apps']:
						if not app['pkg']:
								continue
						groups = by_app.setdefault(app['pkg'], {})
						pkg_type = app.get('type') or ''
						key = f"{push['version']}|{app['version']}|{pkg_type}"
						group = groups.get(key)
						if group is None:
								group = {
										'version': push['version'],
										'os': push['os'],
										'appVersion': app['version'],
										'type': pkg_type,
										'pushDate': push['pushDate'],
										'isLatest': False,
										'apkName': app['apkName'],
										'file': app['file'],
										'releaseDate': app['releaseDate'],
										'size': app['size'],
										'md5': app['md5'],
										'sha256': app['sha256'],
										'logs': app['logs'],
										'recordCount': 0,
										'devices': {},
								}
								groups[key] = group
						group['recordCount'] += 1
						if push['isLatest']:
								group['isLatest'] = True
						if push['pushDate'] and push['pushDate'] < group['pushDate']:
								group['pushDate'] = push['pushDate']
						# 同一版本应当一致；个别推送缺字段时用更完整的一份补齐
						if not group['file'] and app['file']:
								group['apkName'] = app['apkName']
								group['file'] = app['file']
								group['size'] = app['size']
								group['md5'] = app['md5']
								group['sha256'] = app['sha256']
						if not group['releaseDate'] and app['releaseDate']:
								group['releaseDate'] = app['releaseDate']
						if not group['logs'] and app['logs']:
								group['logs'] = app['logs']
						dev = group['devices'].get(push['device'])
						if dev is None:
								dev = {
										'device': push['device'],
										'codename': _resolve_export_device(push['device'])[0],
										'name': push['name'],
										'code': push['code'],
										'region': push['region'],
										'zone': push['zone'],
										'android': push['android'],
										'pushDate': push['pushDate'],
										'isLatest': False,
										'romVersions': [],
								}
								group['devices'][push['device']] = dev
						if push['romVersion'] and push['romVersion'] not in dev['romVersions']:
								dev['romVersions'].append(push['romVersion'])
						if push['isLatest']:
								dev['isLatest'] = True
						if push['pushDate'] and push['pushDate'] < dev['pushDate']:
								dev['pushDate'] = push['pushDate']

		app_docs: Dict[str, Dict[str, Any]] = {}
		for pkg, group_map in by_app.items():
				groups = list(group_map.values())
				if not groups:
						continue
				for group in groups:
						devices = list(group['devices'].values())
						for device in devices:
								device['romVersions'].sort(key=_xms_rom_key)
						devices.sort(key=lambda item: (0 if item['isLatest'] else 1,
																_xms_name_key(item.get('name')), item['device']))
						group['devices'] = devices
				groups.sort(key=lambda item: (0 if item['isLatest'] else 1,
															_xms_date_key(item['pushDate']),
															_xms_version_key(item['appVersion']),
															_XMS_TYPE_RANK.get(item.get('type') or '', 4)))

				first = groups[0]
				# 显示名：有日志模块名就用模块名（多语言），否则用安装包名称，最后回落到包名
				app_name = _xms_name(app_names.get(pkg))
				if not app_name:
						app_name = _xms_name(None, first['apkName'], first['apkName'])
				if not app_name.get('zh'):
						app_name['zh'] = pkg
				if not app_name.get('en'):
						app_name['en'] = app_name['zh']

				devices_summary: List[Dict[str, Any]] = []
				seen = set()
				os_values = set()
				region_values = set()
				brand_values = set()
				is_tablet = False
				for group in groups:
						if group['os']:
								os_values.add(group['os'])
						for device in group['devices']:
								if device['device'] not in seen:
										seen.add(device['device'])
										devices_summary.append({'device': device['device'], 'name': device['name']})
								if device['region']:
										region_values.add(device['region'])
								meta = device_meta.get(device['device']) or {}
								brand_values.update(meta.get('brands') or [])
								label = device.get('name') or {}
								text = f"{label.get('zh') or ''} {label.get('en') or ''}"
								if meta.get('tablet') or '平板' in text or 'pad' in text.lower():
										is_tablet = True

				app_docs[pkg] = {
						'pkg': pkg,
						'name': app_name,
						'apkName': first['apkName'],
						'releaseDate': first.get('releaseDate') or '',
						'latestVersion': first['appVersion'],
						'recordCount': sum(group['recordCount'] for group in groups),
						'deviceCount': len(devices_summary),
						# 筛选用的维度（索引里也带一份）
						'os': sorted(os_values),
						'regions': sorted(region_values),
						'brands': sorted(brand_values),
						'tablet': is_tablet,
						'types': sorted({group['type'] for group in groups if group.get('type')}),

						# 设备清单已按版本分组在 groups[].devices 里，不再重复一份
						'groups': groups,
				}

		# ---- 写文件（并清理已不存在的机型 / 应用，避免接口残留旧数据）----
		for device, doc in device_docs.items():
				if not device or '/' in device or '..' in device:
						continue
				_write(devices_dir / f'{device}.json', doc)
		for pkg, doc in app_docs.items():
				if not pkg or '/' in pkg or '..' in pkg:
						continue
				_write(apps_dir / f'{pkg}.json', doc)
		for path in devices_dir.glob('*.json'):
				if path.stem not in device_docs:
						path.unlink(missing_ok=True)
		for path in apps_dir.glob('*.json'):
				if path.stem not in app_docs:
						path.unlink(missing_ok=True)

		# ---- 索引 ----
		version_stats: Dict[str, Dict[str, Any]] = {}
		for push in pushes:
				stats = version_stats.setdefault(push['version'], {
						'version': push['version'],
						'pushDate': '',
						'devices': set(),
						'apps': set(),
				})
				if push['pushDate'] and (not stats['pushDate'] or push['pushDate'] < stats['pushDate']):
						stats['pushDate'] = push['pushDate']
				stats['devices'].add(push['device'])
				stats['apps'].update(app['pkg'] for app in push['apps'] if app['pkg'])

		index_devices: List[Dict[str, Any]] = []
		for device, doc in device_docs.items():
				latest = doc['pushes'][0] if doc['pushes'] else None
				meta = device_meta.get(device) or {}
				label = doc['name'] or {}
				label_text = f"{label.get('zh') or ''} {label.get('en') or ''}"
				index_devices.append({
						'device': device,
						'name': doc['name'],
						'code': doc['code'],
						'region': doc['region'],
						'brands': meta.get('brands') or [],
						'tablet': bool(meta.get('tablet')) or '平板' in label_text or 'pad' in label_text.lower(),
						'pushCount': len(doc['pushes']),
						'latest': {
								'version': latest['version'],
								'os': latest['os'],
								'romVersion': (latest.get('romVersions') or [''])[0],
								'pushDate': latest['pushDate'],
								'isLatest': latest['isLatest'],
								'appCount': len([app for app in latest['apps'] if app['pkg']]),
						} if latest else None,
				})
		# 与 /devices 页一致：按 devices 系列顺序（series.order）排，未入系列的机型放末尾
		try:
				series_order = load_series_data().get('order') or []
		except Exception:
				series_order = []
		series_rank = {device: index for index, device in enumerate(series_order)}
		index_devices.sort(key=lambda item: (
				series_rank.get(item['device'], 10 ** 9),
				_xms_date_key(((item['latest'] or {}).get('pushDate')) or ''),
				item['device'],
		))

		index_apps: List[Dict[str, Any]] = []
		for pkg, doc in app_docs.items():
				index_apps.append({
						'pkg': pkg,
						'name': doc['name'],
						'apkName': doc['apkName'],
						'latestVersion': doc['latestVersion'],
						'releaseDate': doc.get('releaseDate') or '',
						'recordCount': doc['recordCount'],
						'deviceCount': doc['deviceCount'],
						'os': doc.get('os') or [],
						'regions': doc.get('regions') or [],
						'brands': doc.get('brands') or [],
						'tablet': bool(doc.get('tablet')),
						'types': doc.get('types') or [],
						'path': f'apps/{pkg}.json',
				})
		index_apps.sort(key=lambda item: (
				(item['name']['zh'] or item['name']['en'] or item['pkg']).casefold()))

		index: Dict[str, Any] = {
				'generatedAt': beijing_now().strftime('%Y-%m-%d %H:%M:%S'),
				'counts': {
						'pushes': len(pushes),
						'apps': len(app_docs),
						'devices': len(device_docs),
						'versions': len(version_stats),
				},
				'versions': sorted(
						[{
								'version': stats['version'],
								'os': _xms_os(stats['version']),
								'pushDate': stats['pushDate'],
								'devices': len(stats['devices']),
								'apps': len(stats['apps']),
						} for stats in version_stats.values()],
						key=lambda item: (_xms_date_key(item['pushDate']), item['version']),
				),
				'devices': index_devices,
				'apps': index_apps,
		}
		_write(base / 'index.json', index)
		logger.info(f"XMS 导出完成：{len(pushes)} 次推送，{len(app_docs)} 个应用，"
								f"{len(device_docs)} 台机型")
		return index
