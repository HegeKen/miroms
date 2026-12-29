"""
从小米国际社区 (new.c.mi.com) API 抓取机型列表、卡刷包与线刷包。
来源: NuxtMR MGCPhones.py / MGCGetRecovery.py / MGCGetFastboot.py

接口（均为 GET，按 域名 × 区域 遍历，404 / 空数据跳过）:
- /bbs/api/{region}/phone/getphonelist        机型列表（提供 phone_id）
- /bbs/api/{region}/phone/getdevicelist       指定机型的各区域卡刷包（stable_rom）
- /bbs/api/{region}/phone/getlinepackagelist  线刷包列表
"""
import sys
import time
import threading
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

sys.path.insert(0, str(Path(__file__).parent))

import common

DOMAINS = [
	"https://sgp-api.buy.mi.com/bbs/api/",
	"https://ams-api.buy.mi.com/bbs/api/",
]
REGIONS = [
	"global", "rs", "bd", "id", "my", "pk", "ph", "tr", "vn", "th",
	"de", "es", "fr", "it", "pl", "uk", "ru", "ua", "mie", "br",
	"co", "mx", "pe", "cl", "ng", "eg",
]

# 并发线程数：瓶颈是网络往返（单次约 0.3~0.5 秒），16 路已能压满带宽
MAX_WORKERS = 16
# 每完成这么多次请求打印一次进度
PROGRESS_EVERY = 200

HEADERS = {
	"user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
		"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36",
	"referer": "https://new.c.mi.com/",
	"origin": "https://new.c.mi.com",
	"accept": "application/json, text/plain, */*",
	"Connection": "close",
}

# Session 按线程复用（并发抓取时复用连接池，避免每个请求重建 TCP/TLS）
_tls = threading.local()


def ts() -> str:
	return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def filename_from_url(url: str) -> str:
	"""取 URL 路径中的文件名（去掉 query）"""
	return urlparse(url).path.rsplit("/", 1)[-1]


def _get_session() -> requests.Session:
	session = getattr(_tls, 'session', None)
	if session is None:
		session = requests.Session()
		retries = Retry(total=5, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
		session.mount('http://', HTTPAdapter(max_retries=retries))
		session.mount('https://', HTTPAdapter(max_retries=retries))
		_tls.session = session
	return session


def get_json(url: str, params: dict | None = None) -> dict | None:
	params = dict(params or {})
	params.setdefault("_t", int(time.time()))
	try:
		response = _get_session().get(url, headers=HEADERS, params=params, timeout=(5, 15))
		if response.status_code != 200:
			return None
		data = response.json()
	except (requests.exceptions.RequestException, ValueError):
		return None
	return data if isinstance(data, dict) else None


def get_phone_list(domain: str, region: str) -> list[dict]:
	"""机型列表：data.phone_data.phone_list"""
	result = get_json(f"{domain}{region}/phone/getphonelist")
	data = (result or {}).get("data") or {}
	phone_data = data.get("phone_data") or {}
	return phone_data.get("phone_list") or []


def get_device_roms(domain: str, region: str, phone_id: str) -> list[str]:
	"""指定机型的各区域稳定版卡刷包文件名列表"""
	result = get_json(f"{domain}{region}/phone/getdevicelist", params={"phone_id": phone_id})
	data = (result or {}).get("data") or {}
	device_data = data.get("device_data") or {}
	device_list = device_data.get("device_list") or {}
	filenames: list[str] = []
	for branch in device_list.values():
		rom = (branch or {}).get("stable_rom") or {}
		rom_url = rom.get("rom_url")
		if not rom_url:
			continue
		name = filename_from_url(rom_url)
		if name:
			filenames.append(name)
	return filenames


def get_line_package_roms(domain: str, region: str) -> list[str]:
	"""线刷包文件名列表：data[].package_url"""
	result = get_json(f"{domain}{region}/phone/getlinepackagelist")
	packages = (result or {}).get("data") or []
	filenames: list[str] = []
	if not isinstance(packages, list):
		return filenames
	for package in packages:
		package_url = (package or {}).get("package_url")
		if not package_url:
			continue
		name = filename_from_url(package_url)
		if name:
			filenames.append(name)
	return filenames


def check_rom(name: str) -> tuple[str, str]:
	"""检查 ROM 是否已收录（新 ROM 会自动落库）"""
	try:
		return name, common.DataRecorder.check_exists(name)
	except Exception as e:
		return name, f"Error: {type(e).__name__}: {e}"


def main() -> None:
	print(f"[{ts()}] 开始从小米国际社区获取卡刷包 / 线刷包（并发 {MAX_WORKERS}）...")

	combos = [(domain, region) for domain in DOMAINS for region in REGIONS]
	counts = {'phone': 0, 'recovery': 0, 'fastboot': 0, 'new': 0, 'exist': 0, 'skip': 0, 'error': 0}

	with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
		# 1. 线刷包：域名 × 区域
		fastboot_names: list[str] = []
		line_futures = [pool.submit(get_line_package_roms, d, r) for d, r in combos]
		for fut in as_completed(line_futures):
			fastboot_names.extend(fut.result())
		counts['fastboot'] = len(fastboot_names)
		print(f"{ts()} 线刷包获取完成: {counts['fastboot']} 条", flush=True)

		# 2. 机型列表：域名 × 区域，按 (区域, phone_id) 去重
		#    （各区域 phone_id 独立；同一区域两个域名可能返回相同列表，避免重复请求）
		targets: list[tuple[str, str, str, str]] = []
		seen_targets: set[tuple[str, str]] = set()
		phone_futures = {(d, r): pool.submit(get_phone_list, d, r) for d, r in combos}
		for (domain, region), fut in phone_futures.items():
			for phone in fut.result():
				phone_id = str(phone.get("id") or "")
				if not phone_id or (region, phone_id) in seen_targets:
					continue
				seen_targets.add((region, phone_id))
				targets.append((domain, region, phone_id, (phone.get("name") or "").strip()))
		counts['phone'] = len(targets)
		print(f"{ts()} 机型列表获取完成: {counts['phone']} 个机型", flush=True)

		# 3. 卡刷包：逐机型并发请求
		recovery_names: list[str] = []
		device_futures = [
			pool.submit(get_device_roms, d, r, pid) for d, r, pid, _ in targets
		]
		done = 0
		for fut in as_completed(device_futures):
			recovery_names.extend(fut.result())
			done += 1
			if done % PROGRESS_EVERY == 0 or done == len(targets):
				print(f"{ts()} 卡刷包进度: {done}/{len(targets)}", flush=True)
		counts['recovery'] = len(recovery_names)
		print(f"{ts()} 卡刷包获取完成: {counts['recovery']} 条", flush=True)

		# 4. 单次运行内按文件名去重后检测入库
		unique_names = list(dict.fromkeys(fastboot_names + recovery_names))
		check_futures = [pool.submit(check_rom, name) for name in unique_names]
		for fut in as_completed(check_futures):
			name, result = fut.result()
			if result == 'New ROM':
				counts['new'] += 1
			elif result == 'Already Exist':
				counts['exist'] += 1
			elif result.startswith('Error:'):
				counts['error'] += 1
				print(f"警告: 处理 {name} 出错: {result}")
			else:
				counts['skip'] += 1

	print(
		f"[{ts()}] 小米国际社区抓取完成: 机型 {counts['phone']} 个, 线刷包 {counts['fastboot']} 条, "
		f"卡刷包 {counts['recovery']} 条, 去重后 {len(unique_names)} 个文件名, "
		f"新增 {counts['new']}, 已存在 {counts['exist']}, 跳过 {counts['skip']}, 异常 {counts['error']}"
	)


if __name__ == '__main__':
	main()
