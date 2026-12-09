import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).parent))

import common

# mut 仓库的 rss 目录（本地路径）
RSS_DIR = '/Users/hegeken/Desktop/Codes/mut/rss'

# 仅处理 ROM 包扩展名，过滤无关链接
ROM_EXTS = ('.zip', '.tgz')


def extract_filenames(xml_path: Path) -> list[str]:
	"""从单个 rss xml 中提取所有 <item><link> 的文件名"""
	try:
		tree = ET.parse(xml_path)
	except ET.ParseError as e:
		print(f"警告: 解析 XML 失败 {xml_path.name}: {e}")
		return []

	names: list[str] = []
	for item in tree.getroot().iter('item'):
		link = item.findtext('link')
		if not link:
			continue
		name = urlparse(link.strip()).path.rsplit('/', 1)[-1]
		if name and name.lower().endswith(ROM_EXTS):
			names.append(name)
	return names


def main() -> None:
	def ts() -> str:
		return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

	rss_dir = Path(RSS_DIR)
	if not rss_dir.is_dir():
		print(f"[{ts()}] 错误: rss 目录不存在 {rss_dir}")
		return

	print(f"[{ts()}] 开始扫描 mut rss: {rss_dir}")

	seen: set[str] = set()  # 单次运行内按文件名去重，避免重复请求
	counts = {'file': 0, 'item': 0, 'new': 0, 'exist': 0, 'skip': 0, 'error': 0}

	for xml_path in sorted(rss_dir.glob('*.xml')):
		counts['file'] += 1
		for name in extract_filenames(xml_path):
			counts['item'] += 1
			if name in seen:
				continue
			seen.add(name)
			try:
				result = common.DataRecorder.check_exists(name)
			except Exception as e:
				counts['error'] += 1
				print(f"警告: 处理 {name} 出错: {type(e).__name__}: {e}")
				continue
			if result == 'New ROM':
				counts['new'] += 1
			elif result == 'Already Exist':
				counts['exist'] += 1
			else:
				# UI Maybe / OTA ROM / Parse Error 等，不计入新增或已存在
				counts['skip'] += 1

	print(
		f"[{ts()}] 扫描完成: 文件 {counts['file']} 个, item {counts['item']} 条, "
		f"去重后唯一文件名 {len(seen)} 个, 新增 {counts['new']}, 已存在 {counts['exist']}, "
		f"跳过 {counts['skip']}, 异常 {counts['error']}"
	)


if __name__ == '__main__':
	main()
