from typing import Set, List, Tuple, Dict, Any, Optional, Union

from miroms.constants import HyperOSForm
from miroms.utils import VersionUtils
from miroms.database import DatabaseManager
from miroms.data import flags


class FirmwareParser:
		"""
		固件文件名解析

		合并原函数:
		- getDeviceCode() -> get_device_code()
		- getBranchcode() -> extract_flag()
		- getData() -> parse_filename()
		- OTAFormer() -> build_ota_form()
		"""

		# 设备标志映射（简化展示，实际需要完整映射）
		FLAGS_MAP: Dict[str, str] = {}

		@classmethod
		def _load_flags(cls):
			pass

		@classmethod
		def extract_flag(cls, filename: str) -> Optional[str]:
				"""从文件名提取设备标志 (原: getBranchcode)"""
				if filename.endswith(".zip"):
						if filename.startswith("miui"):
								return filename.split("_")[1]
						else:
								return filename.split("-")[0] if "-ota_full" in filename else filename.split("_")[0]
				elif filename.endswith(".tgz"):
						sep = "-images" if "-images" in filename else "_images"
						return filename.split(sep)[0]
				return None

		@classmethod
		def get_device_code(cls, filename: str) -> Optional[str]:
				"""获取设备代码 (原: getDeviceCode)"""
				flag = cls.extract_flag(filename)
				if not flag:
						return None
				# 从miroms.data.flags查找
				return flags.get(flag)

		@classmethod
		def parse_filename(cls, filename: str) -> Optional[Dict[str, Any]]:
				"""完整解析文件名信息 (原: getData)"""
				result = {
						"filename": filename, "filetype": "", "android": "",
						"version": "", "code": "", "device": "",
						"type": "", "bigver": "", "region": "",
						"tag": "", "zone": 1, "branch": "F"
				}

				if "miui" in filename and filename.endswith(".zip"):
						result["filetype"] = "recovery"
						parts = filename.split("_")
						result["android"] = parts[4].replace(".zip", "")
						result["version"] = parts[2]

						# 查询数据库
						branch_code = parts[1]
						data = DatabaseManager.query_one(
								"SELECT code, device FROM devices WHERE branchcode = %s",
								params=(branch_code,)
						)
						if data:
								result["code"], result["device"] = data[0], data[1]
						else:
								# 处理新设备
								result = cls._handle_new_device(filename, parts, result)

				elif filename.endswith(".tgz"):
						result["filetype"] = "fastboot"
						if "-images" in filename:
								parts = filename.split("images-")[1].split("-")
								result["android"] = parts[3]
								result["version"] = parts[0]
								result["code"] = filename.split("-images")[0]
						else:
								parts = filename.split("images_")[1].split("_")
								result["android"] = parts[2]
								result["version"] = parts[0]
								result["code"] = filename.split("_images")[0]

				elif filename.endswith(".zip"):
						result["filetype"] = "recovery"
						if "PRE-" in filename:
								result["android"] = filename.split("ota_full-")[1].split("-")[3]
						else:
								result["android"] = filename.split("ota_full-")[1].split("-")[2]
						result["version"] = filename.split("ota_full-")[1].split("-user")[0]
						result["code"] = filename.split("-ota_full")[0]

				# 查询补充信息
				if result["code"]:
						data = DatabaseManager.query_one(
								"SELECT device FROM roms WHERE code = %s",
								params=(result['code'],)
						)
						if not data:
								data = DatabaseManager.query_one(
										"SELECT device FROM devices WHERE code = %s",
										params=(result['code'],)
								)
						if data:
								result["device"] = data[0]

				# 提取类型信息
				if result["version"]:
						result["type"], result["bigver"] = VersionUtils.extract_type(result["version"])

				# 确定区域信息
				if "CNXM" in result.get("version", ""):
						result["region"] = "cn"
						result["zone"] = 1
						ver_parts = result["version"].split(".")
						result["tag"] = "CnOO" if len(ver_parts) > 3 and ver_parts[3] in ["0", 0] else "CnOB"
				else:
						info = DatabaseManager.query_one(
								"SELECT region, tag, zone FROM roms WHERE code = %s",
								params=(result['code'],)
						)
						if info:
								result["region"], result["tag"], result["zone"] = info
						else:
								info = DatabaseManager.query_one(
										"SELECT region, tag FROM devices WHERE code = %s",
										params=(result['code'],)
								)
								if info:
										result["region"], result["tag"] = info
										result["zone"] = 1 if result["region"] == "cn" else 2

				return result

		@classmethod
		def _handle_new_device(cls, filename: str, parts: List[str],
													 result: Dict) -> Dict:
				"""处理新设备逻辑"""
				version = parts[2]
				if ".EP" in filename:
						devtag = parts[1].split("EPS")[0].lower()
				else:
						devtag = version.split(".")[4][1:3] if len(version.split(".")) > 4 else ""
				ver_code = version[-4:] if len(version) >= 4 else ""

				info = DatabaseManager.query_one(
						"SELECT tag, code, region FROM branches WHERE vercode = %s",
						params=(ver_code,)
				)
				if info:
						tag, code, region = info
						device_info = DatabaseManager.query_one(
								"SELECT device FROM devices WHERE devtag = %s",
								params=(devtag,)
						)
						if device_info:
								device = device_info[0]
								result["device"] = device
								result["code"] = device + (code if code else "")
								result["region"] = region
								# 插入新设备记录
								DatabaseManager.execute(
										"INSERT INTO devices(device, devtag, code, tag, region, devcode, branchcode) "
										"VALUES (%s, %s, %s, %s, %s, %s, %s)",
										params=(device, devtag, result['code'], tag, region, version[-6:], parts[1])
								)
				return result

		# 区域 → 请求表单的 r 字段（与 fetch_changelog.py、Android 端 OtaApi.kt 保持一致）
		REGION_FIELDS: Dict[str, str] = {"cn": "CN", "global": "GL"}

		@classmethod
		def build_ota_form(cls, device: str, code: str, region: str,
											 branch: str, zone: Union[str, int],
											 android: str, version: str) -> Dict[str, Any]:
				"""构建 OTA 请求表单 (原: OTAFormer)

				miotaV3.php 要求把 HyperOSForm 模板里的固定字段一并带上：只发 d / obv / c
				这类少量字段时服务端认不出请求，只会回一个没有 LatestRom 的 patchInfo
				（表现为「检测不到新版本」）。机型/版本相关字段按系统更新 9.7.5
				（com.android.updater 的 UpdateChecker）真实逻辑对齐：
				- v  = "MIUI-" + Build.VERSION.INCREMENTAL（HyperOS 1 内部增量仍为 V816.x）
				- ov = ro.mi.os.version.incremental（原始版本号，OS1 不替换）
				- c  = Build.VERSION.RELEASE（大版本号，如 15 / 17，不带 .0）
				- obv 仅 HyperOS 版本携带；Android Go (A*) / MIUI 无 ro.mi.os.version.name，省略
				- b  = F/X：K0() 只把 V/OS 开头视为正式版，Android Go 的 A 版本走 X 分支
				- mod_device 含 _global 的分支不发送 i / i2 / p / options.hashId
				- pn 真实来源是 Build.PRODUCT，库里只有分支代号，继续用去掉 _global 的 code
				  近似（服务端实测不校验）
				返回字典（CryptoManager.encrypt 可直接加密字典）。

				branch 为分支类型（F=正式版 / X=开发版），不是 ROM 标签。
				"""
				form: Dict[str, Any] = dict(HyperOSForm)
				form["options"] = dict(form.get("options") or {})

				android_ver = android or "14"
				android_major = android_ver.split(".")[0] or "14"
				region_code = (region or "").strip().lower()
				ver = (version or "").strip()
				os_ver = ver.replace("OS1", "V816") if "OS1" in ver else ver

				branch_code = branch if branch in ("F", "X") else "F"
				if branch_code == "F" and ver.startswith("A"):
						branch_code = "X"

				form.update({
						"b": branch_code,
						"c": android_major,
						"sdk": VersionUtils.sdk_version(android_ver),
						"d": code,
						"p": device or code,
						"pn": code.split("_global")[0] if "_global" in code else code,
						"r": cls.REGION_FIELDS.get(region_code, region_code or "GL"),
						"l": "zh_CN" if region_code == "cn" else "en_US",
						"v": "MIUI-" + os_ver,
						# ov 保留原始版本号（OS1.x 不替换），与 ro.mi.os.version.incremental 一致
						"ov": ver,
				})

				# obv 对应 ro.mi.os.version.name（仅 OS 开头才有值）
				if ver.startswith("OS"):
						form["obv"] = ".".join(ver.split(".")[:2])
				else:
						form.pop("obv", None)

				# mod_device 含 _global 时系统更新 APK 不发送这些设备指纹字段
				if "_global" in (code or ""):
						for key in ("i", "i2", "p"):
								form.pop(key, None)
						form["options"].pop("hashId", None)

				form["options"]["zone"] = (int(zone) if str(zone).strip().isdigit()
																			else (1 if region_code == "cn" else 2))
				form["options"]["cv"] = os_ver
				return form
