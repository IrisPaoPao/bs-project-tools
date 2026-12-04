import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


class ProfileError(Exception):
    pass


def config_directory(path):
    default = os.environ.get("BS_GRAFANA_CONFIG_DIR", "~/.config/bsq-grafana")
    return Path(path or default).expanduser()


def profile_path(directory, name):
    if not PROFILE_NAME.fullmatch(name):
        raise ProfileError("配置名称须由字母、数字、下划线或连字符组成，并以字母或数字开头")
    return directory / (name + ".json")


def load_profile(directory, name):
    try:
        profile = json.loads(profile_path(directory, name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProfileError(f"找不到连接配置“{name}”，请用 config list 核对") from None
    except (OSError, ValueError):
        raise ProfileError(f"无法读取连接配置“{name}”") from None
    if not isinstance(profile, dict) or not isinstance(profile.get("url"), str):
        raise ProfileError(f"连接配置“{name}”缺少 Grafana 地址")
    return profile


def list_profiles(directory):
    return sorted(
        path.stem for path in directory.glob("*.json")
        if path.is_file() and PROFILE_NAME.fullmatch(path.stem)
    )


def add_profile(directory, name, profile):
    path = profile_path(directory, name)
    temporary = None
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, prefix=".profile-", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(profile, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        # 链接只在目标不存在时生效，并发新增时保留先写入的完整配置。
        os.link(temporary, path)
    except FileExistsError:
        raise ProfileError(f"连接配置“{name}”已存在") from None
    except OSError:
        raise ProfileError(f"无法写入连接配置“{name}”") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
